# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""LLM-BENCH-001: AI200 LLM Benchmark Suite — Orchestrated via run_all_benchmarks.py.

Copies the six revamped benchmark scripts to the DUT and invokes the single
orchestrator, which runs three steps in sequence:

  Step 1 – qid_qid_bandwidth_measurement.py   QID-to-QID P2P bandwidth (always)
  Step 2 – llm_functional_test.py             Multi-instance LLM inference + PCIe monitoring
                                               (skipped unless llm_benchmark.qpc_path is set)
  Step 3 – host_to_qid_bw.py                 Host-to-QID bandwidth via PowerStress
                                               (skipped unless llm_benchmark.powerstress_path is set)

The orchestrator discovers Ready QIDs at runtime (no device IDs in config),
monitors PCIe / AER / dmesg / crash dumps around the full run, and emits a
self-contained HTML report alongside per-step JSON / CSV / log artifacts.

All six scripts are staged flat to /tmp/ai200_benchmarks/ on the DUT so that the
orchestrator's sibling imports (``from monitors import …``,
``from generate_report import …``) resolve correctly via its own sys.path.insert(0).

Step 2 requires numpy and the QAIC dev libraries (qaicrt, QAicApi_pb2).
When qpc_path is set the test creates/refreshes /opt/qaic-benchmark-venv and
runs the orchestrator with that venv's Python.  When qpc_path is absent the
orchestrator uses the DUT's system python3 (Steps 1 and 3 are stdlib-only).

The venv is populated OFFLINE from a local wheel cache at
/opt/qaic-benchmark-wheels/ that is downloaded by setup_environment.py while
the DUT still has internet access.  This lets factory floors run the test with
no network connection after the initial setup.

Note on the HTML report: generate_report.py loads Chart.js from the jsdelivr CDN.
Charts will not render when the report is opened on a machine without internet
access, but all tabular data remains fully readable.

Config schema (``llm_benchmark:`` in server_config.yaml, merged over common_config.yaml):

  llm_benchmark:
    enabled: true               # common_config default; set false to skip entirely
    mqts: 8                     # QIDs per inference instance (common_config default)
    timeout_seconds: 7200       # common_config default; increase for very slow boards
    qpc_path: null              # [server_config] compiled QPC on this DUT; null => skip Step 2
    powerstress_path: null      # [server_config] PowerStress binary on this DUT; null => skip Step 3

Running:
  pytest tests/llm_performance/test_llm_benchmarks.py -v
