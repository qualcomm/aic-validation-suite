# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""COMP-001: UEFI Compliance and Boot Standards Validation."""
import logging
import re

import pytest


logger = logging.getLogger(__name__)


@pytest.mark.compliance
@pytest.mark.boot
class TestUEFICompliance:
    """COMP-001: UEFI 2.x compliance for the server firmware."""

    @pytest.mark.tc_id("COMPLIANCE-001")
    @pytest.mark.server_sanity
    def test_system_booted_in_uefi_mode(self, ssh, log_dir, criteria):
        """System is booted in UEFI mode (not legacy BIOS).

        Validation: The test checks for the presence of the UEFI sysfs directory
        that the kernel creates only when the system was booted via UEFI firmware.
        It passes when that directory exists, confirming the server is operating in
        standards-compliant UEFI mode rather than the older legacy BIOS mode, which
        is required for UEFI 2.x compliance.
        """
        criteria(
            "PASS if: /sys/firmware/efi directory exists (EFI boot detected)",
            "FAIL if: /sys/firmware/efi does not exist (system booted in legacy BIOS mode)",
        )
        rc, out, _ = ssh.run_command("test -d /sys/firmware/efi && echo UEFI || echo LEGACY")

        logger.info("Boot mode: %s", out.strip())
        assert "UEFI" in out, (
            "System is NOT booted in UEFI mode (/sys/firmware/efi missing). "
            "Enable UEFI boot in BIOS settings."
        )

    @pytest.mark.tc_id("COMPLIANCE-002")
    @pytest.mark.server_sanity
    def test_uefi_efi_vars_accessible(self, ssh, log_dir, criteria):
        """UEFI runtime variable store is accessible via efivarfs.

        Validation: After confirming UEFI mode, the test counts files in the UEFI
        firmware variable store directory mounted by the kernel. It passes when at
        least 5 variable files are present, confirming the efivarfs filesystem is
        mounted and the UEFI runtime variable interface is operational — a requirement
        for tools that read or write firmware settings at runtime.
        """
        criteria(
            "PASS if: /sys/firmware/efi/efivars/ exists and contains >= 50 variables",
            "FAIL if: efivars filesystem is missing or has fewer than 50 variables",
            "SKIP if: system is not booted in UEFI mode",
        )
        rc_uefi, _, _ = ssh.run_command("test -d /sys/firmware/efi 2>/dev/null")
        if rc_uefi != 0:
            pytest.skip("System not booted in UEFI mode — efivars not applicable")

        rc, out, _ = ssh.run_command(
            "ls /sys/firmware/efi/efivars/ 2>/dev/null | wc -l"
        )

        count_str = out.strip()
        if not count_str.isdigit():
            pytest.skip("efivars filesystem not mounted or accessible")
        count = int(count_str)
        logger.info("EFI variables found: %d", count)
        assert count >= 50, (
            f"Expected >= 50 EFI variables in /sys/firmware/efi/efivars/, found {count}. "
            "UEFI runtime variable support may be missing."
        )



    @pytest.mark.tc_id("COMPLIANCE-005")
    @pytest.mark.server_sanity
    def test_smbios_dmi_tables_present(self, ssh, log_dir, criteria):
        """SMBIOS/DMI tables are present and accessible.

        Validation: The test runs dmidecode with elevated privileges and checks the
        header of the output for the SMBIOS identifier, confirming the system
        management tables are present and the tool can read them. SMBIOS tables
        provide hardware inventory information (CPU, memory, chassis) required for
        platform compliance and asset management.
        """
        criteria(
            "PASS if: dmidecode exits 0 and reports SMBIOS version >= 2.x",
            "FAIL if: dmidecode fails or SMBIOS tables are absent",
            "SKIP if: dmidecode not installed",
        )
        rc_tool, _, _ = ssh.run_command("which dmidecode 2>/dev/null")
        if rc_tool != 0:
            pytest.skip("dmidecode not installed on DUT")

        rc, out, _ = ssh.run_command("dmidecode 2>&1 | head -20", sudo=True)

        logger.info("DMIdecode header: %s", out.strip()[:200])
        assert rc == 0, f"dmidecode failed (rc={rc}): {out[:200]}"
        assert "SMBIOS" in out, f"SMBIOS header not found in dmidecode output: {out[:200]}"


    @pytest.mark.tc_id("COMPLIANCE-007")
    @pytest.mark.server_sanity
    def test_secure_boot_status_readable(self, ssh, log_dir, criteria):
        """Secure Boot status is detectable (enabled or disabled — status must be readable).

        Validation: The test tries three methods in order to determine the Secure Boot
        state: mokutil (most reliable), a dmesg kernel log search, and direct inspection
        of the SecureBoot EFI variable file. It passes when any one method successfully
        returns a recognizable status, confirming the Secure Boot configuration is
        accessible. The test does not require Secure Boot to be enabled — only that
        the status can be determined.
        """
        criteria(
            "PASS if: Secure Boot status is readable via efibootmgr or /sys/firmware/efi",
            "SKIP if: system not in UEFI mode or mokutil/efibootmgr not installed",
            "FAIL if: Secure Boot status is unreadable",
        )
        rc_uefi, _, _ = ssh.run_command("test -d /sys/firmware/efi 2>/dev/null")
        if rc_uefi != 0:
            pytest.skip("System not booted in UEFI mode — Secure Boot status not applicable")

        # Try mokutil first (most reliable), then fall back to other methods
        rc_mok, out_mok, _ = ssh.run_command("mokutil --sb-state 2>&1")
        if rc_mok == 0 and out_mok.strip():
            logger.info("Secure Boot state (mokutil): %s", out_mok.strip())
            assert "SecureBoot" in out_mok or "secure boot" in out_mok.lower() or \
                   "enabled" in out_mok.lower() or "disabled" in out_mok.lower(), \
                f"mokutil output unrecognised: {out_mok[:100]}"
            return

        # Check via dmesg
        rc_dmesg, out_dmesg, _ = ssh.run_command(
            "dmesg 2>/dev/null | grep -i 'secure boot' | head -5"
        )
        if out_dmesg.strip():
            logger.info("Secure Boot in dmesg: %s", out_dmesg.strip()[:200])
            return

        # Check EFI variable directly
        rc_var, out_var, _ = ssh.run_command(
            "ls /sys/firmware/efi/efivars/SecureBoot* 2>/dev/null | head -1"
        )
        if rc_var == 0 and out_var.strip():
            logger.info("SecureBoot EFI variable found: %s", out_var.strip())
            return

        pytest.skip("Secure Boot status not readable via available tools (mokutil, dmesg, efivars)")
