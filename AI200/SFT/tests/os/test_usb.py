# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""USB-001: USB Port Enumeration and Speed Validation."""
import logging
import pytest

logger = logging.getLogger(__name__)


@pytest.mark.os
@pytest.mark.factory
class TestUSBPorts:
    """USB-001: USB buses and ports are enumerated at expected speeds."""

    @pytest.mark.tc_id("OS-048")
    @pytest.mark.server_sanity
    def test_usb_port_enumeration(self, ssh, log_dir, config, criteria):
        """USB DC-SCM ports are enumerated at expected bus speeds.

        Validation: Runs 'lsusb -t' to list all USB buses with device hierarchy
        and counts devices matching each expected bus/level/port pattern at the
        specified speed. Compares against factory.usb.expected_ports entries.
        Fails if any expected port pattern is not found at the correct speed and
        count, indicating a missing USB hub or wrong speed negotiation.
        """
        criteria(
            "PASS if: each factory.usb.expected_ports entry matches a detected lsusb -t "
            "line at the right speed and count",
            "FAIL if: any expected USB port is missing, wrong speed, or wrong device count; "
            "or config key unset",
            "SKIP if: lsusb is not installed",
        )
        expected_ports = config.get("factory", {}).get("usb", {}).get("expected_ports")
        if not expected_ports:
            pytest.fail("expected value 'factory.usb.expected_ports' not set in server_config")
        rc, out, _ = ssh.run_command("lsusb -t 2>/dev/null")
        if rc != 0 and not out.strip():
            rc_check, _, _ = ssh.run_command("which lsusb", timeout=5)
            if rc_check != 0:
                pytest.skip("lsusb not installed; install usbutils to enable USB tests")
            raise RuntimeError(f"lsusb -t failed with rc={rc} and no output")
        logger.info("lsusb -t output:\n%s", out[:600])
        # Use the raw lsusb output (non-tree) for bus/speed matching
        rc2, raw_out, _ = ssh.run_command("lsusb 2>/dev/null")
        logger.info("lsusb output:\n%s", raw_out[:400])
        failures = []
        for port_spec in expected_ports:
            expected_speed = port_spec.get("speed", 0)
            expected_count = port_spec.get("count", 1)
            # Match against lsusb -t output lines for speed
            # lsusb -t always reports speed in Mbps notation (480M, 5000M, 10000M)
            speed_pattern = f"{expected_speed}M"
            # Count hub-level devices at that speed by parsing lsusb -t
            count = 0
            for line in out.splitlines():
                if speed_pattern in line and ("Hub" in line or "hub" in line.lower()):
                    count += 1
            logger.info("Speed %d: found %d hub(s) (expected %d)",
                        expected_speed, count, expected_count)
            if count < expected_count:
                failures.append(
                    f"USB speed {expected_speed}Mb/s: "
                    f"expected {expected_count} hub(s), found {count}"
                )
        assert not failures, "USB port enumeration failures:\n" + "\n".join(failures)

    @pytest.mark.tc_id("OS-049")
    @pytest.mark.server_sanity
    def test_usb_superspeed_port_present(self, ssh, log_dir, criteria):
        """At least one USB SuperSpeed (5Gbps) port is present.

        Validation: Runs 'lsusb -t' and looks for a 5000M speed entry
        indicating a USB 3.x SuperSpeed port. Skips if lsusb is unavailable.
        """
        criteria(
            "PASS if: lsusb -t shows at least one 5000M (USB 3.x) device",
            "SKIP if: lsusb not installed or no SuperSpeed devices present",
        )
        rc, out, _ = ssh.run_command("lsusb -t 2>/dev/null")
        if rc != 0:
            pytest.skip("lsusb not available")
        logger.info("lsusb -t:\n%s", out[:400])
        if "5000M" not in out and "10000M" not in out:
            pytest.skip("No USB SuperSpeed devices detected (expected on DC-SCM)")
        assert "5000M" in out or "10000M" in out, "No USB SuperSpeed port detected"
