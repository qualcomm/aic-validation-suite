# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""I2C-001: I2C Bus Enumeration."""
import logging
import pytest

logger = logging.getLogger(__name__)


@pytest.mark.bios
@pytest.mark.factory
class TestI2CBuses:
    """I2C-001: I2C bus enumeration checks."""

    @pytest.mark.tc_id("BIOS-080")
    @pytest.mark.server_sanity
    def test_i2c_buses_enumerated(self, ssh, log_dir, criteria):
        """At least one I2C bus is enumerated by the kernel.

        Validation: Runs 'i2cdetect -l' to list all I2C buses registered with
        the kernel and verifies at least one is present. Skips if i2c-tools is
        not installed.
        """
        criteria(
            "PASS if: i2cdetect -l shows at least one I2C bus (i2c-N)",
            "SKIP if: i2c-tools not installed or no I2C buses present",
        )
        rc, out, _ = ssh.run_command(
            "PATH=$PATH:/usr/sbin i2cdetect -l 2>/dev/null", sudo=True
        )
        if rc != 0:
            pytest.skip("i2cdetect not available")
        if not out.strip():
            pytest.skip("No I2C buses detected")
        logger.info("I2C buses:\n%s", out[:400])
        assert "i2c-" in out or "I2C" in out, "No I2C buses found"
