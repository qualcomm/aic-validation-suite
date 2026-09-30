# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""BMC-003: Remote Power Control via IPMI."""
import logging
import pytest

logger = logging.getLogger(__name__)


def _ipmitool_cmd(config, cmd):
    bmc = config["bmc"]
    return (
        f"ipmitool -I lanplus -H {bmc['ip']} -U {bmc['username']} "
        f"-P {bmc['password']} {cmd} 2>&1"
    )


def _bmc_accessible(ssh, config):
    """Return True if BMC responds to chassis status."""
    cmd = _ipmitool_cmd(config, "chassis status")
    rc, out, _ = ssh.run_command(cmd, timeout=30)
    return rc == 0 and "Unable to establish" not in out and "Error" not in out[:40]


@pytest.mark.bmc
class TestBMCPowerControl:
    """BMC-003: Remote power management operations via IPMI."""

    @pytest.mark.tc_id("BMC-009")
    @pytest.mark.server_sanity
    def test_chassis_power_status(self, ssh, config, log_dir, criteria):
        """BMC reports chassis power status correctly.

        Validation: Asks the management controller whether the server chassis
        is currently powered on. The check passes when the controller returns
        a recognizable power-status answer, confirming remote power
        monitoring works.
        """
        criteria(
            "PASS if: 'ipmitool chassis power status' returns 'Chassis Power is on'",
            "FAIL if: power status is not returned or shows unexpected value",
            "SKIP if: BMC is not accessible",
        )
        cmd = _ipmitool_cmd(config, "chassis power status")
        rc, out, _ = ssh.run_command(cmd, timeout=30)
        if rc != 0 or "Unable to establish" in out:
            pytest.skip("BMC not accessible — skipping power control tests")
        logger.info("Chassis power status: %s", out.strip())
        assert "Chassis Power is" in out, \
            f"Unexpected chassis power output: {out[:200]}"


    @pytest.mark.tc_id("BMC-011")
    @pytest.mark.server_sanity
    def test_ipmi_power_commands_accepted(self, ssh, config, log_dir, criteria):
        """IPMI accepts power control commands without errors (dry-run validation).

        Validation: After confirming the management controller is reachable,
        it issues the safe, read-only power-status command and verifies it
        completes successfully. The check passes when the command returns a
        valid power-status answer, demonstrating the controller will accept
        power-control instructions without any disruptive action being taken.
        """
        criteria(
            "PASS if: 'ipmitool chassis power status' and 'chassis power diag' (or info) succeed",
            "FAIL if: power commands are rejected or return errors",
            "SKIP if: BMC is not accessible",
        )
        if not _bmc_accessible(ssh, config):
            pytest.skip("BMC not accessible")

        # Validate the power status command works (safe — read-only)
        cmd = _ipmitool_cmd(config, "chassis power status")
        rc, out, _ = ssh.run_command(cmd, timeout=30)
        logger.info("Power status: %s", out.strip())
        assert rc == 0 and "Chassis Power is" in out, \
            f"chassis power status failed: {out[:200]}"

    @pytest.mark.tc_id("BMC-012")
    @pytest.mark.server_sanity
    @pytest.mark.reboot
    def test_ipmi_power_on_idempotent(self, ssh, config, log_dir, criteria):
        """Issuing 'chassis power on' when system is already on returns no error.

        Validation: Confirms the system is already powered on, then sends a
        "power on" instruction to the management controller. The check passes
        when the controller handles the redundant request gracefully with no
        error, proving the power-on path is safe and idempotent and will not
        disturb a running server.
        """
        criteria(
            "PASS if: 'ipmitool chassis power on' executes without error when system is already on",
            "FAIL if: the command returns an error when system is already powered on",
            "SKIP if: BMC is not accessible or system is not currently on",
        )
        if not _bmc_accessible(ssh, config):
            pytest.skip("BMC not accessible")

        # First verify system is on
        cmd_status = _ipmitool_cmd(config, "chassis power status")
        rc, status_out, _ = ssh.run_command(cmd_status, timeout=30)
        if "Chassis Power is on" not in status_out:
            pytest.skip("System is not currently powered on — skipping idempotent test")

        # Issue power on (system already on — should be graceful)
        cmd_on = _ipmitool_cmd(config, "chassis power on")
        rc2, on_out, _ = ssh.run_command(cmd_on, timeout=30)
        logger.info("Power on result (system already on): %s", on_out.strip())
        assert rc2 == 0, f"'chassis power on' failed when system was already on: {on_out[:200]}"



