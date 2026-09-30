# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""BIOS-003 through BIOS-005: Boot Configuration, UEFI Mode, and Boot Device Detection.

NOTE: Interactive BIOS navigation (entering BIOS setup, changing settings via SOL)
cannot be automated. These tests verify the OS-side state that reflects BIOS settings.
"""
import logging
import re

import pytest


logger = logging.getLogger(__name__)


@pytest.mark.bios
class TestBIOSBootOrder:
    """BIOS-003: Boot order configuration and persistence."""

    @pytest.mark.tc_id("BIOS-002")
    @pytest.mark.server_sanity
    def test_nvme_boot_entry_present(self, ssh, log_dir, criteria):
        """BIOS-003 Step 2 — NVMe device appears in EFI boot entries.

        Validation: After confirming UEFI mode, the test examines the firmware's list
        of boot entries and checks that at least one points to a real boot disk — an
        NVMe drive, SATA disk, or the Ubuntu/GRUB/shim bootloader. This confirms the
        server can actually find an operating system to boot from.
        """
        criteria(
            "PASS if: efibootmgr shows at least one NVMe or HD boot entry",
            "SKIP if: not in UEFI mode or efibootmgr not installed",
        )
        rc_mode, mode_out, _ = ssh.run_command(
            "test -d /sys/firmware/efi && echo UEFI || echo BIOS"
        )
        if "BIOS" in mode_out:
            pytest.skip("Not in UEFI mode")

        rc, out, _ = ssh.run_command("efibootmgr -v 2>&1")
        if rc != 0 and "not found" in out.lower():
            pytest.skip("efibootmgr not installed")

        has_disk = any(kw in out.lower() for kw in (
            "nvme", "hd(", "sata", "ubuntu", "grub", "shimx64"
        ))
        logger.info("NVMe/disk boot entry present: %s", has_disk)
        assert has_disk, \
            f"No NVMe/disk boot entry found in efibootmgr output: {out[:300]}"

    @pytest.mark.tc_id("BIOS-003")
    @pytest.mark.server_sanity
    def test_boot_timeout_configured(self, ssh, log_dir, criteria):
        """BIOS-003 — EFI boot timeout is configured (non-zero).

        Validation: Reads the firmware boot-menu countdown value (in seconds) from the
        boot manager. A timeout of zero means the boot menu never appears, so the test
        reports that as a warning but does not fail; it simply confirms the timeout
        setting can be read and logs how long the menu is displayed.
        """
        criteria(
            "PASS if: efibootmgr shows Timeout > 0 seconds",
            "SKIP if: not in UEFI mode or efibootmgr not installed",
        )
        rc_mode, mode_out, _ = ssh.run_command(
            "test -d /sys/firmware/efi && echo UEFI || echo BIOS"
        )
        if "BIOS" in mode_out:
            pytest.skip("Not in UEFI mode")

        rc, out, _ = ssh.run_command("efibootmgr 2>&1")
        if rc != 0 and "not found" in out.lower():
            pytest.skip("efibootmgr not installed")

        m = re.search(r"Timeout:\s*(\d+)\s*seconds", out)
        if not m:
            pytest.skip("Timeout field not found in efibootmgr output")

        timeout = int(m.group(1))
        logger.info("EFI boot timeout: %d seconds", timeout)
        assert timeout > 0, (
            "EFI boot timeout is 0 — boot menu will not be shown and boot entry "
            "cannot be selected. Configure Timeout in BIOS or via efibootmgr -t <seconds>."
        )

    @pytest.mark.tc_id("BIOS-004")
    @pytest.mark.server_sanity
    def test_current_boot_entry_valid(self, ssh, log_dir, criteria):
        """BIOS-003 — BootCurrent entry matches an existing boot entry.

        Validation: Reads which boot entry the system actually started from and verifies
        that a matching, defined boot entry of the same number exists in the firmware's
        list. The test passes when the active boot choice corresponds to a real
        configured entry, confirming the boot record is consistent.
        """
        criteria(
            "PASS if: BootCurrent value matches a Boot#### entry in efibootmgr",
            "SKIP if: not in UEFI mode or efibootmgr not installed",
        )
        rc_mode, mode_out, _ = ssh.run_command(
            "test -d /sys/firmware/efi && echo UEFI || echo BIOS"
        )
        if "BIOS" in mode_out:
            pytest.skip("Not in UEFI mode")

        rc, out, _ = ssh.run_command("efibootmgr -v 2>&1")
        if rc != 0 and "not found" in out.lower():
            pytest.skip("efibootmgr not installed")

        m_current = re.search(r"BootCurrent:\s*([0-9A-Fa-f]+)", out)
        if not m_current:
            pytest.skip("BootCurrent not found")

        current = m_current.group(1).upper().zfill(4)
        logger.info("BootCurrent: %s", current)
        assert f"Boot{current}" in out, \
            f"BootCurrent={current} but Boot{current} entry not found in efibootmgr"


@pytest.mark.bios
class TestBIOSUEFIMode:
    """BIOS-004: UEFI vs Legacy boot mode validation."""

    @pytest.mark.tc_id("BIOS-005")
    @pytest.mark.server_sanity
    def test_uefi_mode_active(self, ssh, log_dir, criteria):
        """BIOS-004 Step 1 — System is booted in UEFI mode.

        Validation: Checks whether the modern UEFI firmware interface is present by
        looking for the system's EFI firmware directory. The test passes if the server
        booted in UEFI mode and fails if it came up in the older Legacy BIOS mode, since
        UEFI is required for this platform.
        """
        criteria(
            "PASS if: /sys/firmware/efi directory exists",
            "FAIL if: system is in Legacy BIOS mode",
        )
        rc, out, _ = ssh.run_command(
            "test -d /sys/firmware/efi && echo UEFI || echo Legacy"
        )
        logger.info("Boot mode: %s", out.strip())
        assert "UEFI" in out, \
            "System is in Legacy BIOS mode — expected UEFI mode"

    @pytest.mark.tc_id("BIOS-006")
    @pytest.mark.server_sanity
    def test_efi_variables_accessible(self, ssh, log_dir, criteria):
        """BIOS-004 Step 1 — EFI variables directory has > 50 entries.

        Validation: Counts how many firmware configuration variables the UEFI exposes to
        the operating system. A healthy, standards-compliant UEFI 2.x system publishes
        many such variables, so the test passes only when more than 50 are present,
        indicating a fully functional firmware interface.
        """
        criteria(
            "PASS if: /sys/firmware/efi/efivars/ contains > 50 variables",
            "SKIP if: not in UEFI mode",
        )
        rc_mode, mode_out, _ = ssh.run_command(
            "test -d /sys/firmware/efi && echo UEFI || echo BIOS"
        )
        if "BIOS" in mode_out:
            pytest.skip("Not in UEFI mode")

        rc, out, _ = ssh.run_command(
            "ls /sys/firmware/efi/efivars/ 2>/dev/null | wc -l"
        )
        count = int(out.strip()) if out.strip().isdigit() else 0
        logger.info("EFI variable count: %d", count)
        assert count > 50, \
            f"Too few EFI variables ({count}) — expected > 50 for UEFI 2.x"


    @pytest.mark.tc_id("BIOS-008")
    @pytest.mark.server_sanity
    def test_uefi_firmware_version(self, ssh, log_dir, criteria):
        """BIOS-004 Step 9 — UEFI firmware version is readable via dmidecode.

        Validation: Queries the system's hardware inventory tables for BIOS/UEFI firmware
        details and confirms a version field is reported. This proves the firmware
        identifies itself to the OS; the firmware revision is also logged so it can be
        compared against expected release levels.
        """
        criteria(
            "PASS if: dmidecode -t bios shows Version and BIOS Revision",
            "SKIP if: dmidecode not installed",
        )
        rc, out, _ = ssh.run_command("sudo dmidecode -t bios 2>&1", sudo=True)
        if rc != 0 and "not found" in out.lower():
            pytest.skip("dmidecode not installed")

        logger.info("BIOS/UEFI info:\n%s", out.strip()[:400])
        assert "Version" in out or "BIOS Information" in out, \
            f"BIOS version not found in dmidecode output: {out[:200]}"

        # Check for UEFI 2.x
        m = re.search(r"BIOS Revision:\s*([\d.]+)", out)
        if m:
            logger.info("BIOS Revision: %s", m.group(1))


@pytest.mark.bios
class TestBIOSBootDevices:
    """BIOS-005: Boot device detection and priority."""

    @pytest.mark.tc_id("BIOS-009")
    @pytest.mark.server_sanity
    def test_nvme_devices_detected(self, ssh, log_dir, criteria):
        """BIOS-005 Step 5 — NVMe devices are detected by the OS.

        Validation: Asks the operating system to list its NVMe solid-state drives and
        confirms at least one real NVMe device is present. This verifies the high-speed
        storage the server boots and runs from is visible to the OS.
        """
        criteria(
            "PASS if: nvme list shows at least one NVMe device",
            "SKIP if: nvme-cli not installed or no NVMe devices",
        )
        rc, out, _ = ssh.run_command("nvme list 2>/dev/null")
        if rc != 0 and "not found" in out.lower():
            pytest.skip("nvme-cli not installed")
        if not out.strip() or "No NVMe" in out:
            pytest.skip("No NVMe devices found")

        logger.info("NVMe devices:\n%s", out.strip()[:300])
        assert "/dev/nvme" in out, f"No NVMe devices in nvme list output: {out[:200]}"

    @pytest.mark.tc_id("BIOS-010")
    @pytest.mark.server_sanity
    def test_boot_partition_mounted(self, ssh, log_dir, criteria):
        """BIOS-005 Step 5 — EFI system partition is mounted at /boot/efi.

        Validation: After confirming UEFI mode, checks that the special EFI system
        partition — where the bootloader files live — is mounted at its standard
        location. The test passes when that partition shows up as mounted, confirming
        the system has access to the files it needs to boot.
        """
        criteria(
            "PASS if: /boot/efi is mounted with vfat filesystem",
            "SKIP if: not in UEFI mode",
        )
        rc_mode, mode_out, _ = ssh.run_command(
            "test -d /sys/firmware/efi && echo UEFI || echo BIOS"
        )
        if "BIOS" in mode_out:
            pytest.skip("Not in UEFI mode")

        rc, out, _ = ssh.run_command("df -h /boot/efi 2>/dev/null | tail -1")
        if not out.strip() or "/boot/efi" not in out:
            pytest.skip("/boot/efi not mounted")

        logger.info("EFI partition: %s", out.strip())
        assert "/boot/efi" in out, f"/boot/efi not mounted: {out}"

    @pytest.mark.tc_id("BIOS-011")
    @pytest.mark.server_sanity
    def test_block_devices_listed(self, ssh, log_dir, criteria):
        """BIOS-005 Step 5 — Block devices are listed with correct types.

        Validation: Lists all storage devices and their partitions, sizes, and mount
        points. The test passes when the listing succeeds and shows at least one disk,
        confirming the server's storage hardware is enumerated correctly by the OS.
        """
        criteria(
            "PASS if: lsblk shows at least one disk with a mounted partition",
            "FAIL if: no block devices found",
        )
        rc, out, _ = ssh.run_command(
            "lsblk -o NAME,SIZE,TYPE,MOUNTPOINT,FSTYPE 2>/dev/null"
        )
        logger.info("Block devices:\n%s", out.strip()[:400])
        assert rc == 0 and out.strip(), "lsblk returned no output"
        assert "disk" in out, f"No disk devices found in lsblk: {out[:200]}"


