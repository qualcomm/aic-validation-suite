#!/usr/bin/env python3
# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""
setup_environment.py — One-shot environment setup for the AI200 Server Validation Framework
============================================================================================

Run this ONCE before executing the server_sanity test suite for the first time
against a new server.

What it does
------------
  Step 1  Install Python packages on THIS machine (pip install -r requirements.txt)
  Step 2  Connect to the DUT over SSH
  Step 3  Update apt and install all required system packages on the DUT
  Step 4  Install kernel-version-specific tools (cpupower, perf)
  Step 5  Post-install configuration (lm-sensors, services, CPU governor)
  Step 5a Stage LLM benchmark wheels (numpy, protobuf) for offline install at test time
  Step 6  Verify all critical tools are functional
  Step 7  Generate summary report and exit

Note
----
  This is the SFT (Server sanity) branch. Only the tooling required by the
  server_sanity test suite is provisioned — the Phoronix / DCPerf / CoreMark /
  STREAM / HPL benchmark installers and the KVM / container / MPI packages used
  only by the non-sanity suites have been removed.

Usage
-----
  python setup_environment.py                        # full setup
  python setup_environment.py --skip-apt             # skip apt (already installed)
  python setup_environment.py --skip-pip             # skip local pip install
  python setup_environment.py --only-pip             # only install local Python packages
  python setup_environment.py --config /path/to/server_config.yaml
  python setup_environment.py --log-level DEBUG      # verbose logging

Exit codes
----------
  0        All tasks succeeded
  N > 0    Number of failed tasks (suitable for CI/CD pipelines)
