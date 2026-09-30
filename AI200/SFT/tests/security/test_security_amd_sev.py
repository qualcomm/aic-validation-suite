# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""SEC-001/002/003: AMD SEV, Secure Boot, and TPM 2.0 Validation."""
import logging
import pytest


logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_SEV_BIOS_HINT = (
    "To enable: set AMD SEV = Enabled in BIOS/UEFI "
    "(Advanced > CPU Configuration > AMD SEV) and reboot."
)


def _is_amd_cpu(ssh) -> bool:
    """Return True if the host CPU is AMD."""
    rc, out, _ = ssh.run_command(
        "grep -m1 'vendor_id' /proc/cpuinfo 2>/dev/null | cut -d: -f2"
    )
    return rc == 0 and "AuthenticAMD" in out


def _kvm_amd_loaded(ssh) -> bool:
    """Return True if the kvm_amd kernel module is loaded."""
    rc, out, _ = ssh.run_command("lsmod 2>/dev/null | grep -w kvm_amd")
    return rc == 0 and "kvm_amd" in out


def _read_kvm_param(ssh, param: str) -> tuple:
    """Read a kvm_amd module parameter from sysfs.

    Returns (value_str, found) where found=False if the file does not exist.
    """
    rc, out, _ = ssh.run_command(
        f"cat /sys/module/kvm_amd/parameters/{param} 2>/dev/null"
    )
    if rc != 0 or not out.strip():
        return ("", False)
    return (out.strip(), True)


def _param_enabled(value: str) -> bool:
    """Return True if a sysfs boolean parameter is enabled (Y or 1)."""
    return value.strip() in ("Y", "1")


# ---------------------------------------------------------------------------
# SEC-001: AMD SEV
# ---------------------------------------------------------------------------



# ---------------------------------------------------------------------------
# SEC-002: Secure Boot
# ---------------------------------------------------------------------------

@pytest.mark.security
class TestSecureBoot:
    """SEC-002: Secure Boot status and configuration validation."""


    @pytest.mark.tc_id("SECURITY-007")
    @pytest.mark.server_sanity
    def test_secure_boot_status_readable(self, ssh, log_dir, criteria):
        """Secure Boot status can be read from mokutil or EFI variables.

        Validation: After confirming UEFI mode, it asks the standard Secure
        Boot status tool whether Secure Boot is on or off, and if that tool is
        unavailable it falls back to looking for Secure Boot entries among the
        firmware variables. The check passes when the Secure Boot status can be
        read by either method, confirming the firmware exposes this security
        setting.
        """
        criteria(
            "PASS if: mokutil --sb-state returns a status string containing 'SecureBoot'",
            "FAIL if: Secure Boot status is completely unreadable",
            "SKIP if: mokutil is not installed or system is not in UEFI mode",
        )
        rc, out, _ = ssh.run_command(
            "test -d /sys/firmware/efi && echo uefi || echo bios"
        )
        if "bios" in out:
            pytest.skip("Not in UEFI mode -- Secure Boot not applicable")
        rc2, sb_out, _ = ssh.run_command("mokutil --sb-state 2>/dev/null")
        if rc2 != 0 or not sb_out.strip():
            # Fallback: check via EFI variables
            rc3, efivars, _ = ssh.run_command(
                "ls /sys/firmware/efi/efivars/ 2>/dev/null | grep -i secure | wc -l"
            )
            if rc3 != 0 or efivars.strip() == "0":
                pytest.skip(
                    "mokutil not installed and EFI SecureBoot variables not found"
                )
            logger.info("Secure Boot EFI variables count: %s", efivars.strip())
            return
        logger.info("Secure Boot status: %s", sb_out.strip())
        assert "secureboot" in sb_out.lower(), \
            f"Unexpected mokutil output: {sb_out[:100]}"

    @pytest.mark.tc_id("SECURITY-008")
    @pytest.mark.server_sanity
    def test_efi_variables_accessible(self, ssh, log_dir, criteria):
        """EFI variables directory is accessible with > 50 variables.

        Validation: After confirming UEFI mode, it counts the firmware
        configuration variables exposed by the system. The check passes when
        more than fifty are present, which indicates a fully featured,
        standards-compliant UEFI firmware rather than a minimal or broken
        variable store.
        """
        criteria(
            "PASS if: /sys/firmware/efi/efivars/ contains > 50 variables",
            "FAIL if: fewer than 50 EFI variables are found",
            "SKIP if: system is not in UEFI mode",
        )
        rc, out, _ = ssh.run_command(
            "test -d /sys/firmware/efi && echo uefi || echo bios"
        )
        if "bios" in out:
            pytest.skip("Not in UEFI mode")
        rc2, count_out, _ = ssh.run_command(
            "ls /sys/firmware/efi/efivars/ 2>/dev/null | wc -l"
        )
        count = int(count_out.strip()) if count_out.strip().isdigit() else 0
        logger.info("EFI variable count: %d", count)
        if count == 0:
            pytest.skip("EFI variables directory not accessible")
        assert count > 50, \
            f"Too few EFI variables ({count}) -- expected > 50 for UEFI 2.x compliance"




# ---------------------------------------------------------------------------
# SEC-003: TPM 2.0
# ---------------------------------------------------------------------------



# ---------------------------------------------------------------------------

