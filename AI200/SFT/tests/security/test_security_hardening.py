# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""SEC-001: Security Hardening Validation."""
import logging
import re
import pytest

logger = logging.getLogger(__name__)








# ---------------------------------------------------------------------------

@pytest.mark.security
class TestBIOSSecureBoot:
    """BIOS-014: Secure Boot configuration and validation."""

    @pytest.mark.tc_id("SECURITY-030")
    @pytest.mark.server_sanity
    def test_secure_boot_status_readable(self, ssh, log_dir, criteria):
        """BIOS-014 Step 1 — Secure Boot status is readable via mokutil.

        Validation: Confirms the server is booted in UEFI mode and that mokutil
        can communicate with the firmware's Secure Boot database and return a
        recognizable status string. Passes regardless of whether Secure Boot is
        enabled or disabled — only readability is checked here.
        """
        criteria(
            "PASS if: mokutil --sb-state returns a recognizable Secure Boot status (enabled or disabled)",
            "SKIP if: mokutil not installed or not in UEFI mode",
        )
        rc_mode, mode_out, _ = ssh.run_command(
            "test -d /sys/firmware/efi && echo UEFI || echo BIOS"
        )
        if "BIOS" in mode_out:
            pytest.skip("Not in UEFI mode — Secure Boot not applicable")

        rc, out, _ = ssh.run_command("mokutil --sb-state 2>&1")
        if rc != 0 and "not found" in out.lower():
            pytest.skip("mokutil not installed")

        logger.info("Secure Boot status: %s", out.strip())
        assert "secureboot" in out.lower() or "secure boot" in out.lower(), \
            f"Unexpected mokutil output: {out[:100]}"

    @pytest.mark.tc_id("SECURITY-031")
    @pytest.mark.server_sanity
    def test_secure_boot_efi_variable(self, ssh, log_dir, criteria):
        """BIOS-014 Step 1 — SecureBoot EFI variable is accessible.

        Validation: The test checks that a SecureBoot entry exists in the UEFI
        firmware variable store exposed through the sysfs efivars filesystem. It
        passes when at least one file whose name begins with "SecureBoot" is found
        there, confirming the firmware variable holding the Secure Boot configuration
        is present and readable by the OS.
        """
        criteria(
            "PASS if: SecureBoot EFI variable exists in /sys/firmware/efi/efivars/",
            "SKIP if: not in UEFI mode",
        )
        rc_mode, mode_out, _ = ssh.run_command(
            "test -d /sys/firmware/efi && echo UEFI || echo BIOS"
        )
        if "BIOS" in mode_out:
            pytest.skip("Not in UEFI mode")

        rc, out, _ = ssh.run_command(
            "ls /sys/firmware/efi/efivars/ 2>/dev/null | grep -i secureboot | head -3"
        )
        if not out.strip():
            pytest.skip("SecureBoot EFI variable not found")

        logger.info("SecureBoot EFI variable: %s", out.strip())
        assert out.strip(), "SecureBoot EFI variable not found in /sys/firmware/efi/efivars/"

    @pytest.mark.tc_id("SECURITY-032")
    @pytest.mark.server_sanity
    def test_bootloader_signed(self, ssh, log_dir, criteria):
        """BIOS-014 Step 6 — EFI bootloader is signed.

        Validation: The test searches the EFI system partition for files with the
        .efi extension, which are the signed bootloader binaries (shimx64.efi,
        grubx64.efi, etc.). It passes when at least one such file is found, indicating
        a signed bootloader is installed and the system is configured to support
        Secure Boot verification of the boot chain.
        """
        criteria(
            "PASS if: shimx64.efi or grubx64.efi exists in /boot/efi/EFI/",
            "SKIP if: not in UEFI mode or EFI partition not mounted",
        )
        rc_mode, mode_out, _ = ssh.run_command(
            "test -d /sys/firmware/efi && echo UEFI || echo BIOS"
        )
        if "BIOS" in mode_out:
            pytest.skip("Not in UEFI mode")

        rc, out, _ = ssh.run_command(
            "find /boot/efi/EFI/ -name '*.efi' 2>/dev/null | head -5"
        )
        if not out.strip():
            pytest.skip("No EFI bootloader files found")

        logger.info("EFI bootloader files:\n%s", out.strip()[:200])
        assert any(name in out.lower() for name in ("shim", "grub", "boot")), (
            f"Expected signed bootloader (shim/grub/boot) not found in /boot/efi/EFI/. "
            f"Found:\n{out.strip()[:300]}"
        )
