# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
# pcie_test.py
import argparse
import subprocess
import time
import logging
import os
import sys
import shutil
from datetime import datetime
from typing import List

"""
Automate PowerStress test cases across multiple devices.
Default (example):
- workloads: PCIE, PCIETX, PCIERX
- devices: 0-191
Run workloads in order with all devices at once.
Notes:
- On Windows, the executable is commonly .\PowerStress or PowerStress.exe.
- You can pass a full path to the executable with --exe.
- All devices are passed in a single command using -d 0,1,2 format.
- Output is written to logs/<timestamp>/output.txt.
- The Workload folder is copied from the PowerStress executable's directory
  to the current working directory before running.
"""

logger = logging.getLogger("powerstress_runner")
logger.setLevel(logging.INFO)
_stream_handler = logging.StreamHandler(sys.stdout)
_stream_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
logger.addHandler(_stream_handler)


def detect_default_exe() -> str:
    # Prefer Windows-style default if on Windows
    if os.name == "nt":
        return r".\PowerStress"
    return "./PowerStress"


def copy_workload_folder(exe: str) -> None:
    """Copy the Workload folder from the PowerStress executable's directory to CWD."""
    exe_dir = os.path.dirname(os.path.abspath(exe))
    workload_src = os.path.join(exe_dir, "Workload")
    workload_dst = os.path.join(os.getcwd(), "Workload")
    if os.path.isdir(workload_src):
        if os.path.exists(workload_dst):
            logger.info(f"Workload folder already exists at {workload_dst}, removing and re-copying.")
            shutil.rmtree(workload_dst)
        shutil.copytree(workload_src, workload_dst)
        logger.info(f"Copied Workload folder from {workload_src} to {workload_dst}")
    else:
        logger.warning(f"Workload folder not found at {workload_src}, skipping copy.")


def build_command(
    exe: str,
    workload: str,
    devices: str,
    runtime: int,
    extra_args: List[str] = None,
) -> List[str]:
    # Always include -datamode; -d denotes device selection (comma-separated for multiple devices)
    cmd = [
        exe, "-w", workload, "-datamode",
        "-d", devices,
        "-runtime", str(runtime),
    ]
    if extra_args:
        cmd += extra_args
    return cmd


def run_once(
    exe: str,
    workload: str,
    devices: str,
    runtime: int,
    output_file: str,
    sleep_between: int,
    fail_stop: bool,
    dry_run: bool,
    extra_args: List[str] = None,
) -> int:
    cmd = build_command(exe, workload, devices, runtime, extra_args)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    if dry_run:
        logger.info(f"DRY RUN: {' '.join(cmd)}")
        try:
            with open(output_file, "a", encoding="utf-8") as lf:
                lf.write(f"[{timestamp}] DRY RUN: {' '.join(cmd)}\n")
                lf.flush()
        except Exception:
            pass
        return 0
    logger.info(f"Running: {' '.join(cmd)}")
    logger.info(f"Output log: {output_file}")
    with open(output_file, "a", encoding="utf-8") as lf:
        lf.write(f"[{timestamp}] Command: {' '.join(cmd)}\n")
        lf.flush()
        try:
            proc = subprocess.run(cmd, stdout=lf, stderr=lf, text=True)
            rc = proc.returncode
        except FileNotFoundError:
            # Try appending .exe on Windows if not found
            if os.name == "nt" and not exe.lower().endswith(".exe"):
                exe_exe = exe + ".exe"
                cmd[0] = exe_exe
                logger.warning(f"Executable not found, retrying with: {exe_exe}")
                logger.warning(f"Retry command: {' '.join(cmd)}")
                try:
                    proc = subprocess.run(cmd, stdout=lf, stderr=lf, text=True)
                    rc = proc.returncode
                except Exception as e:
                    lf.write(f"\nException: {e}\n")
                    rc = 127
            else:
                lf.write("\nException: Executable not found\n")
                rc = 127
        except Exception as e:
            lf.write(f"\nException: {e}\n")
            rc = 1
        lf.write(f"\nExit code: {rc}\n")
        lf.flush()
    if rc == 0:
        logger.info(f"Completed ({workload}) rc=0")
    else:
        logger.error(f"Failed ({workload}) rc={rc}")
        if fail_stop:
            logger.error("Stopping due to failure (fail-stop enabled).")
            return rc
    if sleep_between > 0:
        logger.info(f"Sleeping {sleep_between} seconds before next run...")
        time.sleep(sleep_between)
    return rc


