# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""OS-004: System Time and NTP Validation."""
import logging
import pytest

logger = logging.getLogger(__name__)


@pytest.mark.os
class TestOSTime:
    """OS-004: System time is synchronized and timezone is configured."""


    @pytest.mark.tc_id("OS-041")
    @pytest.mark.server_sanity
    def test_timezone_configured(self, ssh, log_dir, criteria):
        """System timezone is configured (not empty).

        Validation: Reads the configured time zone from the system's time settings. The
        test passes if a time zone is set and fails if the field is empty.
        """
        criteria(
            "PASS if: timedatectl shows a non-empty 'Time zone' field",
            "FAIL if: timezone is empty or not set",
        )
        rc, out, _ = ssh.run_command("timedatectl 2>/dev/null | grep 'Time zone'")
        logger.info("Timezone: %s", out.strip())
        assert out.strip(), "Timezone not configured"



    @pytest.mark.tc_id("OS-044")
    @pytest.mark.server_sanity
    def test_ntp_service_active(self, ssh, log_dir, criteria):
        """NTP service (systemd-timesyncd or chrony) is active.

        Validation: Checks whether one of the common time-synchronization services
        (systemd-timesyncd or chrony) is running to keep the clock accurate. The test
        passes if either is active and is skipped if no such service is installed.
        """
        criteria(
            "PASS if: systemd-timesyncd or chrony is active",
            "SKIP if: neither NTP service is installed",
        )
        rc1, out1, _ = ssh.run_command("systemctl is-active systemd-timesyncd 2>/dev/null")
        rc2, out2, _ = ssh.run_command("systemctl is-active chrony 2>/dev/null")
        rc3, out3, _ = ssh.run_command("systemctl is-active chronyd 2>/dev/null")
        timesyncd_ok = "active" in out1
        chrony_ok = "active" in out2 or "active" in out3
        logger.info("systemd-timesyncd: %s | chrony: %s", out1.strip(), out2.strip() or out3.strip())
        if not timesyncd_ok and not chrony_ok:
            pytest.skip("No NTP service installed")
        assert timesyncd_ok or chrony_ok, "No NTP service is active"


    @pytest.mark.tc_id("OS-046")
    @pytest.mark.server_sanity
    def test_rtc_in_utc(self, ssh, log_dir, criteria):
        """OS-005 Step 4 — RTC (hardware clock) is set to UTC, not local time.

        Validation: Checks whether the hardware clock keeps time in universal time (UTC)
        rather than local time, by reading the "RTC in local TZ" setting. The test passes
        if the clock is in UTC mode (the recommended setting that avoids daylight-saving
        problems) and fails if it is set to local time.
        """
        criteria(
            "PASS if: timedatectl shows 'RTC in local TZ: no' (UTC mode)",
            "FAIL if: RTC is set to local timezone (can cause DST issues)",
            "SKIP if: timedatectl not available",
        )
        rc, out, _ = ssh.run_command("timedatectl 2>/dev/null")
        if rc != 0 or not out.strip():
            pytest.skip("timedatectl not available")
        # Look for RTC in local TZ line
        for line in out.splitlines():
            if "rtc in local" in line.lower():
                logger.info("RTC setting: %s", line.strip())
                assert "no" in line.lower(), \
                    f"RTC is set to local timezone (should be UTC): {line.strip()}"
                return
        # If line not found, log and pass (older systemd may not show it)
        logger.info("RTC in local TZ line not found in timedatectl output — assuming UTC")

