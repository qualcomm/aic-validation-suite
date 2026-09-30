# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""Shared helpers for the tests/reset/ package.

Reused by every reset test in this package (FLR, SBR, system reboot, BMC reboot).
Not collected by pytest (no Test* classes, underscore-prefixed module name).

Design contract
---------------
- All SSH commands are issued via ``ssh.run_command(cmd, sudo=True, timeout=...)``
  so they are auto-captured in the per-test ``commands.log``.
- Helpers return rich dicts / ResetResult instances; callers decide how to assert.
- Helpers never raise for expected failure states — they return a result with a
  ``failure_classification`` string and let callers decide whether to stop.
- MHI SoC reset is always attempted on bad SoCs (no config gate); the exact sysfs
  interface is probed at runtime so the code doesn't break if the path changes.
"""
import dataclasses
import json
import logging
import os
import re
import time
from typing import Dict, List, Optional, Tuple

# Re-export ssh/boot helpers so reset tests only need to import from here.
from tests.pcie.test_qaic_health import (
    _DRIVER_NOT_LOADED_MSGS,   # noqa: F401 — re-exported for health_check
    _QAIC_UTIL,
    _parse_qaic_util,
    _qaic_util_available,
    _run_qaic_util,
)
from tests.pcie.test_pcie_switch import _norm_bdf
from tests.boot.test_boot_validation import _reconnect_ssh, _wait_for_ssh  # noqa: F401

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Failure / classification constants
# ---------------------------------------------------------------------------

FC_PF_NOT_FOUND = "PF_NOT_FOUND"
FC_PF_DRIVER_NOT_BOUND = "PF_DRIVER_NOT_BOUND"
FC_PF_RESET_IFACE_MISSING = "PF_RESET_INTERFACE_MISSING"
FC_BASELINE_FAILED = "BASELINE_HEALTHCHECK_FAILED"
FC_FLR_IOCTL = "FLR_RESET_IOCTL_FAILURE"
FC_FLR_CMD = "FLR_RESET_COMMAND_FAILURE"
FC_PCI_MISSING = "FLR_DEVICE_MISSING_FROM_PCI_ENUMERATION"
FC_DRIVER_REBIND = "FLR_DRIVER_REBIND_FAILURE"
FC_DEVICE_QUERY = "FLR_DEVICE_QUERY_FAILURE"
FC_SILENT = "FLR_SILENT_FUNCTIONAL_FAILURE"
FC_CRASH = "FLR_SYSTEM_CRASH"
FC_VISIBILITY_LOSS = "FLR_VISIBILITY_LOSS"
FC_LINK_NOT_RECOVERED = "FLR_LINK_NOT_RECOVERED"
FC_POSTCHECK_FAILED = "FLR_POSTCHECK_FAILED"
FC_INVALID_RESET_COUNT = "INVALID_CONFIG_RESET_COUNT"

# SBR-specific failure codes
FC_SBR_CMD   = "SBR_RESET_COMMAND_FAILURE"   # setpci assert or de-assert failed
FC_SBR_IOCTL = "SBR_RESET_IOCTL_FAILURE"     # setpci not installed / permission denied

# dmesg patterns that classify as a hard crash / critical failure
_DMESG_CRASH_PATTERNS = re.compile(
    r"(Kernel panic|Call Trace|BUG: |RIP:|general protection fault"
    r"|Unable to handle kernel|fatal error|QAIC: Critical)",
    re.IGNORECASE,
)
# dmesg patterns that classify as a PCIe / driver-init / ioctl failure
_DMESG_PCIE_PATTERNS = re.compile(
    r"(Inappropriate ioctl for device"
    r"|PCIe Bus Error"
    r"|AER: Uncorrected"
    r"|failed to initialize driver"
    r"|Failed to obtain device IDs"
    r"|qaic.*error|mhi.*error)",
    re.IGNORECASE,
)

# Default config values
_DEFAULT_RESET_COUNT = 1
_DEFAULT_RECOVERY_TIMEOUT = 60
_DEFAULT_RECOVERY_POLL = 2
_DEFAULT_MHI_TIMEOUT = 90
_FLR_RECOVERY_POLL_SECONDS = 10.0   # hardcoded poll interval for FLR recovery

# Maximum number of MHI SoC reset attempts for unrecovered SoCs after FLR.
# After each attempt, the test waits 30s then re-polls; only still-unhealthy
# SoCs are retried.  The test verdict is unaffected — this is purely a
# best-effort teardown so the setup is available for subsequent test cases.
MAX_RECOVERY_ATTEMPTS = 3

# MHI sysfs locations to probe (checked in order)
_MHI_SYSFS_SEARCH_ROOTS = [
    "/sys/bus/mhi/devices",
    "/sys/kernel/debug/mhi",
]

# ---------------------------------------------------------------------------
# ResetResult — structured result model
# ---------------------------------------------------------------------------

@dataclasses.dataclass
class ResetResult:
    """Structured result model for one reset test run (all PFs combined)."""
    testcase_name: str = ""
    pf_bdfs: List[str] = dataclasses.field(default_factory=list)
    baseline_health_passed: bool = False
    reset_command_passed: bool = False
    pci_reenumeration_passed: bool = False
    driver_rebind_passed: bool = False
    device_query_passed: bool = False
    workload_passed: bool = False
    dmesg_error_signatures: List[str] = dataclasses.field(default_factory=list)
    configured_reset_count: int = 0
    attempted_reset_count: int = 0
    completed_reset_count: int = 0
    passed_iteration_count: int = 0
    failed_iteration_count: int = 0
    first_failure_iteration: Optional[int] = None
    failure_classification: str = ""
    final_status: str = "PENDING"   # PASS | FAIL | ERROR | SKIP
    evidence_paths: List[str] = dataclasses.field(default_factory=list)
    mhi_recovery: List[dict] = dataclasses.field(default_factory=list)
    per_pf_results: List[dict] = dataclasses.field(default_factory=list)

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)


# ---------------------------------------------------------------------------
# Config resolution helpers
# ---------------------------------------------------------------------------

def resolve_flr_config(config: dict) -> dict:
    """Read tests.ai200_pf_flr, validate, apply defaults, log resolved params.

    Args:
        config: Full server config dict (the ``config`` fixture value).

    Returns:
        Resolved config dict with all keys guaranteed present.

    Raises:
        pytest.fail: If reset_count is present but invalid (< 1 or non-integer).
    """
    import pytest  # local import keeps module importable without pytest installed
    raw = config.get("tests", {}).get("ai200_pf_flr", {})

    # reset_count validation
    rc_raw = raw.get("reset_count")
    if rc_raw is None:
        reset_count = _DEFAULT_RESET_COUNT
    else:
        try:
            reset_count = int(rc_raw)
        except (TypeError, ValueError):
            pytest.fail(
                f"[{FC_INVALID_RESET_COUNT}] tests.ai200_pf_flr.reset_count "
                f"must be an integer, got: {rc_raw!r}"
            )
        if reset_count < 1:
            pytest.fail(
                f"[{FC_INVALID_RESET_COUNT}] tests.ai200_pf_flr.reset_count "
                f"must be > 0, got: {reset_count}"
            )

    cfg = {
        "enabled":                    bool(raw.get("enabled", True)),
        "reset_count":                reset_count,
        "recovery_timeout_seconds":   float(
            raw.get("recovery_timeout_seconds", _DEFAULT_RECOVERY_TIMEOUT)
        ),
        # recovery_poll_interval_seconds is hardcoded to _FLR_RECOVERY_POLL_SECONDS
        # (10 s) and not configurable — enough polling cycles without hammering
        # qaic-util on a 192-device fleet.
        "recovery_poll_interval_seconds": _FLR_RECOVERY_POLL_SECONDS,
        "stop_on_first_failure":      bool(raw.get("stop_on_first_failure", True)),
        "mhi_recovery_timeout_seconds": float(
            raw.get("mhi_recovery_timeout_seconds", _DEFAULT_MHI_TIMEOUT)
        ),
        "flr_settle_seconds":         float(raw.get("flr_settle_seconds", 20.0)),
    }

    logger.info(
        "Resolved FLR config:\n"
        "  enabled=%s\n"
        "  reset_count=%d  flr_settle=%ss\n"
        "  recovery_timeout=%ss  recovery_poll=%ss (hardcoded)\n"
        "  stop_on_first_failure=%s\n"
        "  mhi_recovery_timeout=%ss",
        cfg["enabled"],
        cfg["reset_count"], cfg["flr_settle_seconds"],
        cfg["recovery_timeout_seconds"], cfg["recovery_poll_interval_seconds"],
        cfg["stop_on_first_failure"],
        cfg["mhi_recovery_timeout_seconds"],
    )
    return cfg


def validate_iteration_count(cfg: dict, key: str, default: int) -> int:
    """Return cfg[key] as an int > 0, or ``default`` with a warning.

    Calls ``pytest.fail`` with a classified tag if the key is present but invalid.
    """
    import pytest
    val = cfg.get(key)
    if val is None:
        logger.warning("%s not set — using default %d", key, default)
        return default
    try:
        n = int(val)
    except (TypeError, ValueError):
        pytest.fail(f"[INVALID_CONFIG_{key.upper()}] {key} must be integer, got {val!r}")
    if n < 1:
        pytest.fail(f"[INVALID_CONFIG_{key.upper()}] {key} must be > 0, got {n}")
    return n


# ---------------------------------------------------------------------------
# PF discovery
# ---------------------------------------------------------------------------

def discover_ai200_pfs(ssh, qaic_snap: Optional[dict] = None) -> List[str]:
    """Discover AI200 PF BDFs from lspci and qaic-util.

    Uses ``lspci -D`` filtered for AI200 / Qualcomm vendor IDs plus
    ``qaic-util`` ``pci_address`` fields as a cross-reference.
    Returns an ordered, deduped list of normalised ``DDDD:BB:DD.F`` BDF strings.

    Args:
        ssh:        SSH fixture.
        qaic_snap:  Optional pre-fetched result of ``snapshot_qaic()``.  When
                    supplied the qaic-util cross-reference step reuses this
                    snapshot instead of issuing a second ``qaic-util -j`` call.
                    Pass the same snapshot that will later be used for the
                    baseline health check to avoid a redundant SSH round-trip.
    """
    bdfs: List[str] = []

    # Primary: lspci -D grep for AI200 / Qualcomm AI / Cloud AI 100
    rc, out, _ = ssh.run_command(
        "lspci -D 2>/dev/null | grep -iE 'ai200|cloud ai|qualcomm.*ai|1de0:' | head -32"
    )
    if rc == 0 and out.strip():
        for line in out.splitlines():
            m = re.match(r"^((?:[0-9a-f]{4}:)?[0-9a-f]{2}:[0-9a-f]{2}\.[0-9a-f])", line.strip())
            if m:
                bdf = _norm_bdf(m.group(1))
                if bdf not in bdfs:
                    bdfs.append(bdf)

    # Fallback: Qualcomm vendor 17cb (Cloud AI 100 PCI device)
    if not bdfs:
        rc, out, _ = ssh.run_command(
            "lspci -D 2>/dev/null | grep -i '17cb:' | head -32"
        )
        if rc == 0 and out.strip():
            for line in out.splitlines():
                m = re.match(r"^((?:[0-9a-f]{4}:)?[0-9a-f]{2}:[0-9a-f]{2}\.[0-9a-f])", line.strip())
                if m:
                    bdf = _norm_bdf(m.group(1))
                    if bdf not in bdfs:
                        bdfs.append(bdf)

    # Cross-reference: merge BDFs from qaic-util pci_address fields.
    # Reuse the caller-supplied snapshot when available to avoid a redundant
    # qaic-util -j SSH call; fall back to a fresh query only if not provided.
    if qaic_snap and qaic_snap.get("ok"):
        for bdf_key in qaic_snap.get("by_bdf", {}):
            bdf = _norm_bdf(bdf_key)
            if bdf not in bdfs:
                bdfs.append(bdf)
    elif _qaic_util_available(ssh):
        _, out, devices = _run_qaic_util(ssh, timeout=20)
        for dev in devices:
            pci = (dev.get("pci_address") or "").strip()
            if pci:
                bdf = _norm_bdf(pci)
                if bdf not in bdfs:
                    bdfs.append(bdf)

    if bdfs:
        logger.info("Discovered AI200 PF BDFs: %s", bdfs)
    else:
        logger.warning("No AI200 PF BDFs discovered via lspci or qaic-util")
    return bdfs


# ---------------------------------------------------------------------------
# Per-PF status probes
# ---------------------------------------------------------------------------

def pf_present(ssh, bdf: str) -> bool:
    """Return True if ``lspci -s <bdf>`` returns at least one line."""
    rc, out, _ = ssh.run_command(f"lspci -s {bdf} 2>/dev/null")
    return rc == 0 and bool(out.strip())


def driver_bound(ssh, bdf: str) -> str:
    """Return the driver name if a driver is bound to this PF, else ''."""
    rc, out, _ = ssh.run_command(
        f"readlink /sys/bus/pci/devices/{bdf}/driver 2>/dev/null"
    )
    if rc == 0 and out.strip():
        # symlink target is like ../../../../bus/pci/drivers/qaic
        return os.path.basename(out.strip())
    return ""


def reset_iface_exists(ssh, bdf: str) -> bool:
    """Return True if the sysfs reset node exists for this PF."""
    rc, _, _ = ssh.run_command(
        f"test -e /sys/bus/pci/devices/{bdf}/reset 2>/dev/null"
    )
    return rc == 0


# ---------------------------------------------------------------------------
# Functional health check
# ---------------------------------------------------------------------------

def health_check(
    ssh,
    cfg: dict,
    label: str = "",
    qaic_snap: Optional[dict] = None,
) -> Tuple[bool, dict]:
    """Run the functional health check configured in cfg.

    Mode A (default): qaic-util — all devices must report Status:Ready.
    Mode B: workload_cmd from cfg — rc == 0 means healthy.

    Args:
        ssh:        SSH fixture.
        cfg:        Resolved FLR config dict.
        label:      Short label for logging (e.g. 'baseline', 'post-reset iter 3').
        qaic_snap:  Optional pre-fetched result of ``snapshot_qaic()``; when
                    supplied the device-query mode skips the extra SSH call.

    Returns:
        (passed: bool, evidence: dict)
    """
    pfx = f"[{label}] " if label else ""

    # Device-query path: use pre-fetched snapshot when available
    t0 = time.monotonic()

    if qaic_snap and qaic_snap.get("ok"):
        # Consume the pre-fetched snapshot — no extra SSH
        devices_by_bdf = qaic_snap["by_bdf"]
        rc = 0
        out = qaic_snap.get("raw", "")[:2000]
        not_ready = [
            f"BDF:{bdf} status={info.get('status','?')}"
            for bdf, info in devices_by_bdf.items()
            if info.get("status", "").lower() != "ready"
        ]
        passed = not not_ready and bool(devices_by_bdf)
        if not devices_by_bdf:
            passed = False
            reason = "snapshot returned no devices"
        else:
            reason = "; ".join(not_ready) if not_ready else "all Ready"
    else:
        # Fresh query via -j (preferred) or -q fallback
        snap = snapshot_qaic(ssh, timeout=30)
        if snap["ok"]:
            rc = 0
            out = snap.get("raw", "")[:2000]
            devices_by_bdf = snap["by_bdf"]
            not_ready = [
                f"BDF:{bdf} status={info.get('status','?')}"
                for bdf, info in devices_by_bdf.items()
                if info.get("status", "").lower() != "ready"
            ]
            passed = not not_ready and bool(devices_by_bdf)
            reason = "; ".join(not_ready) if not_ready else "all Ready"
            if not devices_by_bdf:
                passed = False
                reason = "qaic-util returned no devices"
        else:
            # Final fallback: legacy -q parser
            rc, out, devices = _run_qaic_util(ssh, timeout=30)
            if rc != 0:
                passed = False
                reason = f"qaic-util returned rc={rc}"
            elif not devices:
                passed = False
                reason = "qaic-util returned no devices"
            else:
                not_ready = [
                    f"QID {d['qid']} PCI:{d.get('pci_address','?')} "
                    f"status={d.get('status','?')}"
                    for d in devices
                    if d.get("status", "").lower() != "ready"
                ]
                passed = len(not_ready) == 0
                reason = "; ".join(not_ready) if not_ready else "all Ready"

    elapsed = time.monotonic() - t0
    evidence = {
        "mode": "qaic_util",
        "rc": rc,
        "raw_output": out[:2000],
        "duration_s": round(elapsed, 2),
        "reason": reason if not passed else "all devices Ready",
    }
    logger.info("%s qaic-util health %s (%s, %.1fs)",
                pfx, "PASSED" if passed else "FAILED",
                evidence["reason"], elapsed)

    return passed, evidence


# ---------------------------------------------------------------------------
# dmesg helpers
# ---------------------------------------------------------------------------

def dmesg_marker(ssh) -> str:
    """Return the last kernel timestamp from dmesg as a float-string marker."""
    rc, out, _ = ssh.run_command(
        "dmesg 2>/dev/null | tail -1 | awk '{print $1}' | tr -d '[]'"
    )
    marker = out.strip() if rc == 0 and out.strip() else "0"
    return marker


def dmesg_since(ssh, marker: str, lines: int = 200) -> Tuple[str, List[str]]:
    """Return dmesg lines newer than *marker* and a list of classified signatures.

    Args:
        ssh:    SSH fixture.
        marker: Float-string kernel timestamp from ``dmesg_marker()``.
        lines:  Max tail lines to examine.

    Returns:
        (raw_excerpt: str, signatures: List[str])
        Each signature is a human-readable tag like 'CRASH:Call Trace' or
        'PCIE_ERROR:PCIe Bus Error'.
    """
    # Grab recent dmesg and filter by timestamp > marker
    rc, out, _ = ssh.run_command(
        f"dmesg 2>/dev/null | tail -{lines}"
    )
    if rc != 0 or not out.strip():
        return "", []

    try:
        marker_f = float(marker)
    except ValueError:
        marker_f = 0.0

    relevant_lines = []
    for line in out.splitlines():
        m = re.match(r"\[\s*([\d.]+)\]", line)
        if m:
            try:
                ts = float(m.group(1))
                if ts > marker_f:
                    relevant_lines.append(line)
            except ValueError:
                pass

    excerpt = "\n".join(relevant_lines[:100])
    signatures: List[str] = []

    for line in relevant_lines:
        if _DMESG_CRASH_PATTERNS.search(line):
            tag = re.sub(r"\s+", " ", line.strip())[:80]
            sig = f"CRASH:{tag}"
            if sig not in signatures:
                signatures.append(sig)
        elif _DMESG_PCIE_PATTERNS.search(line):
            tag = re.sub(r"\s+", " ", line.strip())[:80]
            sig = f"PCIE_ERROR:{tag}"
            if sig not in signatures:
                signatures.append(sig)

    if signatures:
        logger.warning("dmesg signatures since marker %s: %s", marker, signatures)
    return excerpt, signatures


# ---------------------------------------------------------------------------
# Recovery polling after a reset
# ---------------------------------------------------------------------------

def await_recovery(ssh, bdf: str, cfg: dict, label: str = "") -> dict:
    """Poll for PF recovery after a reset.

    Checks in order: PCI presence → driver bound → device query OK.
    Returns a result dict:
    {
      "pci_present": bool,
      "driver_bound": str,   # driver name or ""
      "device_query_ok": bool,
      "elapsed_s": float,
      "failure_classification": str,   # "" if fully recovered
      "timeline": [{"ts": float, "event": str}, ...],
    }
    """
    pfx = f"[{label}] " if label else ""
    timeout = float(cfg.get("recovery_timeout_seconds", _DEFAULT_RECOVERY_TIMEOUT))
    poll = float(cfg.get("recovery_poll_interval_seconds", _DEFAULT_RECOVERY_POLL))

    timeline = []
    t0 = time.monotonic()
    deadline = t0 + timeout

    pci_ok = False
    drv_name = ""
    query_ok = False

    while time.monotonic() < deadline:
        elapsed = time.monotonic() - t0

        if not pci_ok:
            if pf_present(ssh, bdf):
                pci_ok = True
                evt = f"PF appeared in lspci at {elapsed:.1f}s"
                timeline.append({"ts": elapsed, "event": evt})
                logger.info("%s%s", pfx, evt)

        if pci_ok and not drv_name:
            drv_name = driver_bound(ssh, bdf)
            if drv_name:
                evt = f"driver '{drv_name}' bound at {elapsed:.1f}s"
                timeline.append({"ts": elapsed, "event": evt})
                logger.info("%s%s", pfx, evt)

        if pci_ok and drv_name and not query_ok:
            hok, _ = health_check(ssh, cfg, label=f"{label} poll@{elapsed:.0f}s")
            if hok:
                query_ok = True
                evt = f"device query healthy at {elapsed:.1f}s"
                timeline.append({"ts": elapsed, "event": evt})
                logger.info("%sRecovery COMPLETE at %.1fs", pfx, elapsed)
                break

        time.sleep(poll)

    elapsed_total = time.monotonic() - t0

    # Classify failure if not fully recovered
    fc = ""
    if not pci_ok:
        fc = FC_PCI_MISSING
    elif not drv_name:
        fc = FC_DRIVER_REBIND
    elif not query_ok:
        fc = FC_DEVICE_QUERY

    if fc:
        logger.warning(
            "%sRecovery FAILED (%s) after %.1fs — pci_present=%s driver=%r query=%s",
            pfx, fc, elapsed_total, pci_ok, drv_name, query_ok
        )

    return {
        "pci_present": pci_ok,
        "driver_bound": drv_name,
        "device_query_ok": query_ok,
        "elapsed_s": round(elapsed_total, 2),
        "failure_classification": fc,
        "timeline": timeline,
    }


# ---------------------------------------------------------------------------
# MHI SoC reset recovery
# ---------------------------------------------------------------------------

def _find_mhi_id_for_bdf(ssh, bdf: str) -> Optional[str]:
    """Probe sysfs to find the MHI device ID for a given PF BDF.

    Searches /sys/bus/mhi/devices for an entry whose parent PCI device path
    contains the BDF.  Returns the MHI device name (e.g. 'mhi0') or None.
    """
    # The MHI controller for a qaic device typically lives at a path like:
    #   /sys/bus/mhi/devices/mhi0  (or mhi0_QAIC_LOOPBACK etc.)
    # Its uevent or symlink resolves back to the PCI device.
    rc, out, _ = ssh.run_command(
        "ls /sys/bus/mhi/devices/ 2>/dev/null"
    )
    if rc != 0 or not out.strip():
        logger.debug("No /sys/bus/mhi/devices entries found")
        return None

    bdf_short = bdf.lower()  # e.g. "0000:af:00.0"

    for entry in out.split():
        entry = entry.strip()
        # Check whether this MHI device's parent path contains our BDF
        rc2, link, _ = ssh.run_command(
            f"readlink -f /sys/bus/mhi/devices/{entry} 2>/dev/null"
        )
        if rc2 == 0 and bdf_short in link.lower():
            logger.info("MHI ID for BDF %s: %s (resolved via %s)", bdf, entry, link.strip())
            return entry

    # Fallback: check uevent files for PCI_ID / PCI_SLOT_NAME
    for entry in out.split():
        entry = entry.strip()
        rc2, ue, _ = ssh.run_command(
            f"cat /sys/bus/mhi/devices/{entry}/uevent 2>/dev/null"
        )
        if rc2 == 0 and bdf_short.split(":")[1] in ue.lower():
            logger.info("MHI ID for BDF %s (uevent match): %s", bdf, entry)
            return entry

    logger.warning("Could not resolve MHI ID for BDF %s", bdf)
    return None


def _find_soc_reset_node(ssh, mhi_id: str) -> Optional[str]:
    """Return the path of the soc_reset sysfs node for *mhi_id*, or None."""
    candidate = f"/sys/bus/mhi/devices/{mhi_id}/soc_reset"
    rc, _, _ = ssh.run_command(f"test -e {candidate} 2>/dev/null")
    if rc == 0:
        return candidate

    # Broader search under the MHI device tree
    rc2, out, _ = ssh.run_command(
        f"find /sys/bus/mhi/devices/{mhi_id} -name soc_reset 2>/dev/null | head -3"
    )
    if rc2 == 0 and out.strip():
        path = out.splitlines()[0].strip()
        logger.info("soc_reset node found at %s", path)
        return path

    logger.warning("No soc_reset node found for MHI ID %s", mhi_id)
    return None


# ---------------------------------------------------------------------------
# Batched snapshot helpers  (192-QID scale: one SSH round-trip each)
# ---------------------------------------------------------------------------

def snapshot_qaic(ssh, timeout: int = 30) -> dict:
    """Run ``qaic-util -j`` ONCE and index ``device_info`` by normalized BDF.

    Returns a dict::

        {
          "ok":      bool,           # False on any failure
          "by_bdf":  {norm_bdf: {    # keyed by _norm_bdf(pci_address)
                        "qid":    int,
                        "status": str,   # dev_status → "Ready" etc.
                        "mhi_id": int,
                        ...all original keys
                     }},
          "devices": [...]           # raw device_info list
          "raw":     str,            # raw JSON string (for evidence)
        }

    On failure (tool missing, bad JSON, etc.) returns
    ``{"ok": False, "by_bdf": {}, "devices": [], "raw": ""}``.
    Callers should fall back to ``_run_qaic_util`` when ``ok`` is False.

    Uses ``-j`` rather than ``-q`` to avoid the
    ``[error][QDeviceRepository]…`` lines that pollute ``-q`` stdout when the
    driver has minor warnings, and because the JSON already contains ``mhi_id``
    so no extra sysfs walk is needed.
    """
    empty = {"ok": False, "by_bdf": {}, "devices": [], "raw": ""}

    if not _qaic_util_available(ssh):
        logger.debug("snapshot_qaic: qaic-util not available")
        return empty

    tmp = "/tmp/qaic_devices.json"
    rc, _, _ = ssh.run_command(
        f"{_QAIC_UTIL} -j {tmp} 2>/dev/null", sudo=True, timeout=timeout
    )
    if rc != 0:
        logger.debug("snapshot_qaic: qaic-util -j returned rc=%d", rc)
        return empty

    rc2, raw, _ = ssh.run_command(f"cat {tmp} 2>/dev/null", timeout=10)
    if rc2 != 0 or not raw.strip():
        logger.debug("snapshot_qaic: could not read %s", tmp)
        return empty

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        logger.warning("snapshot_qaic: JSON parse error: %s", exc)
        return {**empty, "raw": raw[:500]}

    devices = data.get("device_info", [])
    by_bdf: dict = {}
    for dev in devices:
        pci = (dev.get("pci_address") or "").strip()
        if not pci:
            continue
        bdf = _norm_bdf(pci)
        entry = dict(dev)
        entry["status"] = dev.get("dev_status", "Unknown")  # normalize key
        by_bdf[bdf] = entry

    logger.info(
        "snapshot_qaic: %d devices indexed (OK)", len(by_bdf)
    )
    return {"ok": True, "by_bdf": by_bdf, "devices": devices, "raw": raw}


def snapshot_qaic_filtered(
    ssh,
    qids: Optional[List[int]] = None,
    timeout: int = 30,
) -> dict:
    """Run ``qaic-util -j`` optionally filtered to specific device QIDs.

    When *qids* is provided and non-empty, appends ``-d <qid>`` flags so that
    only those devices are queried — e.g.::

        qaic-util -d 0 -d 11 -d 32 -j /tmp/qaic_devices.json

    This reduces query time and output size when only a small subset of
    devices (e.g. those still in recovery) need to be checked.

    Returns the same dict schema as :func:`snapshot_qaic`.  Falls back to
    querying all devices when *qids* is None or empty.
    """
    empty = {"ok": False, "by_bdf": {}, "devices": [], "raw": ""}

    if not _qaic_util_available(ssh):
        logger.debug("snapshot_qaic_filtered: qaic-util not available")
        return empty

    tmp = "/tmp/qaic_devices.json"
    d_flags = "".join(f" -d {q}" for q in qids) if qids else ""
    cmd = f"{_QAIC_UTIL}{d_flags} -j {tmp} 2>/dev/null"
    if qids:
        logger.debug(
            "snapshot_qaic_filtered: querying %d QID(s): %s", len(qids), qids
        )
    rc, _, _ = ssh.run_command(cmd, sudo=True, timeout=timeout)
    if rc != 0:
        logger.debug("snapshot_qaic_filtered: qaic-util returned rc=%d", rc)
        return empty

    rc2, raw, _ = ssh.run_command(f"cat {tmp} 2>/dev/null", timeout=10)
    if rc2 != 0 or not raw.strip():
        return empty

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        logger.warning("snapshot_qaic_filtered: JSON parse error: %s", exc)
        return {**empty, "raw": raw[:500]}

    devices = data.get("device_info", [])
    by_bdf: dict = {}
    for dev in devices:
        pci = (dev.get("pci_address") or "").strip()
        if not pci:
            continue
        bdf = _norm_bdf(pci)
        entry = dict(dev)
        entry["status"] = dev.get("dev_status", "Unknown")
        by_bdf[bdf] = entry

    logger.debug("snapshot_qaic_filtered: %d devices indexed", len(by_bdf))
    return {"ok": True, "by_bdf": by_bdf, "devices": devices, "raw": raw}


def snapshot_pci(ssh, bdfs: List[str]) -> Dict[str, dict]:
    """Probe sysfs for a list of BDFs in ONE SSH round-trip.

    Issues a single ``bash -c`` loop that, for each BDF, emits a line::

        <bdf>|<present:0|1>|<driver_basename_or_empty>|<reset_exists:0|1>

    Parses the output locally into a dict keyed by normalized BDF::

        {norm_bdf: {"present": bool, "driver": str, "reset": bool}}

    Replaces N × ``pf_present`` + N × ``driver_bound`` + N × ``reset_iface_exists``
    with a single round-trip regardless of fleet size.
    """
    if not bdfs:
        return {}

    # Build a shell one-liner: for each BDF emit presence|driver|reset_iface
    # present: test -e /sys/bus/pci/devices/<bdf>
    # driver:  ${dl##*/} — pure parameter expansion, no basename subprocess fork
    # reset:   test -e /sys/bus/pci/devices/<bdf>/reset
    bdf_list = " ".join(bdfs)
    loop = (
        "for b in {bdfs}; do "
        "p=0; d=''; r=0; "
        "[ -e /sys/bus/pci/devices/$b ] && p=1; "
        "dl=$(readlink /sys/bus/pci/devices/$b/driver 2>/dev/null); "
        "d=${{dl##*/}}; "
        "[ -e /sys/bus/pci/devices/$b/reset ] && r=1; "
        "echo \"$b|$p|$d|$r\"; "
        "done"
    ).format(bdfs=bdf_list)

    rc, out, _ = ssh.run_command(f"bash -c '{loop}'", timeout=30)
    result: Dict[str, dict] = {}
    if rc != 0 or not out.strip():
        logger.warning("snapshot_pci: shell loop failed (rc=%d)", rc)
        # Fall back: every BDF shows as unknown-present/unbound/no-reset
        for bdf in bdfs:
            result[_norm_bdf(bdf)] = {"present": False, "driver": "", "reset": False}
        return result

    for line in out.splitlines():
        parts = line.strip().split("|")
        if len(parts) != 4:
            continue
        bdf_raw, p, d, r = parts
        result[_norm_bdf(bdf_raw.strip())] = {
            "present": p.strip() == "1",
            "driver":  d.strip(),
            "reset":   r.strip() == "1",
        }

    # Fill in any missing (not returned by the loop) as absent
    for bdf in bdfs:
        nb = _norm_bdf(bdf)
        if nb not in result:
            result[nb] = {"present": False, "driver": "", "reset": False}

    logger.debug("snapshot_pci: probed %d BDFs", len(result))
    return result


def build_mhi_map(ssh, qaic_snap: Optional[dict] = None) -> Dict[str, int]:
    """Return ``{norm_bdf: mhi_id_int}`` for every known AI200 MHI controller.

    **Primary path** (zero extra SSH): if *qaic_snap* has ``ok=True``, read
    ``mhi_id`` integers directly from ``by_bdf``.

    **Fallback** (one SSH round-trip): list ``/sys/bus/mhi/devices/`` with
    ``ls -la``, extract symlink targets matching ``mhi(\\d+) -> …/<BDF>/mhi\\1``
    (sub-channels ``mhi\\d+_QAIC_*`` are ignored).

    Returns ``{}`` if neither path yields data.
    """
    mhi_map: Dict[str, int] = {}

    # Primary: prefer mhi_id from the already-fetched JSON snapshot
    if qaic_snap and qaic_snap.get("ok"):
        for bdf, dev in qaic_snap["by_bdf"].items():
            mid = dev.get("mhi_id")
            if mid is not None:
                try:
                    mhi_map[bdf] = int(mid)
                except (TypeError, ValueError):
                    pass
        if mhi_map:
            logger.debug("build_mhi_map: %d entries from qaic snapshot", len(mhi_map))
            return mhi_map

    # Fallback: ls -la /sys/bus/mhi/devices/
    rc, out, _ = ssh.run_command("ls -la /sys/bus/mhi/devices/ 2>/dev/null", timeout=15)
    if rc != 0 or not out.strip():
        logger.warning("build_mhi_map: ls of /sys/bus/mhi/devices/ failed")
        return mhi_map

    # Each relevant line looks like:
    #   lrwxrwxrwx 1 root root 0 … mhi0 -> ../../../0001:08:00.0/mhi0
    # Sub-channels look like:
    #   lrwxrwxrwx 1 root root 0 … mhi0_QAIC_CONTROL -> …
    pat = re.compile(
        r"(mhi\d+)\s+->\s+.*?"             # mhi<N> -> ...
        r"([0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-9a-f])"  # capture BDF
        r"/mhi(\d+)\s*$",                  # /mhi<N> at end
        re.IGNORECASE,
    )
    for line in out.splitlines():
        # Skip sub-channel entries (mhiN_QAIC_*)
        if re.search(r"mhi\d+_", line):
            continue
        m = pat.search(line)
        if m:
            bdf = _norm_bdf(m.group(2))
            mhi_n = int(m.group(3))
            mhi_map[bdf] = mhi_n

    logger.debug("build_mhi_map: %d entries from sysfs ls", len(mhi_map))
    return mhi_map


def batch_soc_reset(ssh, mhi_ids: List[int]) -> dict:
    """Issue MHI SoC reset for ALL ``mhi_ids`` in a SINGLE sudo command.

    Writes ``echo 1`` to every ``/sys/bus/mhi/devices/mhi<N>/soc_reset`` node
    in one ``bash -c`` for-loop, avoiding N separate SSH+sudo invocations.

    Returns::

        {
          "nodes":   [str, ...],   # soc_reset paths targeted
          "rc":      int,
          "issued":  bool,
          "stdout":  str,
          "stderr":  str,
        }
    """
    if not mhi_ids:
        return {"nodes": [], "rc": 0, "issued": False, "stdout": "", "stderr": ""}

    nodes = [
        f"/sys/bus/mhi/devices/mhi{mid}/soc_reset"
        for mid in mhi_ids
    ]
    nodes_str = " ".join(nodes)

    pw = getattr(ssh, "sudo_password", None)
    inner = f"for n in {nodes_str}; do echo 1 > \"$n\"; done"
    if pw:
        cmd = f"echo {pw!r} | sudo -S -p '' bash -c '{inner}'"
    else:
        cmd = f"sudo bash -c '{inner}'"

    logger.info(
        "Issuing batched MHI SoC reset for %d SoC(s): mhi[%s]",
        len(mhi_ids),
        ", ".join(str(m) for m in mhi_ids),
    )
    rc, out, err = ssh.run_command(cmd, sudo=False, timeout=60)
    issued = True

    if rc == 0:
        logger.info("Batched MHI SoC reset issued (rc=0, %d nodes)", len(nodes))
    else:
        logger.warning(
            "Batched MHI SoC reset FAILED rc=%d err=%s", rc, err[:300]
        )

    return {
        "nodes":  nodes,
        "rc":     rc,
        "issued": issued,
        "stdout": out[:500],
        "stderr": err[:500],
    }


def batch_issue_flr(ssh, bdfs: List[str]) -> dict:
    """Issue FLR on ALL *bdfs* in a SINGLE sudo command.

    Writes ``echo 1`` to every ``/sys/bus/pci/devices/<bdf>/reset`` node in
    one ``bash -c`` for-loop, replacing N separate ``_issue_flr`` calls with a
    single SSH round-trip regardless of fleet size.

    Per-device exit codes are captured via a tmpfile so that individual write
    failures (e.g. FLR not supported, permission denied) are distinguished from
    a clean issue.  A plain ``wait`` would swallow per-device rc and mask these
    failures, misclassifying them later as recovery failures rather than FLR
    write failures.

    Returns::

        {
          "nodes":             [str, ...],          # reset paths targeted
          "bdfs":              [str, ...],          # normalized BDFs
          "rc":                int,                 # outer bash rc (0 = script ran)
          "issued":            bool,                # True if at least one write succeeded
          "per_device_rc":     {bdf: int, ...},     # exit code per BDF (0 = success)
          "failed_bdfs":       [str, ...],          # BDFs where write rc != 0
          "stdout":            str,
          "stderr":            str,
          "failure_classification": str,            # FC_FLR_CMD if all writes failed
        }
    """
    if not bdfs:
        return {
            "nodes": [], "bdfs": [], "rc": 0, "issued": False,
            "per_device_rc": {}, "failed_bdfs": [],
            "stdout": "", "stderr": "", "failure_classification": "",
        }

    norm = [_norm_bdf(b) for b in bdfs]
    nodes = [f"/sys/bus/pci/devices/{b}/reset" for b in norm]
    bdfs_str = " ".join(norm)

    # Build an inner bash loop that writes echo 1 to every reset node.
    # Shell redirection (>) cannot be sudo'd directly — wrap in bash -c.
    # sudo reads the password from stdin via -S; no second sudo in the loop.
    #
    # Each sysfs reset write is synchronous — the kernel blocks until the full
    # FLR cycle completes (~2-3 s per device). Without & the loop is serial:
    # 192 × 2.5 s ≈ 8 min.  Backgrounding each write with & and adding a
    # final `wait` issues all 192 FLRs concurrently; total time collapses to
    # the slowest single device (~2-3 s).
    #
    # Per-device exit codes are written to a tmpfile so that individual write
    # failures are detectable even when `wait` returns 0.
    inner = (
        f"tmpf=$(mktemp /tmp/flr_rc.XXXXXX); "
        f"for b in {bdfs_str}; do "
        f"( echo 1 > /sys/bus/pci/devices/$b/reset 2>/dev/null; "
        f"echo \"$b $?\" >> \"$tmpf\" ) & "
        f"done; "
        f"wait; "
        f"cat \"$tmpf\"; "
        f"rm -f \"$tmpf\""
    )
    pw = getattr(ssh, "sudo_password", None)
    if pw:
        cmd = f"echo {pw!r} | sudo -S -p '' bash -c '{inner}'"
    else:
        cmd = f"sudo bash -c '{inner}'"

    logger.info(
        "Issuing batched FLR for %d PF(s): %s … %s",
        len(norm), norm[0], norm[-1] if len(norm) > 1 else "",
    )
    rc, out, err = ssh.run_command(cmd, sudo=False, timeout=60)

    # Parse per-device exit codes from stdout — each line is "<bdf> <rc>"
    per_device_rc: Dict[str, int] = {}
    for line in out.splitlines():
        parts = line.strip().split()
        if len(parts) == 2:
            bdf_raw, rc_str = parts
            try:
                per_device_rc[_norm_bdf(bdf_raw)] = int(rc_str)
            except ValueError:
                pass

    failed_bdfs = [bdf for bdf, dev_rc in per_device_rc.items() if dev_rc != 0]
    succeeded_bdfs = [bdf for bdf, dev_rc in per_device_rc.items() if dev_rc == 0]

    if failed_bdfs:
        logger.warning(
            "FLR write FAILED for %d/%d PF(s): %s",
            len(failed_bdfs), len(norm), failed_bdfs[:8],
        )

    # issued = True only if at least one write succeeded (rc == 0)
    issued = bool(succeeded_bdfs)

    fc = ""
    if rc != 0:
        if "Inappropriate ioctl for device" in err or "Inappropriate ioctl for device" in out:
            fc = FC_FLR_IOCTL
        else:
            fc = FC_FLR_CMD
        logger.warning(
            "Batched FLR outer command FAILED (%s) rc=%d err=%s", fc, rc, err[:300]
        )
    elif not issued:
        # Outer bash succeeded but every per-device write failed
        fc = FC_FLR_CMD
        logger.warning(
            "Batched FLR FAILED (%s) — all %d per-device writes returned non-zero",
            fc, len(norm),
        )
    else:
        logger.info(
            "Batched FLR issued (rc=0, %d/%d PF(s) succeeded)",
            len(succeeded_bdfs), len(norm),
        )

    return {
        "nodes":                  nodes,
        "bdfs":                   norm,
        "rc":                     rc,
        "issued":                 issued,
        "per_device_rc":          per_device_rc,
        "failed_bdfs":            failed_bdfs,
        "stdout":                 out[:500],
        "stderr":                 err[:500],
        "failure_classification": fc,
    }


def await_recovery_many(
    ssh,
    bdfs: List[str],
    cfg: dict,
    label: str = "",
    pending_qids: Optional[List[int]] = None,
) -> Tuple[Dict[str, dict], Optional[dict]]:
    """Poll ALL *bdfs* for recovery together in shared poll cycles.

    Each poll cycle issues ONE ``snapshot_pci(pending)`` + ONE
    ``snapshot_qaic_filtered(pending_qids)`` rather than N per-BDF SSH calls.
    When *pending_qids* is provided, each poll queries only those QIDs (reducing
    the qaic-util response to the subset still being monitored).  A BDF is
    considered recovered when its PCI entry is present, its driver is bound, and
    its qaic-util status is ``Ready``.  Recovered BDFs are dropped from the
    pending set; polling ends when the set is empty or the deadline passes.

    Returns ``({norm_bdf: result_dict}, last_q_snap)`` where:
    - *result_dict* has the same shape as ``await_recovery``'s return value.
    - *last_q_snap* is the ``snapshot_qaic_filtered`` result from the final
      poll cycle (or ``None`` if the loop never ran), allowing callers to reuse
      it for evidence writing without an extra ``qaic-util -j`` call.
    """
    pfx = f"[{label}] " if label else ""
    timeout = float(cfg.get("recovery_timeout_seconds", _DEFAULT_RECOVERY_TIMEOUT))
    poll   = float(cfg.get("recovery_poll_interval_seconds", _DEFAULT_RECOVERY_POLL))

    norm_bdfs = [_norm_bdf(b) for b in bdfs]
    pending = set(norm_bdfs)

    # BDF → QID mapping for filtered queries (None = not available)
    # Build from the caller-supplied qids list aligned to bdfs order.
    bdf_to_qid: Dict[str, Optional[int]] = {}
    if pending_qids:
        for i, bdf in enumerate(norm_bdfs):
            bdf_to_qid[bdf] = pending_qids[i] if i < len(pending_qids) else None
    # QIDs that are still in the pending set (updated as devices recover)
    still_qids: List[int] = [
        q for b, q in bdf_to_qid.items() if q is not None and b in pending
    ]

    # Per-BDF tracking state
    state: Dict[str, dict] = {
        bdf: {
            "pci_ok": False,
            "drv": "",
            "query_ok": False,
            "timeline": [],
            "t0": None,          # set on first poll
        }
        for bdf in norm_bdfs
    }

    t0 = time.monotonic()
    deadline = t0 + timeout
    last_q_snap: Optional[dict] = None

    while pending and time.monotonic() < deadline:
        elapsed = time.monotonic() - t0

        # One snapshot for PCI state of all pending BDFs
        pci_snap = snapshot_pci(ssh, list(pending))
        # Filtered qaic-util query — only still-pending QIDs when available
        q_snap = snapshot_qaic_filtered(ssh, qids=still_qids or None, timeout=20)
        last_q_snap = q_snap

        newly_recovered = []
        for bdf in list(pending):
            s = state[bdf]
            if s["t0"] is None:
                s["t0"] = t0
            tl = s["timeline"]

            pci_info = pci_snap.get(bdf, {})
            q_info   = q_snap["by_bdf"].get(bdf, {}) if q_snap["ok"] else {}

            # PCI presence
            if not s["pci_ok"] and pci_info.get("present"):
                s["pci_ok"] = True
                evt = f"PF appeared in lspci at {elapsed:.1f}s"
                tl.append({"ts": elapsed, "event": evt})
                logger.info("%s%s  %s", pfx, bdf, evt)

            # Driver bind
            if s["pci_ok"] and not s["drv"]:
                drv = pci_info.get("driver", "")
                if drv:
                    s["drv"] = drv
                    evt = f"driver '{drv}' bound at {elapsed:.1f}s"
                    tl.append({"ts": elapsed, "event": evt})
                    logger.info("%s%s  %s", pfx, bdf, evt)

            # Device status from qaic snapshot
            if s["pci_ok"] and s["drv"] and not s["query_ok"]:
                status = (q_info.get("status") or "").lower()
                if status == "ready":
                    s["query_ok"] = True
                    evt = f"device query healthy at {elapsed:.1f}s"
                    tl.append({"ts": elapsed, "event": evt})
                    logger.info(
                        "%s%s  Recovery COMPLETE at %.1fs", pfx, bdf, elapsed
                    )
                    newly_recovered.append(bdf)

        for bdf in newly_recovered:
            pending.discard(bdf)
            # Remove recovered QID from filtered set
            q = bdf_to_qid.get(bdf)
            if q is not None and q in still_qids:
                still_qids.remove(q)

        if pending:
            time.sleep(poll)

    elapsed_total = time.monotonic() - t0

    # Build result dicts (same shape as await_recovery)
    results: Dict[str, dict] = {}
    for bdf in norm_bdfs:
        s = state[bdf]
        fc = ""
        if not s["pci_ok"]:
            fc = FC_PCI_MISSING
        elif not s["drv"]:
            fc = FC_DRIVER_REBIND
        elif not s["query_ok"]:
            fc = FC_DEVICE_QUERY

        if fc:
            logger.warning(
                "%s%s  Recovery FAILED (%s) after %.1fs",
                pfx, bdf, fc, elapsed_total,
            )

        results[bdf] = {
            "pci_present":            s["pci_ok"],
            "driver_bound":           s["drv"],
            "device_query_ok":        s["query_ok"],
            "elapsed_s":              round(elapsed_total, 2),
            "failure_classification": fc,
            "timeline":               s["timeline"],
        }

    return results, last_q_snap


def collect_bad_socs(
    ssh,
    expected_bdfs: List[str],
    qaic_snap: Optional[dict] = None,
    pci_snap: Optional[Dict[str, dict]] = None,
) -> List[Tuple[str, Optional[int]]]:
    """Determine which SoCs are unhealthy and resolve each to its MHI ID.

    A SoC is 'bad' if its PF is absent from lspci, its driver is unbound,
    or it is absent / not Ready in qaic-util.

    Accepts optional pre-fetched snapshots to avoid redundant SSH round-trips
    when called from ``recover_bad_socs`` (which already holds them).  When
    absent, fetches each ONCE internally.

    Args:
        ssh:           SSH fixture.
        expected_bdfs: List of BDFs that should be present and healthy.
        qaic_snap:     Optional result of ``snapshot_qaic()``; fetched if None.
        pci_snap:      Optional result of ``snapshot_pci()``; fetched if None.

    Returns:
        List of ``(bdf, mhi_id)`` for bad SoCs; ``mhi_id`` is ``None`` if it
        could not be resolved.  (``mhi_id`` is now an ``int`` from the JSON
        snapshot when available, falling back to ``None``.)
    """
    norm_bdfs = [_norm_bdf(b) for b in expected_bdfs]

    # Fetch snapshots if not supplied
    if pci_snap is None:
        pci_snap = snapshot_pci(ssh, norm_bdfs)

    if qaic_snap is None:
        qaic_snap = snapshot_qaic(ssh, timeout=20)
        if not qaic_snap["ok"] and _qaic_util_available(ssh):
            # Degrade: fall back to -q parser for status map
            _, _, devices = _run_qaic_util(ssh, timeout=20)
            by_bdf_fallback: Dict[str, str] = {}
            for d in devices:
                pci = (d.get("pci_address") or "").strip()
                if pci:
                    by_bdf_fallback[_norm_bdf(pci)] = d.get("status", "Unknown")
            qaic_snap = {
                "ok": True,
                "by_bdf": {
                    bdf: {"status": st, "mhi_id": None}
                    for bdf, st in by_bdf_fallback.items()
                },
                "devices": [],
                "raw": "",
            }

    # Build MHI map from snapshot (zero extra SSH if snapshot has mhi_id)
    mhi_map = build_mhi_map(ssh, qaic_snap=qaic_snap)

    bad: List[Tuple[str, Optional[int]]] = []
    for bdf in norm_bdfs:
        reasons = []
        pci_info = pci_snap.get(bdf, {})

        if not pci_info.get("present"):
            reasons.append("absent from lspci")
        elif not pci_info.get("driver"):
            reasons.append("driver unbound")

        q_info  = qaic_snap["by_bdf"].get(bdf, {}) if qaic_snap.get("ok") else {}
        qstatus = (q_info.get("status") or "MISSING").strip()
        if qstatus.lower() != "ready":
            reasons.append(f"qaic-util status={qstatus}")

        if reasons:
            mhi_id = mhi_map.get(bdf)   # int or None
            logger.warning("Bad SoC: BDF=%s MHI=%s reasons=%s", bdf, mhi_id, reasons)
            bad.append((bdf, mhi_id))

    if not bad:
        logger.info("All SoCs healthy — no MHI reset needed")
    return bad


def mhi_soc_reset(ssh, mhi_id: str) -> dict:
    """Issue an MHI SoC reset for one SoC.

    Probes the soc_reset sysfs node at runtime.  Logs the exact command used
    and captures rc/stdout/stderr.

    Returns:
        {"mhi_id": str, "reset_node": str or None, "rc": int, "stdout": str,
         "stderr": str, "issued": bool}
    """
    result = {
        "mhi_id": mhi_id,
        "reset_node": None,
        "rc": -1,
        "stdout": "",
        "stderr": "",
        "issued": False,
    }

    node = _find_soc_reset_node(ssh, mhi_id)
    if node is None:
        logger.warning("MHI SoC reset SKIPPED for %s — no soc_reset node found", mhi_id)
        return result

    result["reset_node"] = node
    pw = getattr(ssh, "sudo_password", None)
    if pw:
        cmd = f"echo {pw!r} | sudo -S -p '' bash -c 'echo 1 > {node}'"
    else:
        cmd = f"sudo bash -c 'echo 1 > {node}'"
    logger.info("Issuing MHI SoC reset: echo 1 > %s", node)
    rc, out, err = ssh.run_command(cmd, sudo=False, timeout=30)
    result.update({"rc": rc, "stdout": out[:500], "stderr": err[:500], "issued": True})

    if rc == 0:
        logger.info("MHI SoC reset issued for %s (rc=0)", mhi_id)
    else:
        logger.warning("MHI SoC reset FAILED for %s rc=%d err=%s", mhi_id, rc, err[:200])

    return result


def recover_bad_socs(ssh, expected_bdfs: List[str], cfg: dict,
                     log_dir: Optional[str] = None) -> List[dict]:
    """Orchestrate MHI SoC reset recovery for all bad SoCs.

    Batched flow (single SSH per stage regardless of fleet size):

    1. ``snapshot_qaic`` + ``snapshot_pci`` → ONE round-trip each.
    2. ``collect_bad_socs`` (no extra SSH — uses the snapshots).
    3. ``batch_soc_reset`` → ONE sudo command for all bad nodes.
    4. ``await_recovery_many`` → polls ALL bad BDFs together each cycle.

    Args:
        ssh:           SSH fixture.
        expected_bdfs: Full set of BDFs that should be healthy.
        cfg:           Resolved FLR config dict.
        log_dir:       If provided, writes recovery.json here.

    Returns:
        List of recovery dicts, one per bad SoC (same shape as before).
    """
    mhi_timeout = float(cfg.get("mhi_recovery_timeout_seconds", _DEFAULT_MHI_TIMEOUT))

    # Take one snapshot of each data source upfront
    q_snap  = snapshot_qaic(ssh, timeout=20)
    norm_bdfs = [_norm_bdf(b) for b in expected_bdfs]
    p_snap  = snapshot_pci(ssh, norm_bdfs)

    bad_socs = collect_bad_socs(ssh, expected_bdfs, qaic_snap=q_snap, pci_snap=p_snap)
    if not bad_socs:
        return []

    recovery_results: List[dict] = []

    # Separate resolvable vs. unresolvable (no mhi_id)
    resettable:   List[Tuple[str, int]]       = []
    unresolvable: List[Tuple[str, None]]      = []
    for bdf, mhi_id in bad_socs:
        if mhi_id is None:
            unresolvable.append((bdf, None))
        else:
            resettable.append((bdf, mhi_id))

    for bdf, _ in unresolvable:
        logger.warning(
            "Cannot recover BDF %s — MHI ID unknown. "
            "Manual or APC power cycle may be required.", bdf
        )
        recovery_results.append({
            "bdf": bdf,
            "mhi_id": None,
            "reset_issued": False,
            "recovered": False,
            "reset_detail": {},
            "recovery_check": {},
        })

    if not resettable:
        if log_dir and recovery_results:
            write_evidence(log_dir, "recovery.json",
                           json.dumps(recovery_results, indent=2, default=str))
        return recovery_results

    # Retry loop — attempt MHI SoC reset up to MAX_RECOVERY_ATTEMPTS times.
    # After each attempt only still-unhealthy SoCs are retried; recovered SoCs
    # are not reset again.  Each attempt: reset → 30s wait → poll.
    recovery_cfg = dict(cfg)
    recovery_cfg["recovery_timeout_seconds"] = mhi_timeout

    # Track which SoCs are still unhealthy (starts as the full resettable set)
    still_bad: List[Tuple[str, int]] = list(resettable)
    # Map bdf → final recovery result dict (updated on each attempt)
    final_result: dict = {}

    for attempt in range(1, MAX_RECOVERY_ATTEMPTS + 1):
        if not still_bad:
            break

        mhi_ids_attempt = [mid for _, mid in still_bad]
        bdfs_attempt    = [bdf for bdf, _ in still_bad]

        logger.info(
            "MHI SoC recovery attempt %d/%d: issuing reset on %d SoC(s): %s",
            attempt, MAX_RECOVERY_ATTEMPTS,
            len(still_bad),
            [bdf for bdf, _ in still_bad],
        )

        # Issue batched SoC reset for all still-bad SoCs
        reset_det = batch_soc_reset(ssh, mhi_ids_attempt)

        # Wait 30s for each SoC to complete its internal reset sequence
        logger.info(
            "Attempt %d/%d: waiting 30s for SoC(s) to reset …",
            attempt, MAX_RECOVERY_ATTEMPTS,
        )
        time.sleep(30)

        # Poll still-bad BDFs using filtered QID query (only the bad QIDs)
        bad_qids = [
            q_snap["by_bdf"].get(_norm_bdf(bdf), {}).get("qid")
            for bdf, _ in still_bad
            if q_snap.get("ok") and _norm_bdf(bdf) in q_snap["by_bdf"]
        ]
        bad_qids_clean = [q for q in bad_qids if q is not None]

        logger.info(
            "Attempt %d/%d: polling %d BDF(s) for recovery (timeout %ss, QIDs=%s) …",
            attempt, MAX_RECOVERY_ATTEMPTS, len(bdfs_attempt), mhi_timeout,
            bad_qids_clean or "all",
        )
        recovery_map, _ = await_recovery_many(
            ssh, bdfs_attempt, recovery_cfg,
            label=f"mhi-recovery-attempt{attempt}",
            pending_qids=bad_qids_clean or None,
        )

        # Assess which SoCs recovered on this attempt
        still_bad_next: List[Tuple[str, int]] = []
        for bdf, mhi_id in still_bad:
            nb = _norm_bdf(bdf)
            rec_check = recovery_map.get(nb, {})
            recovered = not bool(rec_check.get("failure_classification"))

            final_result[bdf] = {
                "bdf":            bdf,
                "mhi_id":         mhi_id,
                "attempt":        attempt,
                "reset_issued":   reset_det["issued"],
                "recovered":      recovered,
                "reset_detail":   reset_det,
                "recovery_check": rec_check,
            }

            if recovered:
                logger.info(
                    "BDF %s recovered on attempt %d/%d",
                    bdf, attempt, MAX_RECOVERY_ATTEMPTS,
                )
            else:
                logger.warning(
                    "BDF %s still not recovered after attempt %d/%d (%s)",
                    bdf, attempt, MAX_RECOVERY_ATTEMPTS,
                    rec_check.get("failure_classification"),
                )
                still_bad_next.append((bdf, mhi_id))

        still_bad = still_bad_next

    # Warn about any SoCs that did not recover after all attempts
    if still_bad:
        logger.warning(
            "%d SoC(s) did NOT recover after %d MHI SoC reset attempt(s): %s. "
            "A manual APC power cycle may be required.",
            len(still_bad), MAX_RECOVERY_ATTEMPTS,
            [bdf for bdf, _ in still_bad],
        )
        for bdf, mhi_id in still_bad:
            if bdf not in final_result:
                final_result[bdf] = {
                    "bdf":            bdf,
                    "mhi_id":         mhi_id,
                    "attempt":        MAX_RECOVERY_ATTEMPTS,
                    "reset_issued":   False,
                    "recovered":      False,
                    "reset_detail":   {},
                    "recovery_check": {},
                }

    # Assemble ordered results and add unresolvable SoCs
    recovery_results.extend(final_result.get(bdf, {}) for bdf, _ in resettable)

    # Persist evidence
    if log_dir and recovery_results:
        write_evidence(log_dir, "recovery.json",
                       json.dumps(recovery_results, indent=2, default=str))

    return recovery_results


# ---------------------------------------------------------------------------
# Reboot + readiness helpers (system reboot / BMC power cycle)
# ---------------------------------------------------------------------------

def resolve_reboot_config(config: dict, key: str) -> dict:
    """Read ``tests.<key>`` from config, apply defaults, return resolved dict.

    Args:
        config: Full server config dict (the ``config`` fixture value).
        key:    Sub-key under ``tests:`` — either ``system_reboot`` or ``bmc_reboot``.

    Returns:
        Resolved config dict with all keys guaranteed present.
    """
    raw = config.get("tests", {}).get(key, {})
    return {
        "enabled":             bool(raw.get("enabled", True)),
        "pre_wait_seconds":    float(raw.get("pre_wait_seconds", 180)),
        "poll_timeout_seconds": float(raw.get("poll_timeout_seconds", 900)),
        "poll_interval_seconds": float(raw.get("poll_interval_seconds", 15)),
        "settle_seconds":      float(raw.get("settle_seconds", 15)),
    }


def reboot_and_verify_ready(
    ssh,
    config: dict,
    reboot_cmd: str,
    cfg: dict,
    log_dir: Optional[str],
    label: str,
) -> dict:
    """Issue a reboot command, wait for the server to come back, verify all QIDs Ready.

    This helper handles the full reboot cycle for both ``sudo reboot`` and
    ``sudo ipmitool chassis power cycle`` (in-band on the DUT):

    1. Snapshot pre-reboot QID count (so missing devices can be detected post-reboot).
    2. Issue *reboot_cmd* non-blocking via SSH (SSH drop is expected and caught).
    3. Sleep ``pre_wait_seconds`` (default 180 s) for the server to go down.
    4. Poll for SSH access by retrying ``ssh.connect()`` (routes through the jump host
       — raw TCP to the private DUT IP won't work from the controller).
    5. After reconnect, sleep ``settle_seconds`` for the qaic driver stack to load.
    6. Run ``snapshot_qaic`` then ``health_check`` to verify all QIDs are Ready.
    7. Write post-reboot evidence JSON to *log_dir*.

    Args:
        ssh:         The shared SSH fixture (reconnected in-place).
        config:      Full server config dict.
        reboot_cmd:  The command to run — e.g. ``"reboot"`` or
                     ``"ipmitool chassis power cycle"``.  Do NOT include ``sudo``
                     — the helper prepends it via the existing sudo idiom.
        cfg:         Resolved reboot config dict (from ``resolve_reboot_config``).
        log_dir:     Per-test log directory; evidence JSON written here.
        label:       Short label used in log messages and evidence filenames
                     (e.g. ``"system_reboot"`` or ``"bmc_reboot"``).

    Returns:
        dict with keys:
          ``rebooted``       bool  – reboot command was sent successfully.
          ``reconnected``    bool  – SSH came back within the poll window.
          ``expected_count`` int   – QID count before reboot (0 if snapshot failed).
          ``actual_count``   int   – QID count after reboot.
          ``all_ready``      bool  – all QIDs Ready and count matches expected.
          ``not_ready``      list  – list of "BDF:… status=…" strings for not-Ready.
          ``elapsed_to_ssh_s`` float – wall-clock seconds from reboot issue to reconnect.
          ``evidence``       dict  – health_check evidence dict.
    """
    pre_wait   = float(cfg.get("pre_wait_seconds", 180))
    poll_to    = float(cfg.get("poll_timeout_seconds", 900))
    poll_int   = float(cfg.get("poll_interval_seconds", 15))
    settle_s   = float(cfg.get("settle_seconds", 15))

    result: dict = {
        "rebooted":         False,
        "reconnected":      False,
        "reboot_verified":  None,   # True/False/None(unknown) — set after reconnect
        "pre_boot_id":      "",
        "post_boot_id":     "",
        "expected_count":   0,
        "actual_count":     0,
        "all_ready":        False,
        "not_ready":        [],
        "elapsed_to_ssh_s": 0.0,
        "evidence":         {},
        "mhi_recovery":     [],     # populated if any QIDs are not Ready after reboot
        "new_crashdumps":   [],     # new crash dump files detected after reboot
    }

    # ── Step 1: Pre-reboot snapshot (count only — no assertion) ──────────────
    logger.info("[%s] Taking pre-reboot qaic-util snapshot …", label)
    pre_snap = snapshot_qaic(ssh, timeout=30)
    if pre_snap["ok"]:
        result["expected_count"] = len(pre_snap["by_bdf"])
        logger.info("[%s] Pre-reboot: %d QID(s) visible", label, result["expected_count"])
    else:
        logger.warning("[%s] Pre-reboot snapshot failed — expected_count = 0", label)

    # ── Step 1b: Capture pre-reboot boot_id ──────────────────────────────────
    rc_bid, pre_boot_id, _ = ssh.run_command(
        "cat /proc/sys/kernel/random/boot_id", timeout=10
    )
    pre_boot_id = pre_boot_id.strip() if rc_bid == 0 else ""
    result["pre_boot_id"] = pre_boot_id
    if pre_boot_id:
        logger.info("[%s] Pre-reboot boot_id: %s", label, pre_boot_id)
    else:
        logger.warning("[%s] Could not read pre-reboot boot_id", label)

    # ── Step 1c: Pre-reboot crashdump baseline ────────────────────────────────
    pre_crashdumps = list_crashdump_files(ssh)
    logger.info("[%s] Pre-reboot crashdump count: %d", label, len(pre_crashdumps))

    # ── Step 2: Issue reboot command (non-blocking — SSH drop expected) ───────
    pw = getattr(ssh, "sudo_password", None)
    if pw:
        full_cmd = (
            f"echo {pw!r} | sudo -S -p '' "
            f"bash -c '{reboot_cmd} >/dev/null 2>&1 &'"
        )
    else:
        full_cmd = f"sudo bash -c '{reboot_cmd} >/dev/null 2>&1 &'"

    logger.info("[%s] Issuing: %s", label, reboot_cmd)
    try:
        ssh.run_command(full_cmd, sudo=False, timeout=10)
        result["rebooted"] = True
    except Exception as exc:
        # SSH dropping immediately is normal — treat as success
        logger.info("[%s] SSH dropped during reboot command (expected): %s", label, exc)
        result["rebooted"] = True

    # ── Step 3: Wait for server to go down ────────────────────────────────────
    logger.info(
        "[%s] Waiting %.0f s for server to go down before polling SSH …",
        label, pre_wait,
    )
    time.sleep(pre_wait)

    # ── Step 4: Poll for SSH through the jump host ────────────────────────────
    # Cannot use raw TCP socket to the private DUT IP from the controller — must
    # rebuild the jump-host tunnel via ssh.connect().
    wall_start = time.monotonic()
    deadline   = wall_start + poll_to
    attempt    = 0

    logger.info(
        "[%s] Polling for SSH reconnect (timeout=%.0fs, interval=%.0fs) …",
        label, poll_to, poll_int,
    )
    while time.monotonic() < deadline:
        attempt += 1
        try:
            ssh.connect()
            result["elapsed_to_ssh_s"] = round(time.monotonic() - wall_start, 1)
            result["reconnected"] = True
            logger.info(
                "[%s] SSH reconnected on attempt %d (%.1fs after poll start)",
                label, attempt, result["elapsed_to_ssh_s"],
            )
            break
        except Exception as exc:
            remaining = deadline - time.monotonic()
            logger.info(
                "[%s] SSH not yet up (attempt %d, %.0fs remaining): %s",
                label, attempt, max(0, remaining), str(exc)[:120],
            )
            time.sleep(poll_int)

    if not result["reconnected"]:
        logger.error("[%s] SSH never came back within %.0fs — test will fail.", label, poll_to)
        return result

    # ── Step 5: Settle — let the qaic driver finish loading ───────────────────
    logger.info("[%s] Waiting %.0fs for qaic driver stack to stabilise …", label, settle_s)
    time.sleep(settle_s)

    # ── Step 5b: Post-reboot boot_id verification ─────────────────────────────
    rc_bid2, post_boot_id, _ = ssh.run_command(
        "cat /proc/sys/kernel/random/boot_id", timeout=10
    )
    post_boot_id = post_boot_id.strip() if rc_bid2 == 0 else ""
    result["post_boot_id"] = post_boot_id

    if pre_boot_id and post_boot_id:
        if pre_boot_id == post_boot_id:
            logger.error(
                "[%s] Boot ID unchanged (%s) — reboot did not complete. "
                "Server answered SSH without rebooting.",
                label, pre_boot_id,
            )
            result["reboot_verified"] = False
            result["all_ready"] = False
            return result
        else:
            logger.info(
                "[%s] Boot ID changed: %s → %s — reboot confirmed.",
                label, pre_boot_id, post_boot_id,
            )
            result["reboot_verified"] = True
    elif not pre_boot_id:
        logger.warning(
            "[%s] Could not read pre-reboot boot_id — skipping boot_id verification.",
            label,
        )
        result["reboot_verified"] = None  # unknown

    # ── Step 6: Post-reboot readiness check ───────────────────────────────────
    logger.info("[%s] Running post-reboot qaic-util snapshot …", label)
    post_snap = snapshot_qaic(ssh, timeout=60)

    passed, evidence = health_check(ssh, {}, label=label, qaic_snap=post_snap)
    result["evidence"] = evidence

    if post_snap["ok"]:
        result["actual_count"] = len(post_snap["by_bdf"])
        not_ready_list = [
            f"BDF:{bdf} status={info.get('status','?')}"
            for bdf, info in post_snap["by_bdf"].items()
            if info.get("status", "").lower() != "ready"
        ]
        result["not_ready"] = not_ready_list
    else:
        result["actual_count"] = 0
        result["not_ready"] = ["(qaic-util snapshot failed after reboot)"]

    count_ok = result["actual_count"] >= result["expected_count"] if result["expected_count"] > 0 else result["actual_count"] > 0
    result["all_ready"] = passed and count_ok

    logger.info(
        "[%s] Post-reboot: expected=%d  actual=%d  all_ready=%s  not_ready=%d",
        label,
        result["expected_count"],
        result["actual_count"],
        result["all_ready"],
        len(result["not_ready"]),
    )
    if result["not_ready"]:
        for nr in result["not_ready"][:10]:
            logger.warning("[%s]   NOT READY: %s", label, nr)

    # ── Step 6b: MHI SoC reset recovery for any error-state QIDs ─────────────
    # Best-effort: attempt recovery (up to MAX_RECOVERY_ATTEMPTS times) on any
    # QIDs that are not Ready after the reboot.  The test verdict is already
    # determined by result["all_ready"]; this step only restores the setup for
    # subsequent tests.  MHI recovery timeout is hardcoded to 60 s (no config key).
    if result["reconnected"] and result["not_ready"]:
        logger.info(
            "[%s] %d QID(s) not Ready — attempting MHI SoC reset recovery …",
            label, len(result["not_ready"]),
        )
        all_bdfs = list(post_snap["by_bdf"].keys()) if post_snap.get("ok") else []
        if all_bdfs:
            _reboot_recovery_cfg = {
                "mhi_recovery_timeout_seconds": 60.0,
                "recovery_poll_interval_seconds": _FLR_RECOVERY_POLL_SECONDS,
            }
            recovery_recs = recover_bad_socs(
                ssh, all_bdfs, _reboot_recovery_cfg, log_dir=log_dir
            )
            result["mhi_recovery"] = recovery_recs
            recovered = sum(1 for r in recovery_recs if r.get("recovered"))
            logger.info(
                "[%s] MHI SoC recovery: %d/%d SoC(s) restored",
                label, recovered, len(recovery_recs),
            )
        else:
            logger.warning("[%s] No BDFs available for MHI SoC recovery", label)

    # ── Step 6c: Post-reset evidence (dmesg, lspci, crashdumps) ──────────────
    if result["reconnected"] and log_dir:
        evidence = collect_post_reset_evidence(
            ssh, log_dir, label, pre_crashdump_files=pre_crashdumps
        )
        if evidence["new_crashdumps"]:
            result["new_crashdumps"] = evidence["new_crashdumps"]
            result["all_ready"] = False   # new crash dump = FAIL
            logger.error(
                "[%s] FAIL: %d new crash dump(s) detected — setting all_ready=False",
                label, len(evidence["new_crashdumps"]),
            )

    # ── Step 7: Write evidence ────────────────────────────────────────────────
    if log_dir:
        if post_snap.get("raw"):
            write_evidence(
                log_dir, f"{label}_post_reboot_qaic.json", post_snap["raw"]
            )
        summary = {
            "label":            label,
            "reboot_cmd":       reboot_cmd,
            "rebooted":         result["rebooted"],
            "reconnected":      result["reconnected"],
            "reboot_verified":  result["reboot_verified"],
            "pre_boot_id":      result["pre_boot_id"],
            "post_boot_id":     result["post_boot_id"],
            "elapsed_to_ssh_s": result["elapsed_to_ssh_s"],
            "expected_count":   result["expected_count"],
            "actual_count":     result["actual_count"],
            "all_ready":        result["all_ready"],
            "not_ready":        result["not_ready"],
            "new_crashdumps":   result["new_crashdumps"],
        }
        write_evidence(
            log_dir, f"{label}_summary.json",
            json.dumps(summary, indent=2, default=str),
        )

    return result


# ---------------------------------------------------------------------------
# SBR — topology discovery, config, and reset command
# ---------------------------------------------------------------------------

def resolve_sbr_config(config: dict) -> dict:
    """Read tests.ai200_pf_sbr from config, apply defaults.

    Returns a dict with all keys guaranteed present.
    """
    raw = config.get("tests", {}).get("ai200_pf_sbr", {})
    return {
        "enabled":                    bool(raw.get("enabled", True)),
        "recovery_timeout_seconds":   float(raw.get("recovery_timeout_seconds", 60)),
        # poll interval hardcoded to _FLR_RECOVERY_POLL_SECONDS (10 s)
        "recovery_poll_interval_seconds": _FLR_RECOVERY_POLL_SECONDS,
        "sbr_settle_seconds":         float(raw.get("sbr_settle_seconds", 5)),
        "stop_on_first_failure":      bool(raw.get("stop_on_first_failure", False)),
        "mhi_recovery_timeout_seconds": float(
            raw.get("mhi_recovery_timeout_seconds", _DEFAULT_MHI_TIMEOUT)
        ),
    }


def discover_ai200_topology(ssh) -> dict:
    """Discover the full 8-level PCIe topology for all Qualcomm AI200 devices.

    Uses ``lspci -D | grep -i qualcomm`` to find all Qualcomm BDFs, then issues
    ``lspci -D -PPP -s <bdf>`` for each to obtain the full hierarchy path in a
    single batched SSH round-trip.  Parses the 8-component path into labelled
    levels: RC / L3_USP / L3_DSP / L2_USP / L2_DSP / L1_USP / L1_DSP / QID.

    Returns a dict with:
      ``topology``      — nested hierarchy dict keyed by RC BDF
      ``qid_to_l1_dsp`` — {qid_bdf: l1_dsp_bdf}  (for TC1: single-QID SBR)
      ``l1_usp_to_qids``— {l1_usp_bdf: [qid_bdf]} (for TC2: L1-cluster SBR)
      ``l2_usp_to_qids``— {l2_usp_bdf: [qid_bdf]} (for TC3: L2-domain SBR)
      ``all_qid_bdfs``  — [qid_bdf, ...]  (sorted, de-duped)
    """
    # Step 1: get all Qualcomm BDFs (QID endpoints)
    rc, out, _ = ssh.run_command(
        "lspci -D 2>/dev/null | grep -i qualcomm", timeout=30
    )
    if rc != 0 or not out.strip():
        logger.warning("discover_ai200_topology: no Qualcomm devices found")
        return {"topology": {}, "qid_to_l1_dsp": {}, "l1_usp_to_qids": {},
                "l2_usp_to_qids": {}, "all_qid_bdfs": []}

    raw_bdfs = [line.split()[0] for line in out.splitlines() if line.strip()]
    qid_bdfs = [_norm_bdf(b) for b in raw_bdfs]
    logger.info("discover_ai200_topology: found %d Qualcomm BDFs", len(qid_bdfs))

    # Step 2: batch-query hierarchy for all QID BDFs in one SSH call
    bdf_list = " ".join(qid_bdfs)
    batch_cmd = (
        "for b in {bdfs}; do "
        "echo \"BDF:$b\"; "
        "lspci -D -PPP -s $b 2>/dev/null; "
        "done"
    ).format(bdfs=bdf_list)
    rc2, hier_out, _ = ssh.run_command(f"bash -c '{batch_cmd}'", timeout=120)

    # Step 3: parse batch output
    _LABELS = ["RC", "L3_USP", "L3_DSP", "L2_USP", "L2_DSP", "L1_USP", "L1_DSP", "QID"]

    def _parse_hierarchy(path_str: str, domain: str) -> Optional[dict]:
        """Parse 'RC:L3/L3D:BB:DD.F/...' path into labelled BDF dict."""
        components = path_str.strip().split("/")
        if len(components) != 8:
            return None
        result = {}
        for label, comp in zip(_LABELS, components):
            # If component has no ':' (domain prefix missing), prepend domain
            if comp.count(":") == 1:
                comp = f"{domain}:{comp}"
            result[label] = _norm_bdf(comp)
        return result

    # Build per-QID hierarchy map
    qid_hierarchies: Dict[str, dict] = {}  # qid_bdf -> hierarchy labels dict
    current_bdf = None
    for line in hier_out.splitlines():
        if line.startswith("BDF:"):
            current_bdf = _norm_bdf(line[4:].strip())
        elif current_bdf and line.strip():
            # Extract domain from the BDF (e.g. "0001" from "0001:08:00.0")
            domain = current_bdf.split(":")[0]
            h = _parse_hierarchy(line.strip(), domain)
            if h and current_bdf == h.get("QID"):
                qid_hierarchies[current_bdf] = h
            current_bdf = None

    logger.info(
        "discover_ai200_topology: parsed hierarchy for %d/%d QIDs",
        len(qid_hierarchies), len(qid_bdfs),
    )

    # Step 4: build flat lookup views
    qid_to_l1_dsp:  Dict[str, str]       = {}
    l1_usp_to_qids: Dict[str, List[str]] = {}
    l2_usp_to_qids: Dict[str, List[str]] = {}
    topology: dict = {}

    for qid_bdf, h in qid_hierarchies.items():
        qid_to_l1_dsp[qid_bdf] = h["L1_DSP"]

        l1u = h["L1_USP"]
        l1_usp_to_qids.setdefault(l1u, []).append(qid_bdf)

        l2u = h["L2_USP"]
        l2_usp_to_qids.setdefault(l2u, []).append(qid_bdf)

        # Build nested topology (simplified — keyed by RC)
        rc_bdf = h["RC"]
        if rc_bdf not in topology:
            topology[rc_bdf] = {"role": "RC", "l3_usp": h["L3_USP"], "l3_dsp": {}}
        l3d = h["L3_DSP"]
        rc_node = topology[rc_bdf]["l3_dsp"]
        if l3d not in rc_node:
            rc_node[l3d] = {"l2_usp": h["L2_USP"], "l2_dsp": {}}
        l2d = h["L2_DSP"]
        l3_node = rc_node[l3d]["l2_dsp"]
        if l2d not in l3_node:
            l3_node[l2d] = {"l1_usp": h["L1_USP"], "l1_dsp": {}}
        l1d = h["L1_DSP"]
        l2_node = l3_node[l2d]["l1_dsp"]
        if l1d not in l2_node:
            l2_node[l1d] = {"qids": []}
        l2_node[l1d]["qids"].append(qid_bdf)

    logger.info(
        "discover_ai200_topology: %d L1_DSPs, %d L1_USPs, %d L2_USPs",
        len(qid_to_l1_dsp), len(l1_usp_to_qids), len(l2_usp_to_qids),
    )

    return {
        "topology":       topology,
        "qid_to_l1_dsp":  qid_to_l1_dsp,
        "l1_usp_to_qids": l1_usp_to_qids,
        "l2_usp_to_qids": l2_usp_to_qids,
        "all_qid_bdfs":   sorted(qid_hierarchies.keys()),
    }


def issue_sbr(ssh, bridge_bdf: str) -> dict:
    """Issue a PCIe Secondary Bus Reset on *bridge_bdf* via setpci.

    The Bridge Control Register (offset 0x3e, word) bit 6 is the Secondary Bus
    Reset bit.  The sequence:
      1. Assert  SBR: setpci -s <bdf> 0x3e.w=0x42  (bit 6 + bit 1 = 0x42)
      2. Wait 2 s for downstream devices to detect the reset
      3. De-assert SBR: setpci -s <bdf> 0x3e.w=0x02 (clear bit 6, keep bit 1)

    Both commands require sudo.  If ``setpci`` is not installed or the bridge
    BDF is not found, returns failure_classification = FC_SBR_IOCTL.

    Returns a dict with keys:
      ``issued``                bool   — True when both commands succeeded
      ``rc_assert``             int    — setpci assert exit code
      ``rc_deassert``           int    — setpci de-assert exit code
      ``stdout_assert``         str
      ``stdout_deassert``       str
      ``failure_classification`` str   — "" | FC_SBR_CMD | FC_SBR_IOCTL
    """
    result = {
        "bridge_bdf":             bridge_bdf,
        "issued":                 False,
        "rc_assert":              -1,
        "rc_deassert":            -1,
        "stdout_assert":          "",
        "stdout_deassert":        "",
        "failure_classification": "",
    }

    # Check setpci is available
    rc_chk, _, _ = ssh.run_command("which setpci 2>/dev/null", timeout=10)
    if rc_chk != 0:
        logger.warning("issue_sbr: setpci not found on DUT — cannot issue SBR")
        result["failure_classification"] = FC_SBR_IOCTL
        return result

    # Step 1: Assert SBR
    logger.info("issue_sbr: asserting SBR on bridge %s", bridge_bdf)
    rc_a, out_a, _ = ssh.run_command(
        f"setpci -s {bridge_bdf} 0x3e.w=0x42", sudo=True, timeout=15
    )
    result["rc_assert"]      = rc_a
    result["stdout_assert"]  = out_a[:200]

    if rc_a != 0:
        logger.error(
            "issue_sbr: assert SBR FAILED (rc=%d) on %s: %s", rc_a, bridge_bdf, out_a[:100]
        )
        result["failure_classification"] = FC_SBR_CMD
        return result

    # Step 2: Hold the reset for 2 seconds
    time.sleep(2)

    # Step 3: De-assert SBR
    logger.info("issue_sbr: de-asserting SBR on bridge %s", bridge_bdf)
    rc_d, out_d, _ = ssh.run_command(
        f"setpci -s {bridge_bdf} 0x3e.w=0x02", sudo=True, timeout=15
    )
    result["rc_deassert"]     = rc_d
    result["stdout_deassert"] = out_d[:200]

    if rc_d != 0:
        logger.error(
            "issue_sbr: de-assert SBR FAILED (rc=%d) on %s: %s", rc_d, bridge_bdf, out_d[:100]
        )
        result["failure_classification"] = FC_SBR_CMD
        return result

    result["issued"] = True
    logger.info("issue_sbr: SBR complete on bridge %s", bridge_bdf)
    return result


# ---------------------------------------------------------------------------
# Evidence helpers
# ---------------------------------------------------------------------------

def list_crashdump_files(ssh) -> set:
    """Return the current set of filenames in /var/tmp/qaic_crashdump/.

    Call this before a reset operation to establish the baseline; call it
    again after the reset and diff the results to detect new crash dumps.
    Returns an empty set if the directory is absent or empty.
    """
    rc, out, _ = ssh.run_command(
        "ls /var/tmp/qaic_crashdump/ 2>/dev/null", timeout=15
    )
    if rc != 0 or not out.strip():
        return set()
    return set(out.split())


def collect_post_reset_evidence(
    ssh,
    log_dir: str,
    label: str,
    pre_crashdump_files: Optional[set] = None,
) -> dict:
    """Collect dmesg, Qualcomm device listing, and crashdump delta after a reset.

    Args:
        ssh:                  SSH fixture.
        log_dir:              Per-test log directory; evidence files written here.
        label:                Short label for filenames (e.g. 'flr', 'bmc_reboot').
        pre_crashdump_files:  Set of filenames from ``list_crashdump_files()``
                              taken before the reset; None disables crashdump check.

    Returns:
        dict with keys:
          "new_crashdumps"  list[str]  — new dump filenames in /var/tmp/qaic_crashdump/
          "dmesg_saved"     bool
          "lspci_saved"     bool
    """
    result = {"new_crashdumps": [], "dmesg_saved": False, "lspci_saved": False}

    # 1. Save full dmesg output
    logger.info("[%s] Collecting post-reset dmesg …", label)
    rc, dmesg_out, _ = ssh.run_command("dmesg 2>/dev/null", sudo=True, timeout=30)
    if rc == 0 and dmesg_out.strip():
        write_evidence(log_dir, f"{label}_post_reset_dmesg.txt", dmesg_out)
        result["dmesg_saved"] = True
        logger.info("[%s] dmesg saved (%d lines)", label, dmesg_out.count("\n"))
    else:
        logger.warning("[%s] dmesg collection failed (rc=%d)", label, rc)

    # 2. Save Qualcomm PCIe device listing
    logger.info("[%s] Collecting post-reset lspci (Qualcomm devices) …", label)
    rc, lspci_out, _ = ssh.run_command(
        "lspci 2>/dev/null | grep -i qualcomm", timeout=30
    )
    if rc == 0 and lspci_out.strip():
        write_evidence(log_dir, f"{label}_post_reset_lspci_qualcomm.txt", lspci_out)
        result["lspci_saved"] = True
        logger.info(
            "[%s] lspci Qualcomm saved (%d devices)",
            label, len(lspci_out.strip().splitlines()),
        )
    else:
        logger.warning(
            "[%s] lspci Qualcomm collection returned no output (rc=%d)", label, rc
        )

    # 3. Check for new crashdumps
    if pre_crashdump_files is not None:
        logger.info("[%s] Checking /var/tmp/qaic_crashdump/ for new dumps …", label)
        post_files = list_crashdump_files(ssh)
        new_dumps = sorted(post_files - pre_crashdump_files)
        result["new_crashdumps"] = new_dumps
        if new_dumps:
            logger.error(
                "[%s] %d NEW crash dump(s) detected in /var/tmp/qaic_crashdump/: %s",
                label, len(new_dumps), new_dumps,
            )
            write_evidence(
                log_dir, f"{label}_new_crashdumps.txt", "\n".join(new_dumps)
            )
        else:
            logger.info("[%s] No new crash dumps detected", label)

    return result


def write_evidence(log_dir: str, name: str, content: str) -> str:
    """Write *content* to ``log_dir/name`` and return the full path."""
    path = os.path.join(log_dir, name)
    try:
        with open(path, "w") as fh:
            fh.write(content)
        logger.debug("Evidence written: %s (%d bytes)", path, len(content))
    except OSError as exc:
        logger.warning("Could not write evidence file %s: %s", path, exc)
    return path
