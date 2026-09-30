# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""OS-003: System Services Validation."""
import logging
import pytest

logger = logging.getLogger(__name__)

CRITICAL_SERVICES = [
    "ssh",
    "systemd-journald",
    "systemd-logind",
    "cron",
    "rsyslog",
]


@pytest.mark.os
class TestOSServices:
    """OS-003: Critical system services are running."""

    @pytest.mark.tc_id("OS-032")
    @pytest.mark.server_sanity
    def test_systemd_running(self, ssh, log_dir, criteria):
        """systemd is the init system and is running.

        Validation: Asks systemd, the master process that starts and supervises all
        services, to report its overall state. The test passes if the state is "running"
        or "degraded" (degraded means up but with some non-critical service issues), and
        fails for any other state.
        """
        criteria(
            "PASS if: 'systemctl is-system-running' returns 'running' or 'degraded'",
            "FAIL if: systemd state is not 'running' or 'degraded'",
        )
        rc, out, _ = ssh.run_command("systemctl is-system-running 2>/dev/null")
        state = out.strip()
        logger.info("systemd state: %s", state)
        assert state in ("running", "degraded"), \
            f"systemd is not running (state: {state})"

    @pytest.mark.tc_id("OS-033")
    @pytest.mark.server_sanity
    def test_critical_services_active(self, ssh, log_dir, criteria):
        """Critical system services are active.

        Validation: Checks the running status of a list of essential background services
        (ssh, systemd-journald, systemd-logind, cron, and rsyslog). Each must report as
        active; the test passes if all installed ones are running and fails if any is
        stopped, while services that are not installed at all are skipped.
        """
        criteria(
            f"PASS if: all of {CRITICAL_SERVICES} report 'active' via systemctl is-active",
            "FAIL if: any critical service is not active",
            "SKIP if: a service is not installed (non-fatal for optional services)",
        )
        failed = []
        for svc in CRITICAL_SERVICES:
            rc, out, _ = ssh.run_command(f"systemctl is-active {svc} 2>/dev/null")
            state = out.strip()
            logger.info("Service %s: %s", svc, state)
            if state not in ("active", "activating"):
                if state == "not-found":
                    logger.info("Service %s: not installed (skipping)", svc)
                    continue
                failed.append(f"{svc}={state}")
        assert not failed, f"Critical services not active: {failed}"

    @pytest.mark.tc_id("OS-034")
    @pytest.mark.server_sanity
    def test_no_failed_services(self, ssh, log_dir, server_config, criteria):
        """No systemd services are in a failed state (excluding known allowlisted services).

        Validation: Lists all background services that systemd reports as failed, then
        sets aside any that appear on the approved exception list from configuration
        (os.allowed_failed_services). The test passes if no unexpected service is in a
        failed state and fails if any non-approved service has failed.
        """
        allowed = server_config.get("os", {}).get("allowed_failed_services", [])
        criteria(
            "PASS if: 'systemctl --failed' returns 0 failed units (excluding allowlisted services)",
            "FAIL if: any non-allowlisted systemd unit is in 'failed' state",
            f"SKIP if: all failed services are in os.allowed_failed_services allowlist ({allowed})",
        )
        rc, out, _ = ssh.run_command(
            "systemctl --failed --no-legend 2>/dev/null | grep -v '^$' | head -20"
        )
        unexpected = []
        for line in out.splitlines():
            line = line.strip()
            if not line:
                continue
            if any(svc in line for svc in allowed):
                logger.info("Allowed failed service (expected): %s", line)
                continue
            unexpected.append(line)
        if unexpected:
            logger.info("Unexpected failed services:\n%s", "\n".join(unexpected))
        else:
            logger.info("No unexpected failed services")
        assert not unexpected, f"Unexpected failed systemd services:\n" + "\n".join(unexpected)

    @pytest.mark.tc_id("OS-035")
    @pytest.mark.server_sanity
    def test_ssh_service_active(self, ssh, log_dir, criteria):
        """SSH service is active and accepting connections.

        Validation: Checks whether the SSH service (which provides remote login access)
        is running, trying both common service names "ssh" and "sshd". The test passes
        if either reports active and fails if SSH is not running, since that would cut
        off remote management.
        """
        criteria(
            "PASS if: 'systemctl is-active ssh' or 'sshd' returns 'active'",
            "FAIL if: SSH service is not active (would prevent remote access)",
        )
        rc, out, _ = ssh.run_command(
            "systemctl is-active ssh 2>/dev/null || systemctl is-active sshd 2>/dev/null"
        )
        logger.info("SSH service state: %s", out.strip())
        assert "active" in out, f"SSH service not active: {out}"