def parse_devices(value: str) -> List[int]:
    devices = []
    for part in value.split(","):
        part = part.strip()
        if "-" in part:
            start, end = part.split("-", 1)
            devices.extend(range(int(start.strip()), int(end.strip()) + 1))
        else:
            devices.append(int(part))
    return devices


def parse_list_strs(csv_values: str) -> List[str]:
    return [x.strip() for x in csv_values.split(",") if x.strip()]


def main():
    parser = argparse.ArgumentParser(description="Automate PowerStress test cases across multiple devices.")
    parser.add_argument("--exe", type=str, default=detect_default_exe(),
                        help="Path to PowerStress executable.")
    parser.add_argument(
        "--devices", type=str, default="0-191",
        help="Comma-separated device numbers or ranges (default: 0-191). Example: --devices 0-10,11"
    )
    parser.add_argument(
        "--qids", type=str, default=None,
        help=(
            "Comma-separated QIDs or ranges to use, e.g. --qids 0,1,4,5 or "
            "--qids 0-23 or --qids 0-7,16-23. Ranges are inclusive on both ends. "
            "Takes precedence over --devices when provided."
        ),
    )
    parser.add_argument(
        "--log-dir", dest="log_dir", type=str, default=None,
        help="Directory where per-workload output files are written. "
             "Defaults to the current working directory.",
    )
    args = parser.parse_args()

    # --- Defaults (no longer exposed as CLI options) ---
    sleep_between: int = 5
    dry_run: bool = False
    workloads = parse_list_strs("PCIE,PCIETX,PCIERX")
    fail_stop: bool = False
    extra_args = None
    # ---------------------------------------------------

    devices_list = parse_devices(args.qids if args.qids else args.devices)
    # Convert devices list to comma-separated string for the command
    devices_str = ",".join(str(d) for d in devices_list)

    # runtime = number_of_socs * 2 + 180  (seconds)
    runtime = len(devices_list) * 2 + 180

    # Output files go directly into log_dir (no timestamp subfolder)
    log_dir = args.log_dir if args.log_dir else "."
    os.makedirs(log_dir, exist_ok=True)

    # Copy Workload folder from PowerStress exe directory to CWD before running
    copy_workload_folder(args.exe)

    # Summary
    logger.info("PowerStress automation started with configuration:")
    logger.info(f" exe       : {args.exe}")
    logger.info(f" sleep     : {sleep_between}s")
    logger.info(f" devices   : {devices_str}")
    logger.info(f" runtime   : {runtime}s  ({len(devices_list)} SOCs × 2 + 180)")
    logger.info(f" workloads : {workloads}")
    logger.info(f" fail-stop : {fail_stop}")
    logger.info(f" log dir   : {log_dir}")

    total_runs = 0
    failures = 0
    try:
        for w in workloads:
            output_file = os.path.join(log_dir, f"host_to_qid_{w.lower()}_bw.txt")
            rc = run_once(
                exe=args.exe,
                workload=w,
                devices=devices_str,
                runtime=runtime,
                output_file=output_file,
                sleep_between=sleep_between,
                fail_stop=fail_stop,
                dry_run=dry_run,
                extra_args=extra_args,
            )
            total_runs += 1
            if rc != 0:
                failures += 1
                if fail_stop:
                    raise SystemExit(rc)
    except KeyboardInterrupt:
        logger.error("Interrupted by user.")
    finally:
        logger.info(f"Runs completed: {total_runs}, failures: {failures}")
        logger.info(f"Output dir: {log_dir}")

    sys.exit(0 if failures == 0 else 1)


if __name__ == "__main__":
    main()