"""

import sys
import os
import re
import subprocess
import argparse
import logging
import logging.handlers
import json
import platform
import shutil
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

# ---------------------------------------------------------------------------
# Bootstrap: ensure we can import framework even before pip install
# ---------------------------------------------------------------------------
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
CONFIG_PATH         = os.environ.get("SERVER_CONFIG", "config/server_config.yaml")
REQUIREMENTS_FILE   = "requirements.txt"
REPORTS_DIR         = Path("reports")
LOGS_DIR            = Path("logs")
LOG_MAX_BYTES       = 10 * 1024 * 1024   # 10 MB per log file
LOG_BACKUP_COUNT    = 5

PACKAGE_GROUPS = {
    "System / Hardware Info": [
        "build-essential", "dmidecode", "lshw", "pciutils", "usbutils",
        "hwloc", "numactl", "cpuid", "msr-tools", "i2c-tools",
        # Note: setpci is bundled with pciutils — no separate install needed
    ],
    "CPU / Power Tools": [
        "linux-tools-common", "linux-tools-generic", "sysstat", "htop", "iotop",
    ],
    "Performance Benchmarks": [
        "sysbench", "stress-ng", "fio", "libaio-dev",
    ],
    "Storage Tools": [
        "smartmontools", "nvme-cli", "mdadm",
    ],
    "Sensors / Monitoring": [
        "lm-sensors", "ipmitool",
    ],
    "RAS / Error Detection": [
        "rasdaemon",
        # ras-mc-ctl (from rasdaemon) is used by the CPU stress sanity test.
    ],
    "Secure Boot": [
        "mokutil",
    ],
    "Boot / EFI Tools": [
        "efibootmgr", "grub2-common",
    ],
    "Misc Utilities": [
        "wget", "curl", "git", "zip", "unzip", "tar", "python3-pip", "python3.12-venv",
        "jq", "bc",
        "util-linux-extra",  # provides hwclock (required for OS-005 time tests)
    ],
}

SERVICES_TO_ENABLE = ["rasdaemon"]
OPTIONAL_SERVICES  = []

# Remediation hints keyed by task-name fragment (case-insensitive match)
REMEDIATION_HINTS: dict[str, str] = {
    "pip install": (
        "Run: python -m pip install --upgrade pip\n"
        "Then retry: python setup_environment.py --only-pip"
    ),
    "ssh connection": (
        "1. Verify server.ip, ssh_user, ssh_password in config/server_config.yaml\n"
        "2. Test manually: ssh <user>@<ip>\n"
        "3. Ensure SSH is running on DUT: sudo systemctl enable --now ssh\n"
        "4. Check firewall: sudo ufw allow 22"
    ),
    "apt-get update": (
        "1. Check internet/proxy access on the DUT\n"
        "2. Try manually: sudo apt-get update -y\n"
        "3. If behind a proxy, set http_proxy / https_proxy in server_config.yaml"
    ),
    "package group": (
        "1. Some packages may not exist for this Ubuntu version\n"
        "2. Check: apt-cache search <package_name>\n"
        "3. Non-critical packages can be skipped — tests will SKIP gracefully"
    ),
    "kernel-specific": (
        "The kernel-specific linux-tools package may not be in the repo.\n"
        "Generic cpupower (linux-tools-generic) will be used instead.\n"
        "This is non-fatal — CPU frequency tests may still work."
    ),
    "lm-sensors": (
        "Run manually on DUT: sudo sensors-detect --auto\n"
        "Then: sudo systemctl restart kmod"
    ),
    "service": (
        "Check service status on DUT: sudo systemctl status <service>\n"
        "View logs: sudo journalctl -u <service> -n 50"
    ),
    "cpu governor": (
        "Install cpupower: sudo apt-get install -y linux-tools-generic\n"
        "Then: sudo cpupower frequency-set -g performance"
    ),
    "tool verification": (
        "Install the missing tool via apt on the DUT:\n"
        "  sudo apt-get install -y <tool_package>\n"
        "Then re-run: python setup_environment.py --skip-apt"
    ),
}


def _get_remediation(task_name: str) -> str:
    for key, hint in REMEDIATION_HINTS.items():
        if key.lower() in task_name.lower():
            return hint
    return (
        "Review the log file in logs/ for full details.\n"
        "Retry the failed step manually on the DUT, then re-run setup_environment.py."
    )


# ---------------------------------------------------------------------------
# Logging setup
# ---------------------------------------------------------------------------

_logger: logging.Logger | None = None
_log_file: Path | None = None


def setup_logging(log_level: str = "INFO") -> tuple[logging.Logger, Path]:
    """Configure rotating file + console logging. Returns (logger, log_file_path)."""
    global _logger, _log_file
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_file = LOGS_DIR / f"setup_environment_{ts}.log"
    _log_file = log_file

    numeric_level = getattr(logging, log_level.upper(), logging.INFO)

    root = logging.getLogger()
    root.setLevel(logging.DEBUG)

    # Rotating file handler — DEBUG and above
    file_fmt = logging.Formatter(
        fmt="%(asctime)s.%(msecs)03d  %(levelname)-8s  %(name)-30s  %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    fh = logging.handlers.RotatingFileHandler(
        log_file, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUP_COUNT, encoding="utf-8"
    )
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(file_fmt)
    root.addHandler(fh)

    # Console handler — INFO or user-specified level
    console_fmt = logging.Formatter(
        fmt="%(asctime)s  %(levelname)-8s  %(message)s",
        datefmt="%H:%M:%S",
    )
    ch = logging.StreamHandler(sys.stdout)
    ch.setLevel(numeric_level)
    ch.setFormatter(console_fmt)
    root.addHandler(ch)

    _logger = logging.getLogger("setup_environment")
    _logger.info("=" * 64)
    _logger.info("  AI200 Server Validation — Environment Setup")
    _logger.info("  Started: %s", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    _logger.info("  Log file: %s", log_file)
    _logger.info("=" * 64)
    return _logger, log_file


def get_logger() -> logging.Logger:
    return _logger or logging.getLogger("setup_environment")


# ---------------------------------------------------------------------------
# Task tracker
# ---------------------------------------------------------------------------

class TaskResult:
    """Holds the outcome of a single setup operation."""

    def __init__(self, name: str, category: str):
        self.name        = name
        self.category    = category
        self.status      = "pending"
        self.start_time  = time.monotonic()
        self.wall_start  = datetime.now(timezone.utc).isoformat()
        self.end_time: float | None = None
        self.duration_s: float = 0.0
        self.message     = ""
        self.output      = ""
        self.error       = ""
        self.traceback_  = ""
        self.remediation = ""

    def finish(self, status: str, message: str = "",
               output: str = "", error: str = "", tb: str = ""):
        self.end_time   = time.monotonic()
        self.duration_s = round(self.end_time - self.start_time, 3)
        self.status     = status
        self.message    = message
        self.output     = (output or "")[:2000]
        self.error      = (error  or "")[:2000]
        self.traceback_ = (tb     or "")[:3000]
        if status == "failure":
            self.remediation = _get_remediation(self.name)

        log = get_logger()
        icon = {"success": "✓", "warning": "⚠", "failure": "✗",
                "skipped": "–"}.get(status, "?")
        level = (logging.WARNING if status == "warning"
                 else logging.ERROR if status == "failure"
                 else logging.INFO)
        log.log(level, "%s [%s] %s / %s  (%.2fs)",
                icon, status.upper(), self.category, self.name, self.duration_s)
        if message:
            log.log(level, "   %s", message)
        if error:
            log.debug("   stderr: %s", error[:300])
        if tb:
            log.debug("   traceback: %s", tb[:500])

    def to_dict(self) -> dict:
        return {
            "name":        self.name,
            "category":    self.category,
            "status":      self.status,
            "wall_start":  self.wall_start,
            "duration_s":  self.duration_s,
            "message":     self.message,
            "output":      self.output,
            "error":       self.error,
            "traceback":   self.traceback_,
            "remediation": self.remediation,
        }


class TaskTracker:
    """Collects TaskResult objects and produces summary reports."""

    def __init__(self):
        self.results: list[TaskResult] = []
        self.start_time = datetime.now(timezone.utc)
        self._mono_start = time.monotonic()

    def begin(self, name: str, category: str) -> TaskResult:
        t = TaskResult(name, category)
        self.results.append(t)
        get_logger().debug("[BEGIN] %s / %s", category, name)
        return t

    # ------------------------------------------------------------------
    # Aggregates
    # ------------------------------------------------------------------

    @property
    def successes(self) -> list[TaskResult]:
        return [r for r in self.results if r.status in ("success", "warning")]

    @property
    def failures(self) -> list[TaskResult]:
        return [r for r in self.results if r.status == "failure"]

    @property
    def skipped(self) -> list[TaskResult]:
        return [r for r in self.results if r.status == "skipped"]

    @property
    def success_rate(self) -> float:
        attempted = len(self.results) - len(self.skipped)
        if attempted == 0:
            return 100.0
        return round(len(self.successes) / attempted * 100, 1)

    @property
    def total_duration_s(self) -> float:
        return round(time.monotonic() - self._mono_start, 1)

    # ------------------------------------------------------------------
    # System info
    # ------------------------------------------------------------------

    def _system_info(self) -> dict:
        mem_gb: str | float = "unknown"
        try:
            import psutil
            mem_gb = round(psutil.virtual_memory().total / 1024 ** 3, 1)
        except ImportError:
            pass

        disk_info = "unknown"
        try:
            usage = shutil.disk_usage(".")
            disk_info = (f"{usage.free // 1024 ** 3} GB free of "
                         f"{usage.total // 1024 ** 3} GB")
        except Exception:
            pass

        return {
            "os":             platform.platform(),
            "python_version": sys.version.split()[0],
            "hostname":       platform.node(),
            "cpu_count":      os.cpu_count(),
            "memory_gb":      mem_gb,
            "disk":           disk_info,
            "cwd":            str(Path.cwd()),
            "timestamp_utc":  self.start_time.isoformat(),
        }

    # ------------------------------------------------------------------
    # Report building
    # ------------------------------------------------------------------

    def build_report(self) -> dict:
        end_time = datetime.now(timezone.utc)
        return {
            "meta": {
                "report_generated_utc": end_time.isoformat(),
                "total_duration_s":     self.total_duration_s,
                "script":               "setup_environment.py",
                "log_file":             str(_log_file) if _log_file else "",
            },
            "system": self._system_info(),
            "summary": {
                "total_tasks":    len(self.results),
                "succeeded":      len(self.successes),
                "failed":         len(self.failures),
                "skipped":        len(self.skipped),
                "success_rate_%": self.success_rate,
                "overall_status": "PASS" if not self.failures else "FAIL",
            },
            "tasks": {
                "successful": [r.to_dict() for r in self.successes],
                "failed":     [r.to_dict() for r in self.failures],
                "skipped":    [r.to_dict() for r in self.skipped],
            },
        }

    # ------------------------------------------------------------------
    # Text formatting
    # ------------------------------------------------------------------

    def _format_text_report(self, report: dict) -> list[str]:
        W = 72
        lines: list[str] = []

        def hr(char: str = "="):
            lines.append(char * W)

        def section(title: str):
            lines.append("")
            lines.append(title)
            hr("-")

        def row(label: str, value: str, indent: int = 2):
            lines.append(f"{'':>{indent}}{label:<36}{value}")

        hr()
        lines.append("  AI200 SERVER VALIDATION — ENVIRONMENT SETUP REPORT")
        hr()

        # System info
        section("SYSTEM INFORMATION")
        s = report["system"]
        row("OS",               s["os"])
        row("Python",           s["python_version"])
        row("Hostname",         s["hostname"])
        row("CPU cores",        str(s["cpu_count"]))
        row("Memory",           f"{s['memory_gb']} GB")
        row("Disk",             str(s["disk"]))
        row("Working directory", s["cwd"])
        row("Timestamp (UTC)",  s["timestamp_utc"])

        # Summary
        section("EXECUTION SUMMARY")
        sm = report["summary"]
        row("Total tasks attempted",  str(sm["total_tasks"]))
        row("Succeeded",              str(sm["succeeded"]))
        row("Failed",                 str(sm["failed"]))
        row("Skipped",                str(sm["skipped"]))
        row("Success rate",           f"{sm['success_rate_%']}%")
        row("Overall status",         sm["overall_status"])
        row("Total duration",         f"{report['meta']['total_duration_s']} s")
        row("Log file",               report["meta"]["log_file"])

        # Successful tasks
        section("SUCCESSFUL OPERATIONS")
        if report["tasks"]["successful"]:
            for t in report["tasks"]["successful"]:
                tag = "[WARN]" if t["status"] == "warning" else "[OK]  "
                lines.append(
                    f"  {tag} {t['category']:<26} {t['name']:<32} {t['duration_s']:.2f}s"
                )
                if t["message"]:
                    lines.append(f"         {t['message']}")
        else:
            lines.append("  (none)")

        # Skipped tasks
        section("SKIPPED OPERATIONS")
        if report["tasks"]["skipped"]:
            for t in report["tasks"]["skipped"]:
                lines.append(f"  [SKIP] {t['category']:<26} {t['name']}")
                if t["message"]:
                    lines.append(f"         {t['message']}")
        else:
            lines.append("  (none)")

        # Failed tasks
        section("FAILED OPERATIONS")
        if report["tasks"]["failed"]:
            for i, t in enumerate(report["tasks"]["failed"], 1):
                lines.append(f"  [{i}] {t['category']} / {t['name']}")
                lines.append(f"      Duration    : {t['duration_s']:.2f}s")
                err_msg = t["error"] or t["message"] or "unknown error"
                lines.append(f"      Error       : {err_msg}")
                if t["traceback"]:
                    lines.append("      Traceback   :")
                    for tb_line in t["traceback"].splitlines():
                        lines.append(f"        {tb_line}")
                lines.append("      Remediation :")
                for rem_line in t["remediation"].splitlines():
                    lines.append(f"        {rem_line}")
                lines.append("")
        else:
            lines.append("  (none — all attempted tasks succeeded)")

        lines.append("")
        hr()
        lines.append(f"  Report generated: {report['meta']['report_generated_utc']}")
        hr()
        return lines

    # ------------------------------------------------------------------
    # Save reports
    # ------------------------------------------------------------------

    def save_reports(self) -> tuple[Path, Path]:
        """Save JSON and plain-text reports. Returns (json_path, txt_path)."""
        REPORTS_DIR.mkdir(parents=True, exist_ok=True)
        ts = self.start_time.strftime("%Y%m%d_%H%M%S")
        json_path = REPORTS_DIR / f"setup_report_{ts}.json"
        txt_path  = REPORTS_DIR / f"setup_report_{ts}.txt"

        report = self.build_report()

        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2, default=str)

        lines = self._format_text_report(report)
        with open(txt_path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))

        return json_path, txt_path

    def print_console_summary(self):
        """Print the full formatted report to stdout."""
        report = self.build_report()
        lines = self._format_text_report(report)
        print()
        print("\n".join(lines))


# ---------------------------------------------------------------------------
# Global tracker (initialised in main)
# ---------------------------------------------------------------------------
tracker = TaskTracker()


# ---------------------------------------------------------------------------
# Remote helper
# ---------------------------------------------------------------------------

def run_remote(ssh, cmd: str, sudo: bool = False,
               timeout: int = 300) -> tuple[bool, str]:
    """Run a command on the DUT. Returns (success, stdout)."""
    log = get_logger()
    log.debug("  DUT cmd: %s", cmd[:120])
    rc, out, err = ssh.run_command(cmd, sudo=sudo, timeout=timeout)
    if rc != 0 and err.strip():
        log.debug("  stderr: %s", err.strip()[:200])
    return rc == 0, out


def run_remote_full(ssh, cmd: str, sudo: bool = False,
                    timeout: int = 300) -> tuple[bool, str, str]:
    """Run a command on the DUT. Returns (success, stdout, stderr).

    Use this when the caller needs to surface *why* a command failed (e.g. the
    apt error message), instead of just whether it succeeded.
    """
    log = get_logger()
    log.debug("  DUT cmd: %s", cmd[:120])
    rc, out, err = ssh.run_command(cmd, sudo=sudo, timeout=timeout)
    if rc != 0 and err.strip():
        log.debug("  stderr: %s", err.strip()[:200])
    return rc == 0, out, err


# ---------------------------------------------------------------------------
# Step 1: Local pip install
# ---------------------------------------------------------------------------

def step_pip_install() -> bool:
    log = get_logger()
    t = tracker.begin("pip install -r requirements.txt", "Local setup")
    log.info("STEP 1 — Install local Python packages (requirements.txt)")

    if not os.path.exists(REQUIREMENTS_FILE):
        t.finish("failure", error=f"{REQUIREMENTS_FILE} not found")
        return False

    log.info("Running: %s -m pip install -r %s", sys.executable, REQUIREMENTS_FILE)
    try:
        result = subprocess.run(
            [sys.executable, "-m", "pip", "install", "-r", REQUIREMENTS_FILE],
            capture_output=True, text=True,
        )
        if result.returncode == 0:
            t.finish("success", message="All Python packages installed",
                     output=result.stdout[-500:])
            log.info("✓ Python packages installed successfully")
            return True
        else:
            t.finish("failure",
                     error=result.stderr[-500:] or result.stdout[-500:],
                     message=f"pip exited with code {result.returncode}")
            log.error("✗ pip install failed (exit code %d)", result.returncode)
            return False
    except Exception as exc:
        t.finish("failure", error=str(exc), tb=traceback.format_exc())
        log.exception("✗ pip install raised an exception")
        return False


# ---------------------------------------------------------------------------
# Step 2: SSH connection
# ---------------------------------------------------------------------------

def step_connect(config: dict):
    log = get_logger()
    t = tracker.begin("SSH connection", "Connectivity")
    log.info("STEP 2 — Connect to DUT via SSH")
    try:
        from framework.ssh_client import SSHClient
        ssh = SSHClient(config)
        ssh.connect()
        ip = config["server"]["ip"]
        user = config["server"]["ssh_user"]
        t.finish("success", message=f"Connected to {user}@{ip}")
        log.info("✓ Connected to %s@%s", user, ip)
        return ssh
    except Exception as exc:
        t.finish("failure", error=str(exc), tb=traceback.format_exc())
        log.error("✗ SSH connection failed: %s", exc)
        return None


# ---------------------------------------------------------------------------
# Step 3: APT packages
# ---------------------------------------------------------------------------

def _extract_apt_error(apt_output: str) -> str:
    """Pull the most informative line out of failed apt output.

    apt prints progress and notes to stdout but the actionable failure is in
    a line beginning with 'E:' (or a dpkg-lock / permission message).  Return
    the first such line so the setup report shows the *cause* of the failure
    (lock held, unmet dependencies, repo 403, permission denied) rather than
    just the package names.
    """
    if not apt_output:
        return ""
    lines = [ln.strip() for ln in apt_output.splitlines() if ln.strip()]
    # Priority 1: explicit apt error lines.
    for ln in lines:
        if ln.startswith("E:"):
            return ln[:200]
    # Priority 2: common failure signatures anywhere in the output.
    signatures = (
        "could not get lock", "are you root", "permission denied",
        "unable to locate package", "has no installation candidate",
        "temporary failure resolving", "failed to fetch", "unmet dependencies",
        "dpkg was interrupted", "command not found",
    )
    for ln in lines:
        low = ln.lower()
        if any(sig in low for sig in signatures):
            return ln[:200]
    # Fallback: the last non-empty line is usually the summary/error.
    return lines[-1][:200]


def _needs_dpkg_repair(apt_output: str) -> bool:
    """True if apt output indicates dpkg is in a half-configured / interrupted
    state that requires `dpkg --configure -a` before any install can succeed."""
    if not apt_output:
        return False
    low = apt_output.lower()
    return ("dpkg was interrupted" in low) or ("dpkg --configure -a" in low)


def _repair_dpkg(ssh) -> bool:
    """Run `dpkg --configure -a` to recover from an interrupted dpkg state.

    Returns True if the repair command completed successfully.  This is the
    exact action apt itself instructs the operator to take ("you must manually
    run 'sudo dpkg --configure -a'"); when dpkg is interrupted, EVERY subsequent
    apt-get install aborts immediately, so a single repair unblocks the whole run.
    """
    log = get_logger()
    t = tracker.begin("dpkg --configure -a (recovery)", "APT")
    log.warning("  dpkg is in an interrupted state — running 'dpkg --configure -a' to recover")
    ok, out, err = run_remote_full(
        ssh, "dpkg --configure -a 2>&1", sudo=True, timeout=300
    )
    if ok:
        t.finish("success", message="dpkg state repaired")
        log.info("  ✓ dpkg --configure -a completed — retrying installs")
    else:
        detail = _extract_apt_error(out) or (err.strip()[:200] if err else "")
        t.finish("warning",
                 message="dpkg --configure -a failed",
                 error=detail or "unknown error")
        log.warning("  ✗ dpkg --configure -a failed: %s", detail)
    return ok


def step_apt_packages(ssh) -> dict:
    log = get_logger()
    log.info("STEP 3 — Install system packages on DUT (apt)")

    # apt-get update
    t_upd = tracker.begin("apt-get update", "APT")
    ok, out = run_remote(ssh, "apt-get update -y 2>&1", sudo=True, timeout=120)
    if ok:
        t_upd.finish("success", message="Package lists updated")
        log.info("✓ apt-get update complete")
    else:
        t_upd.finish("warning", message="apt-get update failed — continuing",
                     error=out[:300])
        log.warning("⚠ apt-get update failed — continuing anyway")

    # Proactive dpkg health check: if dpkg was left half-configured by a prior
    # interrupted install, every apt-get install below will abort immediately.
    # Detect it once up front and repair before entering the install loop.
    _, probe_out, _ = run_remote_full(
        ssh, "dpkg --audit 2>&1; apt-get install -y --no-download -qq dpkg 2>&1 || true",
        sudo=True, timeout=60,
    )
    all_results: dict[str, bool] = {}
    dpkg_repaired = False
    if _needs_dpkg_repair(probe_out):
        dpkg_repaired = _repair_dpkg(ssh)

    for group_name, packages in PACKAGE_GROUPS.items():
        t_grp = tracker.begin(f"Package group: {group_name}", "APT")
        log.info("  Installing: %s (%d packages)", group_name, len(packages))
        pkg_str = " ".join(packages)
        ok, out = run_remote(
            ssh,
            f"DEBIAN_FRONTEND=noninteractive apt-get install -y {pkg_str} 2>&1",
            sudo=True, timeout=300,
        )
        # Reactive recovery: if the bulk install hit an interrupted dpkg state
        # and we have not repaired it yet this run, repair once and retry the
        # group.  Guarded by dpkg_repaired so we attempt the repair at most once.
        if not ok and not dpkg_repaired and _needs_dpkg_repair(out):
            dpkg_repaired = _repair_dpkg(ssh)
            if dpkg_repaired:
                ok, out = run_remote(
                    ssh,
                    f"DEBIAN_FRONTEND=noninteractive apt-get install -y {pkg_str} 2>&1",
                    sudo=True, timeout=300,
                )
        if ok:
            t_grp.finish("success",
                         message=f"All {len(packages)} packages installed")
            for p in packages:
                all_results[p] = True
        else:
            log.warning("  Bulk install failed for '%s' — trying individually",
                        group_name)
            failed_pkgs: list[str] = []
            first_error: str = ""
            for pkg in packages:
                # apt commands append 2>&1, so the real error text lands in stdout.
                ok_pkg, out_pkg = run_remote(
                    ssh,
                    f"DEBIAN_FRONTEND=noninteractive apt-get install -y {pkg} 2>&1",
                    sudo=True, timeout=120,
                )
                all_results[pkg] = ok_pkg
                if not ok_pkg:
                    failed_pkgs.append(pkg)
                    if not first_error:
                        # Capture the first real apt error (e.g. dpkg lock held,
                        # unmet deps, 403 from repo) so the report shows the cause,
                        # not just "N packages failed".
                        first_error = _extract_apt_error(out_pkg)
                log.debug("    %s %s", "✓" if ok_pkg else "✗", pkg)

            if failed_pkgs:
                err_detail = f"failed: {', '.join(failed_pkgs)}"
                if first_error:
                    err_detail += f"  |  apt said: {first_error}"
                t_grp.finish("warning",
                             message=f"{len(failed_pkgs)} packages failed",
                             error=err_detail)
                if first_error:
                    log.warning("    apt error (%s): %s", group_name, first_error)
            else:
                t_grp.finish("success",
                             message=f"All {len(packages)} packages installed (individually)")

    return all_results


# ---------------------------------------------------------------------------
# Step 4: Kernel-specific tools
# ---------------------------------------------------------------------------

def step_kernel_tools(ssh):
    log = get_logger()
    log.info("STEP 4 — Install kernel-specific tools")
    t = tracker.begin("kernel-specific linux-tools", "APT")

    _, kernel_out = run_remote(ssh, "uname -r")
    kernel = kernel_out.strip()
    log.info("  Kernel version: %s", kernel)

    pkg = f"linux-tools-{kernel}"
    ok, out = run_remote(
        ssh,
        f"DEBIAN_FRONTEND=noninteractive apt-get install -y {pkg} 2>&1",
        sudo=True, timeout=120,
    )
    if ok:
        t.finish("success", message=f"{pkg} installed")
        log.info("✓ %s installed", pkg)
    else:
        t.finish("warning",
                 message=f"{pkg} not available — generic version will be used",
                 error=out[:200])
        log.warning("⚠ %s not available — using generic cpupower", pkg)

    ok_cp, out_cp = run_remote(ssh, "cpupower frequency-info 2>&1 | head -3")
    if ok_cp and "driver" in out_cp:
        log.info("✓ cpupower functional")
    else:
        log.warning("⚠ cpupower not functional")


# ---------------------------------------------------------------------------
# Step 5: Post-install configuration
# ---------------------------------------------------------------------------

def step_configure(ssh):
    log = get_logger()
    log.info("STEP 5 — Post-install configuration")

    # lm-sensors
    t_sens = tracker.begin("lm-sensors configuration", "Configuration")
    ok, _ = run_remote(ssh, "which sensors-detect 2>/dev/null")
    if ok:
        run_remote(ssh, "sensors-detect --auto 2>&1", sudo=True, timeout=60)
        ok_s, out_s = run_remote(ssh, "sensors 2>&1 | head -3")
        t_sens.finish("success" if ok_s else "warning",
                      message=out_s.strip()[:80] if out_s.strip() else "no sensor output")
        log.info("✓ lm-sensors configured")
    else:
        t_sens.finish("warning", message="sensors-detect not found — skipping")
        log.info("  sensors-detect not available — skipping")

    # Services
    for svc in SERVICES_TO_ENABLE:
        t_svc = tracker.begin(f"service: {svc}", "Configuration")
        ok_e, _ = run_remote(
            ssh,
            f"systemctl list-unit-files {svc}.service 2>/dev/null | grep -q {svc}",
        )
        if ok_e:
            ok, _ = run_remote(
                ssh, f"systemctl enable --now {svc} 2>&1", sudo=True, timeout=30
            )
            t_svc.finish("success" if ok else "failure",
                         message=f"{svc} {'enabled' if ok else 'failed to enable'}")
            log.info("%s %s", "✓" if ok else "✗", svc)
        else:
            t_svc.finish("skipped", message=f"{svc} not installed")
            log.info("  ℹ %s not installed — skipping", svc)

    for svc in OPTIONAL_SERVICES:
        ok_e, _ = run_remote(
            ssh,
            f"systemctl list-unit-files {svc}.service 2>/dev/null | grep -q {svc}",
        )
        if ok_e:
            t_svc = tracker.begin(f"service: {svc} (optional)", "Configuration")
            ok, _ = run_remote(
                ssh, f"systemctl enable --now {svc} 2>&1", sudo=True, timeout=30
            )
            t_svc.finish("success" if ok else "warning",
                         message=f"{svc} {'enabled' if ok else 'failed (optional)'}")
            log.info("%s %s (optional)", "✓" if ok else "⚠", svc)

    # CPU governor
    t_gov = tracker.begin("CPU governor", "Configuration")
    ok, _ = run_remote(ssh, "cpupower frequency-set -g performance 2>&1", sudo=True)
    _, gov = run_remote(
        ssh, "cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_governor 2>/dev/null"
    )
    gov = gov.strip() or "unknown"
    if ok:
        t_gov.finish("success", message=f"Governor set to: {gov}")
        log.info("✓ CPU governor: %s", gov)
    else:
        t_gov.finish("warning", message=f"Could not set governor (current: {gov})")
        log.warning("⚠ Could not set CPU governor (current: %s)", gov)


# ---------------------------------------------------------------------------
# Step 5a: Stage LLM benchmark wheels for offline install at test time
#
# The LLM benchmark test (tests/llm_performance/test_llm_benchmarks.py) builds a
# fresh Python venv on the DUT each run and installs numpy + protobuf into it.
# That pip install requires internet — which is not available on factory floors
# after setup. Download the wheels here (while the DUT still has network) into
# a persistent cache the test can install from with --no-index at run time.
#
# Kept in sync with tests/llm_performance/test_llm_benchmarks.py:_setup_venv
# (constants _WHEEL_CACHE_DIR and the pip install package list). If either side
# changes, update both.
# ---------------------------------------------------------------------------

_LLM_WHEEL_CACHE_DIR = "/opt/qaic-benchmark-wheels"
_LLM_WHEEL_PACKAGES  = ["pip", "numpy", "protobuf"]


def step_stage_llm_wheels(ssh) -> bool:
    """Download numpy/protobuf/pip wheels into _LLM_WHEEL_CACHE_DIR on the DUT
    and validate them by performing an offline install into a throwaway venv.

    Non-fatal: a failure here does not abort setup — the LLM benchmark test
    will still catch a missing/broken cache with a clear error message at
    execution time. We warn loudly so the technician sees the problem while
    the DUT still has internet available to retry.
    """
    log = get_logger()
    log.info("STEP 5a — Stage LLM benchmark wheels for offline install")

    t = tracker.begin("LLM wheel cache: download", "Configuration")

    # Ensure pip is available on the DUT before attempting to download.
    ok_pip, _ = run_remote(ssh, "python3 -m pip --version 2>/dev/null")
    if not ok_pip:
        t.finish("warning",
                 message="python3 -m pip not available on DUT — skipping wheel stage")
        log.warning("⚠ python3-pip not present on DUT — LLM offline wheel cache "
                    "will not be created. The LLM benchmark test will fail without "
                    "internet access at run time. Install python3-pip and re-run.")
        return False

    # Create the cache dir readable by the test's later `sudo pip install`.
    run_remote(
        ssh,
        f"mkdir -p {_LLM_WHEEL_CACHE_DIR} && chmod 0755 {_LLM_WHEEL_CACHE_DIR}",
        sudo=True, timeout=10,
    )

    pkgs = " ".join(_LLM_WHEEL_PACKAGES)
    ok_dl, out = run_remote(
        ssh,
        f"python3 -m pip download {pkgs} --dest {_LLM_WHEEL_CACHE_DIR} 2>&1",
        sudo=True, timeout=600,
    )
    if not ok_dl:
        t.finish("failure",
                 error="pip download failed",
                 message=(out.strip().splitlines()[-1] if out.strip() else "")[:120])
        log.warning("⚠ Failed to download LLM benchmark wheels: %s",
                    (out or "").strip()[-300:])
        log.warning("The LLM benchmark test will fail without internet at run time. "
                    "Fix connectivity and re-run: python setup_environment.py --skip-apt")
        return False

    # List cached wheels for visibility.
    _, listing = run_remote(ssh, f"ls -1 {_LLM_WHEEL_CACHE_DIR}/*.whl 2>/dev/null | wc -l")
    n_wheels = listing.strip() or "?"
    log.info("  Downloaded %s wheel(s) into %s", n_wheels, _LLM_WHEEL_CACHE_DIR)
    t.finish("success", message=f"{n_wheels} wheels cached at {_LLM_WHEEL_CACHE_DIR}")

    # ── Validation: offline install into a scratch venv ──────────────────────
    t_val = tracker.begin("LLM wheel cache: offline-install validation", "Configuration")
    scratch = "/tmp/qaic-wheel-validate-venv"
    validate_cmd = (
        f"rm -rf {scratch} && "
        f"python3 -m venv {scratch} && "
        f"{scratch}/bin/python -m pip install --no-index "
        f"--find-links={_LLM_WHEEL_CACHE_DIR} --upgrade {pkgs} >/dev/null 2>&1 && "
        f"{scratch}/bin/python -c 'import numpy, google.protobuf; print(\"OK\")' && "
        f"rm -rf {scratch}"
    )
    ok_v, out_v = run_remote(ssh, validate_cmd, sudo=True, timeout=180)
    if ok_v and "OK" in (out_v or ""):
        t_val.finish("success", message="offline install verified (numpy + protobuf import)")
        log.info("✓ Offline wheel install validated (numpy + google.protobuf import cleanly)")
        return True
    else:
        t_val.finish("failure",
                     error="offline install validation failed",
                     message=(out_v.strip().splitlines()[-1] if (out_v or "").strip() else "")[:120])
        log.warning("⚠ Offline install validation FAILED. The wheels were downloaded "
                    "but cannot be installed offline. Detail: %s",
                    (out_v or "").strip()[-400:])
        # Clean up scratch dir in case it was left behind.
        run_remote(ssh, f"rm -rf {scratch}", sudo=True, timeout=10)
        return False


# Step 6: Verification
# ---------------------------------------------------------------------------

def step_verify(ssh) -> list[str]:
    log = get_logger()
    log.info("STEP 6 — Verify critical tools")

    # (display name, binary to probe with `command -v`, version command).
    # The version command must NOT be piped through `head` — a pipeline returns
    # the exit status of the LAST stage (head), which is always 0, so a missing
    # tool would falsely verify.  We gate on `command -v <binary>` first, then
    # run the version command and reject empty / "command not found" output.
    checks = [
        ("sysbench",              "sysbench",    "sysbench --version 2>&1"),
        ("stress-ng",             "stress-ng",   "stress-ng --version 2>&1"),
        ("fio",                   "fio",         "fio --version 2>&1"),
        ("ipmitool",              "ipmitool",    "ipmitool -V 2>&1"),
        ("numactl",               "numactl",     "numactl --version 2>&1"),
        ("cpupower",              "cpupower",    "cpupower --version 2>&1"),
        ("smartctl",              "smartctl",    "smartctl --version 2>&1"),
        ("nvme",                  "nvme",        "nvme version 2>&1"),
        ("rasdaemon",             "rasdaemon",   "rasdaemon --version 2>&1"),
        ("sensors",               "sensors",     "sensors 2>&1"),
        ("lspci",                 "lspci",       "lspci --version 2>&1"),
        ("mokutil",               "mokutil",     "mokutil --version 2>&1"),
        ("efibootmgr",            "efibootmgr",  "efibootmgr --version 2>&1"),
        ("python3",               "python3",     "python3 --version 2>&1"),
        ("git",                   "git",         "git --version 2>&1"),
    ]

    missing: list[str] = []
    for name, binary, cmd in checks:
        t = tracker.begin(f"Tool verification: {name}", "Verification")
        # Gate on `command -v <binary>` so a missing tool fails fast instead of
        # the version command's "command not found" being mistaken for output.
        if binary:
            full_cmd = f"command -v {binary} >/dev/null 2>&1 && {cmd}"
        else:
            full_cmd = cmd
        ok, out = run_remote(ssh, full_cmd)
        first = out.strip().splitlines()[0].strip() if out.strip() else ""
        is_error = (not first) or ("command not found" in first.lower()) \
            or ("not installed" in first.lower())
        if ok and first and not is_error:
            t.finish("success", message=first[:60])
            log.info("  ✓ %-28s %s", name, first[:50])
        else:
            t.finish("failure",
                     error=f"{name} not found or returned no version output",
                     message=f"{name} NOT AVAILABLE")
            log.warning("  ✗ %-28s NOT AVAILABLE", name)
            missing.append(name)

    log.info("Tools verified: %d / %d", len(checks) - len(missing), len(checks))
    return missing


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="One-shot environment setup for the AI200 Server Validation Framework",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("--config", default=CONFIG_PATH,
                        help=f"Path to server_config.yaml (default: {CONFIG_PATH})")
    parser.add_argument("--skip-pip", action="store_true",
                        help="Skip local pip install")
    parser.add_argument("--skip-apt", action="store_true",
                        help="Skip apt package installation on DUT")
    parser.add_argument("--only-pip", action="store_true",
                        help="Only install local Python packages, do not connect to DUT")
    parser.add_argument("--log-level", default="INFO",
                        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
                        help="Console log verbosity (default: INFO)")
    return parser.parse_args()


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    global tracker
    args = parse_args()
    log, log_file = setup_logging(args.log_level)
    tracker = TaskTracker()

    log.info("Arguments: %s", vars(args))

    # Step 1: Local pip install
    if args.skip_pip:
        t = tracker.begin("pip install -r requirements.txt", "Local setup")
        t.finish("skipped", message="--skip-pip specified")
        log.info("STEP 1 — Skipping local pip install (--skip-pip)")
    else:
        ok = step_pip_install()
        if not ok:
            log.critical("pip install failed — cannot continue without dependencies")
            _finalise(log)
            sys.exit(len(tracker.failures))

    if args.only_pip:
        log.info("--only-pip specified — stopping after pip install")
        _finalise(log)
        sys.exit(len(tracker.failures))

    # Load config — yaml + config_loader are available now (installed in Step 1)
    try:
        from framework.config_loader import load_config
        config = load_config(server_path=args.config)
        log.info("Config loaded from: %s", args.config)
        log.debug("Server IP: %s", config.get("server", {}).get("ip", "?"))
    except FileNotFoundError:
        log.critical("Config file not found: %s", args.config)
        log.critical("Edit config/server_config.yaml with your server details first.")
        t = tracker.begin("Load config", "Local setup")
        t.finish("failure", error=f"File not found: {args.config}")
        _finalise(log)
        sys.exit(len(tracker.failures))

    # Step 2: SSH connection
    ssh = step_connect(config)
    if ssh is None:
        log.critical("Cannot proceed without SSH connection")
        _finalise(log)
        sys.exit(len(tracker.failures))

    try:
        # Step 3: APT packages
        if args.skip_apt:
            t = tracker.begin("apt-get install (all groups)", "APT")
            t.finish("skipped", message="--skip-apt specified")
            log.info("STEP 3 — Skipping apt package installation (--skip-apt)")
        else:
            step_apt_packages(ssh)

        # Step 4: Kernel tools
        if args.skip_apt:
            t = tracker.begin("kernel-specific linux-tools", "APT")
            t.finish("skipped", message="--skip-apt specified")
        else:
            step_kernel_tools(ssh)

        # Step 5: Post-install configuration
        step_configure(ssh)

        # Step 5a: Stage offline LLM benchmark wheels (numpy, protobuf, pip)
        # so the LLM benchmark test can run without internet on the factory floor.
        step_stage_llm_wheels(ssh)

        # Step 6: Verification
        step_verify(ssh)

    finally:
        ssh.disconnect()
        log.info("SSH session closed")

    _finalise(log)
    sys.exit(len(tracker.failures))


def _finalise(log: logging.Logger):
    """Save reports, print console summary, log file paths."""
    try:
        json_path, txt_path = tracker.save_reports()
        log.info("Reports saved:")
        log.info("  JSON : %s", json_path)
        log.info("  Text : %s", txt_path)
        log.info("  Log  : %s", _log_file)
    except Exception as exc:
        log.error("Failed to save reports: %s", exc)

    tracker.print_console_summary()

    n_fail = len(tracker.failures)
    if n_fail == 0:
        log.info("✓ Setup completed successfully. Run the test suite with:")
        log.info("    python -m pytest tests/ -m 'not slow' -v")
    else:
        log.warning("⚠ Setup completed with %d failure(s). "
                    "See reports/ for remediation steps.", n_fail)


if __name__ == "__main__":
    main()
