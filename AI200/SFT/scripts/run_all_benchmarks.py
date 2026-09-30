#!/usr/bin/env python3
# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""
run_all_benchmarks.py
=====================
Orchestrator: runs all three benchmark scripts in sequence.

  Step 1 – qid_qid_bandwidth_measurement.py   QID-to-QID P2P bandwidth
  Step 2 – qaic_benchmark_with_monitors.py    AIC inference benchmark + PCIe/AER monitoring
  Step 3 – host_to_qid_bw.py                  Host-to-QID bandwidth via PowerStress

User-provided arguments (the only CLI options):
  --qpc   Path to compiled QPC          (for qaic_benchmark_with_monitors.py)
  --exe   Path to PowerStress executable (for host_to_qid_bw.py)
  --mqts  QIDs per inference instance   (for qaic_benchmark_with_monitors.py)

Device IDs are fetched at runtime from qaic-util.
All other parameters are hardcoded defaults below.
"""

import argparse
import json
import logging
import os
import re
import subprocess
import sys
from datetime import datetime
from typing import Dict, List, Optional

# Make benchmark_tools importable when running this script directly
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from monitors import PCIeLinkMonitor, collect_dmesg, clear_crashdumps, collect_crashdumps  # noqa: E402
from generate_report import generate_report  # noqa: E402

# ── Hardcoded defaults ────────────────────────────────────────────────────────

QAIC_UTIL_CMD        = "/opt/qti-aic/tools/qaic-util -q"
DISABLE_ACS        = "/opt/qti-aic/tools/qaic-util -a"

# ── qid_qid_bandwidth_measurement.py ─────────────────────────────────────────
QID_QID_LEVEL        = "L1,L2"
QID_QID_MODE         = "parallel"
QID_QID_PAIR_MODE    = "adjacent"   # adjacent: 2 rounds, each QID in one pair per round
QID_QID_REPEAT       = 1
QID_QID_TIME         = 32
QID_QID_RUNNER       = "/opt/qti-aic/exec/qaic-runner"
QID_QID_TEST_DATA    = (
    "/opt/qti-aic/test-data/aic200/v3/qaic-compute-networks"
    "/factory-workload-bin/2c-p2p-bw"
)

# ── qaic_benchmark_with_monitors.py ──────────────────────────────────────────
BENCH_LEVEL          = "L2,CROSS"
BENCH_CONTEXT_LEN    = 8192
BENCH_INPUT_LEN      = 4096
BENCH_MAX_NEW_TOKENS = 4096
BENCH_TOLERANCE      = 5.0
BENCH_PCIE_INTERVAL  = 1.0

# ── host_to_qid_bw.py (PowerStress) ──────────────────────────────────────────
PS_WORKLOADS         = "PCIE,PCIETX,PCIERX"   # informational; script uses its own default
PS_SLEEP             = 5                        # informational; script uses its own default

# ─────────────────────────────────────────────────────────────────────────────

# Directory that contains this orchestrator and the three benchmark scripts
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))


# ── Logging ───────────────────────────────────────────────────────────────────

def _setup_logger(log_dir: str) -> logging.Logger:
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, "orchestrator.log")
    logger = logging.getLogger("benchmark_orchestrator")
    logger.setLevel(logging.DEBUG)
    fmt = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    fh = logging.FileHandler(log_path)
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(fmt)
    ch = logging.StreamHandler(sys.stdout)
    ch.setLevel(logging.INFO)
    ch.setFormatter(fmt)
    logger.addHandler(fh)
    logger.addHandler(ch)
    return logger


# ── Device discovery ──────────────────────────────────────────────────────────

def _fetch_ready_device_ids(logger: logging.Logger):
    """
    Query qaic-util at runtime and return a sorted list of ready QIDs and
    a {qid: bdf} mapping for all ready devices.
    Raises RuntimeError if the command fails or no ready devices are found.
    """
    logger.info(f"[Device Discovery] Querying: {QAIC_UTIL_CMD}")
    try:
        result = subprocess.run(
            QAIC_UTIL_CMD,
            shell=True,
            capture_output=True,
            text=True,
            timeout=60,
        )
        output = result.stdout
    except Exception as exc:
        raise RuntimeError(f"Failed to run '{QAIC_UTIL_CMD}': {exc}") from exc

    _re_qid    = re.compile(r"^QID\s+(\d+)\s*$")
    _re_status = re.compile(r"^Status\s*:\s*(\S+)", re.IGNORECASE)
    _re_pci    = re.compile(
        r'PCI\s+Address\s*:\s*([0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9a-fA-F])',
        re.IGNORECASE,
    )

    devices: List[Dict] = []
    current: Optional[Dict] = None

    for line in output.splitlines():
        stripped = line.strip()
        m = _re_qid.match(stripped)
        if m:
            if current is not None:
                devices.append(current)
            current = {"qid": int(m.group(1)), "status": None, "bdf": None}
            continue
        if current is None:
            continue
        m = _re_status.match(stripped)
        if m:
            current["status"] = m.group(1).lower()
            continue
        m = _re_pci.search(stripped)
        if m:
            current["bdf"] = m.group(1)

    if current is not None:
        devices.append(current)

    ready = [d for d in devices if d["status"] == "ready"]
    ready_qids  = sorted(d["qid"] for d in ready)
    qid_bdf_map = {d["qid"]: d["bdf"] for d in ready if d["bdf"]}

    logger.info(
        f"[Device Discovery] {len(devices)} total device(s), "
        f"{len(ready_qids)} ready: {ready_qids}"
    )
    if not ready_qids:
        raise RuntimeError(
            "No Ready devices found. "
            "Ensure devices are powered on and the driver is loaded."
        )

    try:
        result = subprocess.run(
            DISABLE_ACS,
            shell=True,
            capture_output=True,
            text=True,
            timeout=60,
        )
        output = result.stdout
    except Exception as exc:
        raise RuntimeError(f"Failed to run '{DISABLE_ACS}': {exc}") from exc

    return ready_qids, qid_bdf_map


# ── Script runner ─────────────────────────────────────────────────────────────

def _run_script(
    script_name: str,
    cmd_args: List[str],
    log_file: str,
    logger: logging.Logger,
) -> int:
    """
    Run a Python script as a subprocess.
    Output (stdout + stderr) is streamed to the console in real-time and
    also written to *log_file*.
    Returns the process exit code.
    """
    script_path = os.path.join(SCRIPT_DIR, script_name)
    cmd = [sys.executable, script_path] + cmd_args

    logger.info("=" * 60)
    logger.info(f"Script  : {script_name}")
    logger.info(f"Command : {' '.join(cmd)}")
    logger.info(f"Log     : {log_file}")
    logger.info("=" * 60)

    os.makedirs(os.path.dirname(log_file), exist_ok=True)

    with open(log_file, "w", encoding="utf-8") as lf:
        lf.write(f"Command : {' '.join(cmd)}\n")
        lf.write(f"Started : {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
        lf.write("=" * 60 + "\n\n")
        lf.flush()

        rc = 1
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
            # Stream output line-by-line to both console and log file
            for line in proc.stdout:
                sys.stdout.write(line)
                sys.stdout.flush()
                lf.write(line)
                lf.flush()
            proc.wait()
            rc = proc.returncode
        except FileNotFoundError:
            msg = f"Script not found: {script_path}\n"
            sys.stdout.write(msg)
            lf.write(msg)
            rc = 127
        except Exception as exc:
            msg = f"Exception: {exc}\n"
            sys.stdout.write(msg)
            lf.write(msg)
            rc = 1

        lf.write(f"\n{'=' * 60}\n")
        lf.write(f"Exit code : {rc}\n")
        lf.write(f"Finished  : {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")

    if rc == 0:
        logger.info(f"[{script_name}] PASSED  (rc=0)")
    else:
        logger.error(f"[{script_name}] FAILED  (rc={rc})")

    return rc


# ── Entry point ───────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Orchestrator: run all three benchmark scripts in sequence.\n\n"
            "  Step 1 – qid_qid_bandwidth_measurement.py\n"
            "  Step 2 – qaic_benchmark_with_monitors.py\n"
            "  Step 3 – host_to_qid_bw.py\n\n"
            "Device IDs are fetched at runtime from qaic-util.\n"
            "All other parameters are hardcoded defaults."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--qpc",
        default=None,
        help=(
            "Path to compiled QPC  (used by qaic_benchmark_with_monitors.py). "
            "If omitted, Step 2 is skipped."
        ),
    )
    parser.add_argument(
        "--exe",
        default=None,
        help=(
            "Path to PowerStress executable  (used by host_to_qid_bw.py). "
            "If omitted, Step 3 is skipped."
        ),
    )
    parser.add_argument(
        "--mqts",
        type=int,
        default=None,
        help=(
            "Total QIDs per inference instance  (used by qaic_benchmark_with_monitors.py). "
            "Required when --qpc is provided."
        ),
    )
    parser.add_argument(
        "--qids",
        default=None,
        help=(
            "Comma-separated QIDs or ranges to pass to all steps, "
            "e.g. --qids 0-23 or --qids 0-7,16-23. "
            "If omitted, all ready QIDs are used."
        ),
    )
    parser.add_argument(
        "--tests",
        default="p2p,llm,host-soc-bw",
        help=(
            "Comma-separated list of tests to run (default: all).\n"
            "  p2p          = qid_qid_bandwidth_measurement.py  (SOC-to-SOC P2P bandwidth)\n"
            "  llm          = llm_functional_test.py             (LLM inference benchmark)\n"
            "  host-soc-bw  = host_to_qid_bw.py                 (Host-to-SOC PCIe bandwidth)\n"
            "Example: --tests p2p,host-soc-bw  (skip LLM inference)"
        ),
    )
    args = parser.parse_args()

    # Parse --steps into a set of names, validate
    _VALID_STEPS = {"p2p", "llm", "host-soc-bw"}
    run_tests = {s.strip().lower() for s in args.tests.split(",") if s.strip()}
    invalid = run_tests - _VALID_STEPS
    if invalid:
        parser.error(
            f"--tests contains invalid test name(s): {sorted(invalid)}. "
            f"Valid values: {sorted(_VALID_STEPS)}"
        )

    # Validate: --mqts is required when --qpc is given
    if args.qpc is not None and args.mqts is None:
        parser.error("--mqts is required when --qpc is provided.")

    # ── Create top-level run directory ────────────────────────────────────
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    run_dir   = os.path.join(os.getcwd(), f"benchmark_run_{timestamp}")
    os.makedirs(run_dir, exist_ok=True)

    logger = _setup_logger(run_dir)

    logger.info("=" * 60)
    logger.info("Benchmark Orchestrator  –  Starting")
    logger.info(f"  Run directory : {run_dir}")
    logger.info(f"  Tests         : {', '.join(sorted(run_tests))}")
    logger.info(f"  QPC           : {args.qpc  or '(not provided — llm will be skipped)'}")
    logger.info(f"  MQTS          : {args.mqts or '(not provided — llm will be skipped)'}")
    logger.info(f"  PowerStress   : {args.exe  or '(not provided — host-bw will be skipped)'}")
    logger.info(f"  QIDs filter   : {args.qids or '(not provided — all ready QIDs used)'}")

    def _step_status(name: str, extra_skip: str = "") -> str:
        if name not in run_tests:
            return "SKIP (not in --tests)"
        if extra_skip:
            return f"SKIP ({extra_skip})"
        return "RUN"

    logger.info(f"  p2p     (qid_qid_bw)        : {_step_status('p2p')}")
    logger.info(f"  llm     (llm_functional_test): {_step_status('llm',         'no --qpc' if not args.qpc else '')}")
    logger.info(f"  host-soc-bw (host_to_qid_bw): {_step_status('host-soc-bw', 'no --exe' if not args.exe else '')}")
    logger.info("=" * 60)

    # ── Fetch device IDs at runtime ───────────────────────────────────────
    try:
        ready_qids, qid_bdf_map = _fetch_ready_device_ids(logger)
    except RuntimeError as exc:
        logger.error(f"Device discovery failed: {exc}")
        sys.exit(1)

    devices_str = ",".join(str(q) for q in ready_qids)
    logger.info(f"[Device Discovery] Using devices: {devices_str}")

    # Save QID→BDF mapping for use by the report generator
    try:
        device_map_path = os.path.join(run_dir, "device_map.json")
        with open(device_map_path, "w") as _f:
            json.dump({str(k): v for k, v in qid_bdf_map.items()}, _f, indent=2)
    except Exception as exc:
        logger.warning(f"[Device Discovery] Could not save device_map.json: {exc}")

    results: Dict[str, int] = {}

    # ── Pre-run: clear crash dumps, record start time, start monitors ─────
    logger.info("=" * 60)
    logger.info("PRE-RUN  –  Clearing crash dumps and starting PCIe / AER monitors")
    logger.info("=" * 60)
    clear_crashdumps(logger)
    run_start = datetime.now()
    logger.info(f"[dmesg] Run start time recorded: {run_start.strftime('%Y-%m-%d %H:%M:%S')}")
    logger.info("[dmesg] dmesg will be filtered to messages from this point onward.")
    pcie_monitor = PCIeLinkMonitor(monitor_interval=1.0)
    pcie_monitor.start_background(logs_folder=run_dir)

    # ─────────────────────────────────────────────────────────────────────
    # Step 1 – QID-to-QID bandwidth measurement
    # Device IDs are discovered internally by the script via qaic-util.
    # ─────────────────────────────────────────────────────────────────────
    logger.info("")
    logger.info("▶  STEP 1 / 3  –  qid_qid_bandwidth_measurement.py")

    if "p2p" not in run_tests:
        logger.info("  [SKIPPED] 'p2p' not in --tests.")
        results["qid_qid_bandwidth_measurement"] = None
    else:
        step1_logs = os.path.join(run_dir, "step1_qid_qid_bw")
        step1_args = [
            "--level",       QID_QID_LEVEL,
            "--mode",        QID_QID_MODE,
            "--pair-mode",   QID_QID_PAIR_MODE,
            "--repeat",      str(QID_QID_REPEAT),
            "--time",        str(QID_QID_TIME),
            "--qaic-util",   QAIC_UTIL_CMD,
            "--qaic-runner", QID_QID_RUNNER,
            "--test-data",   QID_QID_TEST_DATA,
            "--logs",        step1_logs,
            "--csv",         os.path.join(step1_logs, "qid_bandwidth_results.csv"),
        ]
        if args.qids:
            step1_args += ["--qids", args.qids]
        rc1 = _run_script(
            "qid_qid_bandwidth_measurement.py",
            step1_args,
            os.path.join(run_dir, "step1_qid_qid_bw.log"),
            logger,
        )
        results["qid_qid_bandwidth_measurement"] = rc1

    # ─────────────────────────────────────────────────────────────────────
    # Step 2 – AIC inference benchmark with PCIe / AER monitoring
    # Skipped if --qpc was not provided.
    # ─────────────────────────────────────────────────────────────────────
    logger.info("")
    logger.info("▶  STEP 2 / 3  –  llm_functional_test.py")

    if "llm" not in run_tests:
        logger.info("  [SKIPPED] 'llm' not in --tests.")
        results["llm_functional_test"] = None
    elif args.qpc is None:
        logger.info("  [SKIPPED] --qpc not provided.")
        results["llm_functional_test"] = None
    else:
        step2_logs = os.path.join(run_dir, "step2_aic_benchmark")
        step2_args = [
            "--qpc",                   args.qpc,
            "--mqts",                  str(args.mqts),
            "--level",                 BENCH_LEVEL,
            "--qaic-util",             QAIC_UTIL_CMD,
            "--context-length",        str(BENCH_CONTEXT_LEN),
            "--input-len",             str(BENCH_INPUT_LEN),
            "--max-new-tokens",        str(BENCH_MAX_NEW_TOKENS),
            "--tolerance",             str(BENCH_TOLERANCE),
            "--log-dir",               step2_logs,
        ]
        if args.qids:
            step2_args += ["--qids", args.qids]
        rc2 = _run_script(
            "llm_functional_test.py",
            step2_args,
            os.path.join(run_dir, "step2_aic_benchmark.log"),
            logger,
        )
        results["llm_functional_test"] = rc2

    # ─────────────────────────────────────────────────────────────────────
    # Step 3 – Host-to-QID bandwidth via PowerStress
    # Skipped if --exe was not provided.
    # ─────────────────────────────────────────────────────────────────────
    logger.info("")
    logger.info("▶  STEP 3 / 3  –  host_to_qid_bw.py")

    if "host-soc-bw" not in run_tests:
        logger.info("  [SKIPPED] 'host-soc-bw' not in --tests.")
        results["host_to_qid_bw"] = None
    elif args.exe is None:
        logger.info("  [SKIPPED] --exe not provided.")
        results["host_to_qid_bw"] = None
    else:
        step3_args = [
            "--exe",     args.exe,
            "--devices", devices_str,
            "--log-dir", os.path.join(run_dir, "step3_host_to_qid_bw"),
        ]
        if args.qids:
            step3_args += ["--qids", args.qids]
        rc3 = _run_script(
            "host_to_qid_bw.py",
            step3_args,
            os.path.join(run_dir, "step3_host_to_qid_bw.log"),
            logger,
        )
        results["host_to_qid_bw"] = rc3

    # ── Post-run: stop monitors and collect dmesg ─────────────────────────
    logger.info("")
    logger.info("=" * 60)
    logger.info("POST-RUN  –  Stopping PCIe / AER monitors and collecting dmesg")
    logger.info("=" * 60)
    pcie_monitor.stop()
    flagged = collect_dmesg(logger, run_dir, since=run_start)
    if flagged:
        logger.warning(
            f"[dmesg] {len(flagged)} kernel error/warning message(s) detected across all steps!"
        )
    else:
        logger.info("[dmesg] No kernel errors or warnings detected.")
    logger.info(f"  PCIe JSON : {os.path.join(run_dir, 'pcie_summary.json')}")
    logger.info(f"  dmesg log : {os.path.join(run_dir, 'dmesg.log')}")

    # ── Crash dump check ──────────────────────────────────────────────────
    crashed_bdfs = collect_crashdumps(logger, run_dir)
    if crashed_bdfs:
        logger.warning(
            f"[CrashDump] {len(crashed_bdfs)} BDF(s) crashed: {crashed_bdfs}"
        )
        logger.warning(
            f"[CrashDump] Crash dumps archived to: {os.path.join(run_dir, 'crashdumps')}"
        )
    else:
        logger.info("[CrashDump] No crashes detected — all devices are healthy.")

    # ── Generate HTML report ──────────────────────────────────────────────
    logger.info("")
    logger.info("=" * 60)
    logger.info("REPORT  –  Generating HTML validation report")
    logger.info("=" * 60)
    report_path = None
    try:
        # Auto-detect num_cards from ready QIDs (ceil-divide by socs_per_card=24)
        socs_per_card = 24
        num_cards = max(1, (max(ready_qids) // socs_per_card) + 1) if ready_qids else 4
        report_path = generate_report(
            run_dir=run_dir,
            num_cards=num_cards,
            socs_per_card=socs_per_card,
        )
        logger.info(f"  Report    : {report_path}")
    except Exception as exc:
        logger.warning(f"  [Report] Failed to generate HTML report: {exc}")

    # ── Final summary ─────────────────────────────────────────────────────
    logger.info("")
    logger.info("=" * 60)
    logger.info("FINAL SUMMARY")
    logger.info("=" * 60)
    all_passed = True
    for name, rc in results.items():
        if rc is None:
            status = "SKIP"
        elif rc == 0:
            status = "PASS"
        else:
            status = "FAIL"
            all_passed = False
        logger.info(f"  {name:<45}  {status}")
    logger.info("=" * 60)
    logger.info(f"Overall  : {'PASS' if all_passed else 'FAIL'}")
    logger.info(f"Run dir  : {run_dir}")
    if report_path:
        logger.info(f"Report   : {report_path}")
    logger.info("=" * 60)

    sys.exit(0 if all_passed else 1)


if __name__ == "__main__":
    main()
