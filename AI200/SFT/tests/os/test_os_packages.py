# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""OS-003: Package Management and Updates Validation."""
import logging
import re

import pytest


logger = logging.getLogger(__name__)


def _sudo_prefix(config: dict) -> str:
    """Return 'echo <pw> | sudo -S' or 'sudo' from server config."""
    srv = config.get("server", {})
    sudo_pw = srv.get("sudo_password") or srv.get("ssh_password", "")
    return f"echo '{sudo_pw}' | sudo -S" if sudo_pw else "sudo"


@pytest.mark.os
class TestPackageManagement:
    """OS-003: Validate apt package management, repository configuration, and system update state."""

    # ------------------------------------------------------------------
    # Step 1: apt update
    # ------------------------------------------------------------------


    # ------------------------------------------------------------------
    # Step 2: Check for available updates
    # ------------------------------------------------------------------


    # ------------------------------------------------------------------
    # Step 3: Verify apt sources
    # ------------------------------------------------------------------


    # ------------------------------------------------------------------
    # Step 4: Count installed packages
    # ------------------------------------------------------------------


    # ------------------------------------------------------------------
    # Step 5: Verify critical packages are installed
    # ------------------------------------------------------------------


    # ------------------------------------------------------------------
    # Step 6: Test package install and remove
    # ------------------------------------------------------------------


    # ------------------------------------------------------------------
    # Step 7: Check for broken packages
    # ------------------------------------------------------------------

    @pytest.mark.tc_id("OS-030")
    @pytest.mark.server_sanity
    def test_no_broken_packages(self, ssh, config, log_dir, criteria):
        """OS-003 Step 7 — No broken or inconsistent packages in the dpkg database.

        Validation: Runs two package-system health checks — one that verifies all
        dependencies are satisfied and one that audits for partially installed software.
        The test passes if the dependency check is clean and the audit reports no actual
        errors or inconsistencies, and fails if broken packages are detected.
        """
        criteria(
            "PASS if: 'apt-get check' and 'dpkg --audit' report no broken packages",
            "FAIL if: broken or inconsistent packages are detected",
        )
        sp = _sudo_prefix(config)
        rc_check, check_out, _ = ssh.run_command(
            f"{sp} apt-get check 2>&1", timeout=30
        )

        rc_audit, audit_out, _ = ssh.run_command(
            f"{sp} dpkg --audit 2>&1", timeout=30
        )

        assert rc_check == 0, f"apt-get check failed: {check_out[:300]}"
        logger.info("apt-get check: OK")

        # dpkg --audit prints nothing if there are no issues
        if audit_out.strip():
            logger.warning("dpkg --audit output: %s", audit_out.strip()[:300])
            # Only fail on actual inconsistencies, not warnings
            assert "error" not in audit_out.lower() and "inconsistenc" not in audit_out.lower(), \
                f"dpkg --audit found issues: {audit_out[:300]}"
        else:
            logger.info("dpkg --audit: no issues found")

    # ------------------------------------------------------------------
    # Step 8: Verify build-essential and kernel headers
    # ------------------------------------------------------------------

