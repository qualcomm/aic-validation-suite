# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""BMC-001: BMC Connectivity and IPMI Validation."""
import logging
import pytest
from framework.utils import ipmitool_cmd as _ipmitool_cmd_util, redact_password as _redact_util, version_at_least

logger = logging.getLogger(__name__)


def _ipmitool_cmd(config, cmd):
    """Local alias for backward compatibility — delegates to framework.utils.ipmitool_cmd."""
    return _ipmitool_cmd_util(config, cmd)


def _redact(cmd: str) -> str:
    """Return command string with -P <password> replaced for safe logging."""
    return _redact_util(cmd)


@pytest.mark.bmc
class TestBMCConnectivity:
    """BMC-001: BMC is accessible and IPMI commands work."""

    @pytest.mark.tc_id("BMC-001")
    @pytest.mark.server_sanity
    def test_ipmitool_installed(self, ssh, log_dir, criteria):
        """ipmitool is installed on the server.

        Validation: Asks the server for the version of its IPMI command-line
        utility and confirms the response identifies it as "ipmitool". This
        proves the tool needed to talk to the baseboard management controller
        is present; if the tool is missing the check is skipped rather than
        failed.
        """
        criteria(
            "PASS if: ipmitool binary is present and '--version' output contains 'ipmitool'",
            "FAIL if: ipmitool is not installed on the server",
            "SKIP if: ipmitool binary not found (non-fatal — BMC tests will also skip)",
        )
        rc, out, _ = ssh.run_command("ipmitool --version 2>&1 | head -1")
        if rc != 0:
            pytest.skip("ipmitool not installed")
        logger.info("ipmitool version: %s", out.strip())
        assert "ipmitool" in out.lower()

    @pytest.mark.tc_id("BMC-003")
    @pytest.mark.server_sanity
    def test_ipmi_mc_info(self, ssh, config, log_dir, criteria):
        """IPMI mc info command returns BMC information.

        Validation: Queries the management controller over the network for its
        identity card (device ID, firmware revision, IPMI version, and
        manufacturer). The check passes when the controller returns this basic
        information, confirming it is online and answering management
        queries.
        """
        criteria(
            "PASS if: 'ipmitool mc info' returns BMC fields and Firmware Revision >= factory.firmware.expected_bmc_version (newer is OK)",
            "FAIL if: BMC firmware is older than the expected baseline, or config key unset",
            "SKIP if: BMC is not accessible via IPMI LAN+",
        )
        cmd = _ipmitool_cmd(config, "mc info")
        rc, out, _ = ssh.run_command(cmd, timeout=30)
        if "Unable to establish" in out or (rc != 0 and not out.strip()):
            pytest.skip(f"BMC not accessible: {out[:100]}")
        for line in out.splitlines():
            if any(k in line for k in ("Device ID", "Firmware Revision", "IPMI Version", "Manufacturer")):
                logger.info("BMC: %s", line.strip())
        assert "Device ID" in out or "Firmware Revision" in out, \
            f"mc info missing expected fields: {out[:200]}"

        # --- Factory: assert exact BMC firmware version ---
        expected_bmc_fw = config.get("factory", {}).get("firmware", {}).get("expected_bmc_version")
        if not expected_bmc_fw:
            pytest.fail("expected value 'factory.firmware.expected_bmc_version' not set in server_config")
        fw_line = next((l for l in out.splitlines() if "Firmware Revision" in l), "")
        if fw_line:
            actual_fw = fw_line.split(":")[-1].strip()
            logger.info("BMC firmware: expected(minimum)=%s actual=%s", expected_bmc_fw, actual_fw)
            assert version_at_least(actual_fw, expected_bmc_fw), (
                f"BMC firmware too old: expected >= {expected_bmc_fw}, got {actual_fw}"
            )

    @pytest.mark.tc_id("BMC-004")
    @pytest.mark.server_sanity
    def test_ipmi_chassis_status(self, ssh, config, log_dir, criteria):
        """IPMI chassis status is retrievable.

        Validation: Asks the management controller for the chassis status and
        reads the "System Power" field. The check passes when the controller
        reports the system as powered on, confirming the controller can
        observe and report the server's power state.
        """
        criteria(
            "PASS if: chassis status contains 'System Power' and value is 'on'",
            "FAIL if: System Power is not 'on' or field is missing from output",
            "SKIP if: BMC is not accessible via IPMI LAN+",
        )
        cmd = _ipmitool_cmd(config, "chassis status")
        rc, out, _ = ssh.run_command(cmd, timeout=30)
        if "Unable to establish" in out or (rc != 0 and not out.strip()):
            pytest.skip("BMC not accessible")
        for line in out.splitlines():
            if "Power" in line or "Chassis" in line:
                logger.info("Chassis: %s", line.strip())
        import re as _re
        assert "System Power" in out, f"chassis status missing System Power: {out[:200]}"
        # Parse the exact 'System Power : on' field rather than substring 'on' anywhere
        power_match = _re.search(r"System Power\s*:\s*(\S+)", out, _re.IGNORECASE)
        assert power_match and power_match.group(1).lower() == "on", (
            f"System power is not 'on': {out}"
        )