"""
import json
import logging
import os
import re
import zipfile
import pytest

logger = logging.getLogger(__name__)

# ── Local script paths ─────────────────────────────────────────────────────────
_SCRIPTS_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "scripts",
)

_SCRIPTS_TO_STAGE = [
    "run_all_benchmarks.py",
    "qid_qid_bandwidth_measurement.py",
    "llm_functional_test.py",
    "host_to_qid_bw.py",
    "monitors.py",
    "generate_report.py",
]

# ── Remote paths on the DUT ───────────────────────────────────────────────────
_REMOTE_STAGING_DIR  = "/tmp/ai200_benchmarks"
_REMOTE_ORCHESTRATOR = f"{_REMOTE_STAGING_DIR}/run_all_benchmarks.py"
_REMOTE_RUN_DIR      = f"{_REMOTE_STAGING_DIR}/run"   # cwd for the orchestrator

# ── Benchmark venv ────────────────────────────────────────────────────────────
_VENV_DIR         = "/opt/qaic-benchmark-venv"
_VENV_PYTHON      = f"{_VENV_DIR}/bin/python3"
_WHEEL_CACHE_DIR  = "/opt/qaic-benchmark-wheels"   # populated offline-safe by setup_environment.py

# ── Critical dmesg patterns — tightened, no broad link/fail noise ─────────────
# Consistent with the precision applied in test_bios_pcie_security_power_virt.py
# and test_cpu_stress.py (no-fragile-fixes rule).
_DMESG_FAIL_RE = re.compile(
    r'(fatal machine check'
    r'|kernel panic'
    r'|BUG: kernel NULL pointer'
    r'|Oops: '
    r'|Out of memory: Kill'
    r'|pcieport.*link.*down'
    r'|ACPI (Error|Exception|BUG):'
    r'|hardware error'
    r'|uncorrected error)',
    re.IGNORECASE,
)


# ── Config helper ─────────────────────────────────────────────────────────────

def _llm_config(server_config: dict) -> dict:
    """Return the merged llm_benchmark config dict with defaults applied."""
    cfg = server_config.get("llm_benchmark", {})
    defaults = {
        "enabled":           True,
        "mqts":              8,
        "timeout_seconds":   7200,
        "qpc_path":          None,
        "powerstress_path":  None,
    }
    return {**defaults, **cfg}


# ── Venv setup ────────────────────────────────────────────────────────────────

def _setup_venv(ssh) -> bool:
    """Create a fresh benchmark venv with numpy, protobuf, and QAIC dev-lib paths.

    Deletes any existing venv at _VENV_DIR first (ensures a clean environment).
    Installs numpy + protobuf from the local wheel cache at _WHEEL_CACHE_DIR
    (populated offline-safe by setup_environment.py while the DUT still had
    internet) so this step works on a factory floor with no network access.
    Writes a .pth file so the QAIC device libraries under /opt/qti-aic/dev/ are
    automatically importable in the venv without any manual sys.path manipulation.

    Returns True on success, False on failure.
    """
    # Preflight: the wheel cache must exist. It is populated by setup_environment.py
    # during the internet-connected provisioning phase; the test itself does no
    # network I/O so factory can run offline.
    rc_wh, _, _ = ssh.run_command(
        f"test -d {_WHEEL_CACHE_DIR} && ls {_WHEEL_CACHE_DIR}/*.whl >/dev/null 2>&1",
        timeout=10,
    )
    if rc_wh != 0:
        logger.error(
            "Wheel cache not found at %s. Run 'python setup_environment.py' on the "
            "controller (with the DUT online) before executing the LLM benchmark test.",
            _WHEEL_CACHE_DIR,
        )
        return False

    logger.info("Removing existing venv at %s (if any) ...", _VENV_DIR)
    ssh.run_command(f"rm -rf {_VENV_DIR}", sudo=True, timeout=30)

    logger.info("Creating fresh benchmark venv at %s ...", _VENV_DIR)
    rc, out, err = ssh.run_command(
        f"python3 -m venv {_VENV_DIR} 2>&1", sudo=True, timeout=60
    )
    if rc != 0:
        logger.error("Failed to create venv: %s", (out + err)[:300])
        return False
    logger.info("Venv created at %s", _VENV_DIR)

    rc, out, err = ssh.run_command(
        f"{_VENV_PYTHON} -m pip install --no-index "
        f"--find-links={_WHEEL_CACHE_DIR} --upgrade pip numpy protobuf 2>&1",
        sudo=True, timeout=300,
    )
    if rc != 0:
        logger.error("Failed to install packages from wheel cache: %s", (out + err)[:300])
        return False
    logger.info("numpy and protobuf installed in venv from %s", _WHEEL_CACHE_DIR)

    # Write .pth file so QAIC dev libs are on sys.path inside the venv
    rc_arch, arch_out, _ = ssh.run_command("uname -m 2>/dev/null", timeout=5)
    arch = arch_out.strip() if rc_arch == 0 and arch_out.strip() else "x86_64"
    qaic_paths = [
        f"/opt/qti-aic/dev/lib/{arch}",
        "/opt/qti-aic/dev/python",
    ]
    rc_sp, sp_out, _ = ssh.run_command(
        f"{_VENV_PYTHON} -c 'import site; print(site.getsitepackages()[0])' 2>/dev/null",
        timeout=10,
    )
    if rc_sp == 0 and sp_out.strip():
        site_packages = sp_out.strip()
        pth_file = f"{site_packages}/qaic_device_libs.pth"
        paths_repr = repr("\n".join(qaic_paths) + "\n")
        rc_pth, _, _ = ssh.run_command(
            f"{_VENV_PYTHON} -c \"open('{pth_file}', 'w').write({paths_repr})\"",
            sudo=True, timeout=10,
        )
        if rc_pth == 0:
            logger.info("QAIC device lib paths written to venv .pth: %s", qaic_paths)
        else:
            logger.warning("Could not write .pth file to venv site-packages")
    else:
        logger.warning("Could not determine venv site-packages directory")

    logger.info("Benchmark venv ready at %s", _VENV_DIR)
    return True


# ── Artifact retrieval ────────────────────────────────────────────────────────

def _find_run_dir(ssh) -> str:
    """Return the path of the newest benchmark_run_* directory under _REMOTE_RUN_DIR, or ''."""
    rc, out, _ = ssh.run_command(
        f"ls -dt {_REMOTE_RUN_DIR}/benchmark_run_* 2>/dev/null | head -1",
        timeout=10,
    )
    if rc != 0 or not out.strip():
        return ""
    return out.strip()


def _retrieve_artifacts(ssh, remote_run_dir: str, local_log_dir: str) -> str:
    """Zip the orchestrator's run directory, fetch it, extract, clean up.

    Returns the local extraction root path on success, or '' on failure.
    """
    if not remote_run_dir:
        logger.warning("No remote run directory found — skipping artifact retrieval")
        return ""

    run_name = os.path.basename(remote_run_dir)
    remote_zip = f"{_REMOTE_STAGING_DIR}/{run_name}.zip"

    ssh.run_command(f"rm -f {remote_zip}", sudo=True, timeout=5)
    rc_zip, zip_out, zip_err = ssh.run_command(
        f"zip -r {remote_zip} {remote_run_dir} 2>&1",
        sudo=True, timeout=120,
    )
    if rc_zip != 0:
        logger.warning(
            "zip failed (rc=%d): %s — benchmark artifacts not downloaded",
            rc_zip, (zip_out + zip_err)[:200],
        )
        return ""

    os.makedirs(local_log_dir, exist_ok=True)
    local_zip = os.path.join(local_log_dir, f"{run_name}.zip")
    local_root = ""
    try:
        ssh.get_file(remote_zip, local_zip)
        with zipfile.ZipFile(local_zip, "r") as zf:
            zf.extractall(local_log_dir)
        local_root = os.path.join(local_log_dir, remote_run_dir.lstrip("/"))
        logger.info("Benchmark artifacts extracted to: %s", local_log_dir)
        os.remove(local_zip)
    except Exception as exc:
        logger.warning("Could not download/extract benchmark artifacts: %s", exc)
        local_root = ""
    finally:
        ssh.run_command(f"rm -f {remote_zip}", sudo=True, timeout=5)

    return local_root


# ── Verdict helpers ───────────────────────────────────────────────────────────

def _parse_step_summary(orchestrator_log_path: str) -> dict:
    """Parse the FINAL SUMMARY block from orchestrator.log into a dict.

    Returns e.g. {'qid_qid_bandwidth_measurement': 'PASS', 'llm_functional_test': 'SKIP', ...}
    """
    result = {}
    if not orchestrator_log_path or not os.path.exists(orchestrator_log_path):
        return result
    try:
        with open(orchestrator_log_path, encoding="utf-8", errors="replace") as fh:
            in_summary = False
            for line in fh:
                if "FINAL SUMMARY" in line:
                    in_summary = True
                    continue
                if in_summary:
                    # Lines look like: "  qid_qid_bandwidth_measurement     PASS"
                    m = re.match(r'\s{2,}(\S+)\s+(PASS|FAIL|SKIP)\s*$', line)
                    if m:
                        result[m.group(1)] = m.group(2)
    except Exception as exc:
        logger.warning("Could not parse orchestrator.log summary: %s", exc)
    return result


def _check_pcie_aer(local_root: str) -> int:
    """Return the total PCIe AER error count from pcie_summary.json, or 0."""
    pcie_json = os.path.join(local_root, "pcie_summary.json") if local_root else ""
    if not pcie_json or not os.path.exists(pcie_json):
        return 0
    try:
        with open(pcie_json, encoding="utf-8") as fh:
            data = json.load(fh)
        return int(
            data.get("summary", {})
                .get("total_aer_errors", {})
                .get("total", 0)
        )
    except Exception as exc:
        logger.warning("Could not parse pcie_summary.json: %s", exc)
        return 0


def _check_crash_dumps(local_root: str) -> list:
    """Return a list of crash-dump file paths found under crashdumps/."""
    if not local_root:
        return []
    crashdumps_dir = os.path.join(local_root, "crashdumps")
    if not os.path.isdir(crashdumps_dir):
        return []
    dumps = [
        os.path.join(crashdumps_dir, f)
        for f in os.listdir(crashdumps_dir)
        if not f.startswith(".")
    ]
    return dumps


def _check_dmesg_errors(local_root: str) -> list:
    """Return a list of critical dmesg lines from dmesg.log."""
    if not local_root:
        return []
    dmesg_path = os.path.join(local_root, "dmesg.log")
    if not os.path.exists(dmesg_path):
        return []
    flagged = []
    try:
        with open(dmesg_path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if _DMESG_FAIL_RE.search(line):
                    flagged.append(line.rstrip())
    except Exception as exc:
        logger.warning("Could not read dmesg.log: %s", exc)
    return flagged


# ── Test class ────────────────────────────────────────────────────────────────

@pytest.mark.pcie
@pytest.mark.performance
@pytest.mark.slow
class TestLLMBenchmarks:
    """LLM-BENCH-001: AI200 benchmark suite orchestrated via run_all_benchmarks.py."""

    @pytest.mark.tc_id("LLM-001")
    @pytest.mark.server_sanity
    def test_run_all_benchmarks(self, ssh, log_dir, server_config, criteria, request):
        """AI200 benchmark suite: QID P2P BW, LLM inference, and Host↔QID PowerStress BW.

        Validation: Stages all six benchmark scripts to /tmp/ai200_benchmarks/ on the DUT
        and runs the single orchestrator run_all_benchmarks.py. Step 1 (qid_qid_bandwidth_
        measurement.py) always runs. Step 2 (llm_functional_test.py — multi-instance LLM
        inference with PCIe/AER monitoring) runs only when llm_benchmark.qpc_path is set.
        Step 3 (host_to_qid_bw.py — PowerStress host-to-QID bandwidth) runs only when
        llm_benchmark.powerstress_path is set and the binary is present on the DUT.

        Ready QIDs are discovered at runtime by the orchestrator via qaic-util — no device IDs
        in config. When qpc_path is set a fresh Python venv is created at
        /opt/qaic-benchmark-venv with numpy and the QAIC dev libs so that
        llm_functional_test.py (which imports numpy and qaicrt) can run; otherwise the DUT's
        system python3 is used.

        The orchestrator emits a self-contained HTML report (Chart.js loaded from CDN — charts
        require an internet-connected browser), per-step logs, pcie_summary.json, dmesg.log,
        and crashdumps/ into benchmark_run_<timestamp>/. The entire tree is zipped, retrieved,
        and extracted into the per-test log_dir.

        Passes when: orchestrator exits 0, PCIe AER error total is 0, no crash dumps were
        collected, and dmesg.log contains no critical error patterns.
        Fails when: any step returns non-zero, AER total > 0, crash dumps present, or critical
        dmesg patterns matched.
        Skips when: llm_benchmark.enabled is false, or any of the six scripts is missing from
        the controller's scripts/ directory.
        """
        cfg = _llm_config(server_config)

        # ── Criteria declaration ─────────────────────────────────────────────
        qpc_path        = cfg.get("qpc_path")     or ""
        powerstress_path = cfg.get("powerstress_path") or ""

        criteria(
            "PASS if: orchestrator exits 0 (all run steps pass), PCIe AER errors = 0, "
            "no crash dumps collected, and dmesg contains no critical error patterns",
            "FAIL if: any step's return code is non-zero, AER error total > 0, "
            "crash dumps are present, or critical dmesg patterns matched "
            "(fatal machine check, kernel panic, OOM kill, pcieport link down, "
            "ACPI Error/Exception/BUG, hardware/uncorrected error)",
            "SKIP if: llm_benchmark.enabled is false, or any of the six benchmark "
            "scripts is missing from scripts/ on the controller",
        )

        # ── Guard: enabled flag ──────────────────────────────────────────────
        if not cfg.get("enabled", True):
            pytest.skip("llm_benchmark.enabled is false in server_config.yaml")

        # ── Guard: all six local scripts present ─────────────────────────────
        for script in _SCRIPTS_TO_STAGE:
            local_path = os.path.join(_SCRIPTS_DIR, script)
            if not os.path.exists(local_path):
                pytest.skip(f"Benchmark script not found on controller: {local_path}")

        # ── Config validation ────────────────────────────────────────────────
        mqts = cfg.get("mqts")
        if qpc_path and not mqts:
            pytest.fail(
                "llm_benchmark.qpc_path is set but llm_benchmark.mqts is absent. "
                "Set mqts (QIDs per inference instance) in server_config.yaml."
            )

        # ── Step 1: Stage all six scripts to /tmp/ai200_benchmarks/ ─────────
        logger.info("Staging benchmark scripts to DUT: %s", _REMOTE_STAGING_DIR)
        ssh.run_command(
            f"rm -rf {_REMOTE_STAGING_DIR} && mkdir -p {_REMOTE_STAGING_DIR}/run",
            sudo=True, timeout=15,
        )
        for script in _SCRIPTS_TO_STAGE:
            local_path = os.path.join(_SCRIPTS_DIR, script)
            remote_path = f"{_REMOTE_STAGING_DIR}/{script}"
            ssh.put_file(local_path, remote_path)
            ssh.run_command(f"chmod +x {remote_path}", timeout=5)
            logger.info("  staged: %s", script)

        # ── Step 2: Check optional inputs on DUT and resolve python ──────────
        use_qpc = False
        if qpc_path:
            rc_qpc, _, _ = ssh.run_command(f"test -e {qpc_path} 2>/dev/null", timeout=5)
            if rc_qpc != 0:
                logger.warning(
                    "qpc_path not found on DUT (%s) — Step 2 (LLM inference) will be "
                    "skipped by the orchestrator", qpc_path
                )
            else:
                use_qpc = True

        use_exe = False
        if powerstress_path:
            rc_exe, _, _ = ssh.run_command(
                f"test -f {powerstress_path} && test -x {powerstress_path} 2>/dev/null",
                timeout=5,
            )
            if rc_exe != 0:
                logger.warning(
                    "PowerStress binary not found / not executable on DUT (%s) — "
                    "Step 3 (host↔QID BW) will be skipped by the orchestrator",
                    powerstress_path,
                )
            else:
                use_exe = True

        logger.info(
            "Run plan: Step1=qid-qid-BW (always)  Step2=LLM-inference (%s)  "
            "Step3=PowerStress-BW (%s)",
            "RUN" if use_qpc else f"SKIP (qpc_path={'absent on DUT' if qpc_path else 'unset'})",
            "RUN" if use_exe else f"SKIP (powerstress={'absent on DUT' if powerstress_path else 'unset'})",
        )

        # ── Step 3: Create venv when Step 2 will run ─────────────────────────
        python_cmd = "python3"
        if use_qpc:
            if not _setup_venv(ssh):
                pytest.fail(
                    f"Failed to set up benchmark venv at {_VENV_DIR}. "
                    "Check that python3-venv is installed, /opt/qti-aic is present, "
                    f"and the offline wheel cache at {_WHEEL_CACHE_DIR} was populated "
                    "by running setup_environment.py while the DUT had internet access."
                )
            python_cmd = _VENV_PYTHON

        # ── Step 4: Build and run the orchestrator ────────────────────────────
        # The orchestrator uses os.getcwd() for the run dir, so cd to _REMOTE_RUN_DIR first.
        orch_args = []
        if use_qpc:
            orch_args += [f"--qpc {qpc_path}", f"--mqts {mqts}"]
        if use_exe:
            orch_args += [f"--exe {powerstress_path}"]

        inner_cmd = (
            f"cd {_REMOTE_RUN_DIR} && "
            f"{python_cmd} {_REMOTE_ORCHESTRATOR}"
            + ("" if not orch_args else " " + " ".join(orch_args))
        )
        cmd = f"bash -c '{inner_cmd}'"
        timeout = int(cfg.get("timeout_seconds", 7200))

        logger.info("Running benchmark orchestrator (timeout=%ds): %s", timeout, inner_cmd)
        rc, out, err = ssh.run_command(cmd, sudo=True, timeout=timeout)
        if out.strip():
            logger.info("Orchestrator stdout (last 3000 chars):\n%s", out[-3000:])
        if err.strip():
            logger.warning("Orchestrator stderr (last 500 chars):\n%s", err[-500:])

        # ── Step 5: Retrieve artifacts ────────────────────────────────────────
        remote_run_dir = _find_run_dir(ssh)
        if remote_run_dir:
            logger.info("Retrieving artifacts from: %s", remote_run_dir)
        local_root = _retrieve_artifacts(ssh, remote_run_dir, log_dir)

        # ── Step 5b: Register the orchestrator's HTML report for embedding ────
        # The orchestrator emits report.html at the root of benchmark_run_*. Stash
        # its path on the test node so the conftest report hook embeds it inline in
        # the main HTML report (so management can open the benchmark report directly
        # from the main report, without navigating the logs tree).
        if local_root:
            bench_report = os.path.join(local_root, "report.html")
            if os.path.isfile(bench_report):
                request.node._embedded_report = bench_report
                request.node._embedded_report_title = "AI200 Benchmark Report"
                logger.info("Benchmark HTML report located for embedding: %s", bench_report)
            else:
                logger.warning("Benchmark report.html not found under %s", local_root)

        # ── Step 6: Parse per-step summary ───────────────────────────────────
        orch_log = os.path.join(local_root, "orchestrator.log") if local_root else ""
        step_summary = _parse_step_summary(orch_log)
        if step_summary:
            logger.info("=== Orchestrator FINAL SUMMARY ===")
            for step_name, status in step_summary.items():
                logger.info("  %-45s  %s", step_name, status)
        else:
            logger.warning("Could not parse FINAL SUMMARY from orchestrator.log")

        # ── Step 7: Strict verdict ────────────────────────────────────────────
        failures = []

        # 7a. Orchestrator exit code
        if rc != 0:
            failures.append(
                f"Orchestrator exited with rc={rc} (a step failed). "
                f"stdout tail: {out[-300:]}"
            )

        # 7b. PCIe AER errors
        aer_total = _check_pcie_aer(local_root)
        if aer_total > 0:
            failures.append(
                f"PCIe AER errors detected during run: total={aer_total} "
                f"(see pcie_summary.json for breakdown)"
            )
        else:
            logger.info("PCIe AER check: 0 errors detected")

        # 7c. Crash dumps
        crash_dumps = _check_crash_dumps(local_root)
        if crash_dumps:
            failures.append(
                f"{len(crash_dumps)} crash dump(s) collected during run: "
                + ", ".join(os.path.basename(p) for p in crash_dumps[:5])
            )
        else:
            logger.info("Crash dump check: no dumps collected")

        # 7d. Critical dmesg errors
        dmesg_errors = _check_dmesg_errors(local_root)
        if dmesg_errors:
            failures.append(
                f"{len(dmesg_errors)} critical kernel message(s) in dmesg.log:\n  "
                + "\n  ".join(dmesg_errors[:10])
            )
        else:
            logger.info("dmesg check: no critical errors detected")

        # ── Final assertion ───────────────────────────────────────────────────
        assert not failures, (
            f"Benchmark run FAILED with {len(failures)} issue(s):\n  "
            + "\n  ".join(failures)
        )

        logger.info(
            "Benchmark suite PASSED: all run steps succeeded, 0 AER errors, "
            "no crash dumps, clean dmesg"
        )
        if local_root:
            logger.info(
                "Artifacts retrieved to: %s",
                os.path.relpath(local_root, start=log_dir) if local_root.startswith(log_dir) else local_root,
            )
