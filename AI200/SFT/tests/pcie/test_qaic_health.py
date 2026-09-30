# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""QAIC-HEALTH: Qualcomm AI200 (Cloud AI 100) Device Health and Status Validation.

Uses /opt/qti-aic/tools/qaic-util -j as the primary data source.
The -j flag writes a JSON file to /tmp/qaic_devices.json containing a
'device_info' array with one object per QID.

Sample JSON fields per device (from qaic-util -j):
    "qid": 0,
    "dev_status": "Ready",
    "pci_address": "0001:08:00.0",
    "current_link_speed": "32GT/s",
    "current_link_width": "16",
    "max_link_speed": "32GT/s",
    "dev_link": "/dev/accel/accel0",
    "hw_version": "0.3.2.0",
    "fw_qc_image_version": "202605152140",
    "nsp_version": "2.2.1.1",
    "dram_total_KB": 31299524,
    "dram_free_KB": 30783644,
    "nsp_total": 4,
    "nsp_free": 4,
    "soc_temparature_degree_C": 40,
    "soc_power_watts": 15,
    "soc_tdp_cap_watts": 80,
    "num_retired_ddr_pages": 0
"""
import logging
import re

import pytest


logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_QAIC_UTIL = "/opt/qti-aic/tools/qaic-util"
_QAIC_VER_UTIL = "/opt/qti-aic/tools/qaic-version-util"

# Hard wall-clock ceiling for `qaic-util -j` inside PCIe tests.  A fully
# populated 192-QID AI200 shelf can legitimately take minutes to enumerate,
# so PCIe tests wait up to one hour rather than fail on wait time alone.
# Applied only at PCIe call sites; the helper `_run_qaic_util` keeps its
# own 30 s default so callers outside tests/pcie/ (e.g. tests/reset/) are
# unaffected.
QAIC_UTIL_TIMEOUT_SEC = 3600

_SOC_TEMP_WARN_C = 85.0    # warn above this
_SOC_TEMP_FAIL_C = 95.0    # fail above this (critical)
_DRAM_FREE_MIN_PCT = 50.0  # at idle, at least 50% DRAM should be free
_IDLE_POWER_WARN_W = 50.0  # warn if idle SOC power exceeds this


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

_DRIVER_NOT_LOADED_MSGS = (
    "QAIC driver is not installed",
    "failed to initialize driver",
    "Failed to obtain device IDs",
)


def _qaic_util_available(ssh) -> bool:
    rc, _, _ = ssh.run_command(f"sudo test -x {_QAIC_UTIL} 2>/dev/null", sudo=True)
    return rc == 0


def _qaic_driver_loaded(ssh) -> bool:
    """Return True if the QAIC kernel driver is loaded (uses _run_qaic_util internally)."""
    rc, _, devices = _run_qaic_util(ssh, timeout=QAIC_UTIL_TIMEOUT_SEC)
    return rc == 0 and bool(devices)


def _load_devices(ssh, timeout: int = QAIC_UTIL_TIMEOUT_SEC):
    """Run qaic-util -j once and return (devices, skip_reason).

    Combines the _qaic_util_available + _qaic_driver_loaded + _run_qaic_util
    triple into a single SSH round-trip.  Callers should pytest.skip(reason)
    when reason is non-empty, then use devices for their assertions.

    Usage:
        devices, reason = _load_devices(ssh)
        if reason:
            pytest.skip(reason)
    """
    if not _qaic_util_available(ssh):
        return [], f"{_QAIC_UTIL} not installed — QTI AIC SDK may not be installed"
    rc, out, devices = _run_qaic_util(ssh, timeout=timeout)
    if rc != 0:
        return [], f"qaic-util -j failed (rc={rc}): {out[:200]}"
    if not devices:
        return [], "QAIC kernel driver not loaded or returned no devices — run: modprobe qaic"
    return devices, ""


_QAIC_JSON_TMP = "/tmp/qaic_devices.json"


def _run_qaic_util(ssh, timeout: int = 30):
    """Run qaic-util -j, parse JSON, and return (rc, raw_output, parsed_devices).

    Uses -j (JSON output to a temp file) instead of -q (legacy text format) because:
    - JSON is unambiguous and requires no line-by-line parsing
    - -j already contains mhi_id, avoiding a separate sysfs walk
    - -j does not interleave [error][QDeviceRepository] warning lines into stdout
    """
    # Write JSON to a temp file then read it back (qaic-util -j writes to a file, not stdout)
    rc, _, _ = ssh.run_command(
        f"sudo {_QAIC_UTIL} -j {_QAIC_JSON_TMP} 2>/dev/null",
        sudo=True, timeout=timeout
    )
    if rc != 0:
        return rc, "", []

    rc2, raw, _ = ssh.run_command(f"cat {_QAIC_JSON_TMP} 2>/dev/null", timeout=10)
    if rc2 != 0 or not raw.strip():
        return 1, "", []

    devices = _parse_qaic_util(raw)
    return 0, raw, devices


def _parse_qaic_util(output: str) -> list:
    """Parse qaic-util -j JSON output into a list of normalised device dicts.

    Each returned dict has the same internal field names that test code uses,
    regardless of whether they came from -j JSON or the legacy -q text format.
    JSON field → internal name mapping mirrors the old text parser's _str_map/_num_map.
    """
    import json as _json

    try:
        data = _json.loads(output)
    except (_json.JSONDecodeError, ValueError):
        return []

    devices = []
    for dev in data.get("device_info", []):
        # Normalise to the internal field names the tests expect
        d = {
            "qid":              dev.get("qid"),
            "status":           dev.get("dev_status", "Unknown"),   # dev_status → status
            "mhi_id":           dev.get("mhi_id"),
            "pci_address":      dev.get("pci_address", ""),
            "link_speed":       dev.get("current_link_speed", ""),
            "link_width":       dev.get("current_link_width", ""),
            "max_link_speed":   dev.get("max_link_speed", ""),
            "max_link_width":   dev.get("max_link_width", ""),
            "dev_link":         dev.get("dev_link", ""),
            "hw_version":       dev.get("hw_version", ""),
            "fw_version":       dev.get("fw_version", ""),
            "fw_qc_image_version": dev.get("fw_qc_image_version", ""),
            "nsp_version":      dev.get("nsp_version", ""),
            "sku_type":         dev.get("sku_type", ""),
            "complex_id":       dev.get("complex_id", ""),
            "board_serial":     dev.get("board_serial", ""),
            "nnc_protocol_version": dev.get("nnc_protocol_version", ""),
            "boot_interface":   dev.get("current_boot_interface", ""),
            "device_capabilities": dev.get("device_capabilities", ""),
            "sbl_image":        dev.get("sbl_image", ""),
            # Numeric fields — already typed as numbers in JSON
            "soc_temp":         dev.get("soc_temparature_degree_C"),  # note typo in firmware JSON key
            "soc_power":        dev.get("soc_power_watts"),
            "soc_tdp":          dev.get("soc_tdp_cap_watts"),
            "board_power":      dev.get("board_power_watts"),
            "dram_total_kb":    dev.get("dram_total_KB"),
            "dram_free_kb":     dev.get("dram_free_KB"),
            "dram_frag_pct":    dev.get("dram_fragmentation_percentage"),
            "nsp_total":        dev.get("nsp_total"),
            "nsp_free":         dev.get("nsp_free"),
            "vc_total":         dev.get("vc_total"),
            "vc_free":          dev.get("vc_free"),
            "pc_total":         dev.get("pc_total"),
            "pc_reserved":      dev.get("pc_reserved"),
            "mcid_total":       dev.get("mcid_total"),
            "mcid_free":        dev.get("mcid_free"),
            "sem_total":        dev.get("semaphore_total"),
            "sem_free":         dev.get("semaphore_free"),
            "networks_loaded":  dev.get("num_networks_loaded"),
            "networks_active":  dev.get("num_networks_active"),
            "constants_loaded": dev.get("num_constant_loaded"),
            "constants_in_use": dev.get("num_constant_in-use") or dev.get("num_constant_in_use"),
            "retired_pages":    dev.get("num_retired_ddr_pages"),
            "nsp_freq_mhz":     dev.get("neural_processor_frequency_Mhz"),
            "ddr_freq_mhz":     dev.get("ddr_frequency_Mhz"),
            "compnoc_freq_mhz": dev.get("compute_noc_frequency_Mhz"),
            "memnoc_freq_mhz":  dev.get("memory_noc_frequency_Mhz"),
            "sysnoc_freq_mhz":  dev.get("system_noc_frequency_Mhz"),
            "pvs_image_version": dev.get("pvs_image_version"),
        }
        devices.append(d)
    return devices


# ---------------------------------------------------------------------------
# QAIC-HEALTH-001: Device Detection and Basic Status
# ---------------------------------------------------------------------------

@pytest.mark.pcie
class TestQAICBasicStatus:
    """QAIC-HEALTH-001: All AI200 devices are detected and in Ready state."""



    @pytest.mark.tc_id("PCIE-053")
    @pytest.mark.server_sanity
    def test_all_devices_ready(self, ssh, log_dir, criteria):
        """QAIC-HEALTH-001 Step 3 — All AI200 devices report Status:Ready.

        Validation: Runs the management tool and reads the reported status of each
        accelerator, confirming every device is in the Ready state. The check fails
        if any device is in another state such as Error, Initializing, or Unknown,
        and is skipped if the tool or driver is unavailable.
        """
        criteria(
            "PASS if: every device shows Status:Ready",
            "FAIL if: any device is not Ready (e.g., Error, Initializing, Unknown)",
            "SKIP if: qaic-util not installed",
        )
        devices, reason = _load_devices(ssh)
        if reason:
            pytest.skip(reason)


        not_ready = []
        for d in devices:
            status = d.get("status", "unknown")
            if status.lower() != "ready":
                not_ready.append(f"QID {d['qid']}: Status={status}")
            else:
                logger.info("QID %d: Status=Ready ✓", d["qid"])

        assert not not_ready, \
            "AI200 devices not in Ready state:\n" + "\n".join(not_ready)



    @pytest.mark.tc_id("PCIE-056")
    @pytest.mark.server_sanity
    def test_all_devices_pcie_gen5(self, ssh, log_dir, criteria):
        """All AI200 QIDs are operating at PCIe Gen5 (32GT/s) link speed.

        Validation: Reads the current PCIe link speed reported by qaic-util for
        every QID and confirms it is 32GT/s — the Gen5 signaling rate. Any device
        negotiating at a lower speed (e.g. Gen4 at 16GT/s) indicates a link
        training issue, a slot or cable limitation, or a BIOS setting that caps
        the link generation. The test passes only when every device is running
        at full Gen5 speed.
        """
        criteria(
            "PASS if: all QIDs report Current Link Speed = 32GT/s (PCIe Gen5)",
            "FAIL if: any QID is running below 32GT/s (link degraded or misconfigured)",
            "SKIP if: qaic-util not installed or QAIC driver not loaded",
        )
        devices, reason = _load_devices(ssh)
        if reason:
            pytest.skip(reason)


        not_gen5 = []
        for d in devices:
            qid = d.get("qid", "?")
            speed = d.get("link_speed", "")
            max_speed = d.get("max_link_speed", "")
            logger.info("QID %s: Current Link Speed=%s, Max Link Speed=%s",
                        qid, speed, max_speed)
            if speed != "32GT/s":
                not_gen5.append(
                    f"QID {qid}: current={speed or 'N/A'}, max={max_speed or 'N/A'}"
                )

        assert not not_gen5, (
            f"The following QIDs are NOT running at PCIe Gen5 (32GT/s):\n  "
            + "\n  ".join(not_gen5)
        )
        logger.info("All %d QIDs confirmed at PCIe Gen5 (32GT/s) ✓", len(devices))


# ---------------------------------------------------------------------------
# QAIC-HEALTH-002: Thermal Validation
# ---------------------------------------------------------------------------



# ---------------------------------------------------------------------------
# QAIC-HEALTH-003: Power Validation
# ---------------------------------------------------------------------------



# ---------------------------------------------------------------------------
# QAIC-HEALTH-004: Memory (DRAM) Validation
# ---------------------------------------------------------------------------

        # Fragmentation is informational — don't fail


# ---------------------------------------------------------------------------
# QAIC-HEALTH-005: NSP and Resource Availability
# ---------------------------------------------------------------------------



# ---------------------------------------------------------------------------
# QAIC-HEALTH-006: Firmware and Version Validation
# ---------------------------------------------------------------------------

@pytest.mark.pcie
class TestQAICFirmware:
    """QAIC-HEALTH-006: AI200 firmware versions are readable and consistent."""





    @pytest.mark.tc_id("PCIE-080")
    @pytest.mark.factory
    @pytest.mark.server_sanity
    def test_qaic_fw_version_golden(self, ssh, log_dir, config, criteria):
        """All AI200 QIDs run the factory-expected firmware version.

        Validation: Reads the expected QID firmware version from
        factory.firmware.expected_qid_fw_version in server_config.yaml, then
        queries qaic-util and asserts every device's fw_version matches exactly.
        Fails (not skips) if the config key is absent or null, to force explicit
        configuration before factory runs. Skips if qaic-util is not installed
        or no devices are present.
        """
        criteria(
            "PASS if: all QIDs report fw_version == factory.firmware.expected_qid_fw_version",
            "FAIL if: any QID fw_version differs, or config key is unset",
            "SKIP if: qaic-util not installed or no devices present",
        )
        expected_fw = (
            config.get("factory", {}).get("firmware", {}).get("expected_qid_fw_version")
        )
        if expected_fw is None:
            pytest.fail(
                "factory.firmware.expected_qid_fw_version not set in server_config.yaml. "
                "Set it to the fw_version string reported by qaic-util (e.g. '202605152140')."
            )

        devices, reason = _load_devices(ssh)
        if reason:
            pytest.skip(reason)

        failures = []
        for d in devices:
            actual = d.get("fw_version", "")
            logger.info("QID %d: fw_version=%s (expected %s)", d["qid"], actual, expected_fw)
            if actual != expected_fw:
                failures.append(
                    f"QID {d['qid']}: got '{actual}', expected '{expected_fw}'"
                )

        assert not failures, (
            f"QID firmware version mismatch ({len(failures)} device(s)):\n"
            + "\n".join(failures)
        )
        logger.info(
            "All %d QIDs confirmed at fw_version=%s ✓", len(devices), expected_fw
        )


# ---------------------------------------------------------------------------
# QAIC-HEALTH-007: DDR Page Retirement
# ---------------------------------------------------------------------------



# ---------------------------------------------------------------------------
# QAIC-HEALTH-008: Frequency Validation
# ---------------------------------------------------------------------------



# ---------------------------------------------------------------------------
# QAIC-HEALTH-009: Collect Full Diagnostic Snapshot
# ---------------------------------------------------------------------------

