# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""OS-001: OS Information and Version Validation."""
import logging
import re
import pytest

logger = logging.getLogger(__name__)


@pytest.mark.os
class TestOSInfo:
    """OS-001: OS version and configuration matches expected values."""

    @pytest.mark.tc_id("OS-014")
    @pytest.mark.server_sanity
    def test_ubuntu_version(self, ssh, log_dir, server_config, criteria):
        """Ubuntu version matches expected configuration.

        Validation: Reads the operating system's version number from the system's
        os-release information and compares it to the expected version set in the
        configuration (os.expected_version, defaulting to 24.04). The test passes if the
        detected version matches and fails if it differs.
        """
        criteria(
            "PASS if: /etc/os-release VERSION_ID matches config os.expected_version (default: 24.04)",
            "FAIL if: detected Ubuntu version does not match expected version",
        )
        expected = server_config.get("os", {}).get("expected_version", "24.04")
        rc, out, _ = ssh.run_command(
            "grep 'VERSION_ID' /etc/os-release 2>/dev/null | cut -d= -f2 | tr -d '\"'"
        )
        version = out.strip()
        logger.info("Ubuntu version: %s (expected: %s)", version, expected)
        assert version == expected, f"Ubuntu version {version} != expected {expected}"

    @pytest.mark.tc_id("OS-015")
    @pytest.mark.server_sanity
    def test_kernel_version(self, ssh, log_dir, server_config, criteria):
        """Kernel major version meets minimum requirement.

        Validation: Reads the running Linux kernel version and extracts its major number.
        That number is compared against the minimum required value in the configuration
        (os.expected_kernel_major, defaulting to 5). The test passes if the kernel is at
        least that version and fails if it is older.
        """
        criteria(
            "PASS if: kernel major version >= config os.expected_kernel_major (default: 5)",
            "FAIL if: kernel major version < expected minimum",
        )
        expected_major = server_config.get("os", {}).get("expected_kernel_major", 5)
        rc, out, _ = ssh.run_command("uname -r 2>/dev/null")
        kernel = out.strip()
        logger.info("Kernel version: %s (expected major >= %d)", kernel, expected_major)
        major = int(kernel.split(".")[0]) if kernel and kernel[0].isdigit() else 0
        assert major >= expected_major, \
            f"Kernel major version {major} < expected {expected_major}"

    @pytest.mark.tc_id("OS-016")
    @pytest.mark.server_sanity
    def test_architecture_x86_64(self, ssh, log_dir, criteria):
        """System architecture is x86_64.

        Validation: Asks the system what processor architecture it is running. The test
        passes only if the answer is "x86_64" (standard 64-bit Intel/AMD), and fails for
        any other architecture.
        """
        criteria(
            "PASS if: 'uname -m' returns 'x86_64'",
            "FAIL if: architecture is not x86_64",
        )
        rc, out, _ = ssh.run_command("uname -m 2>/dev/null")
        logger.info("Architecture: %s", out.strip())
        assert out.strip() == "x86_64", f"Unexpected architecture: {out.strip()}"



    @pytest.mark.tc_id("OS-019")
    @pytest.mark.server_sanity
    def test_os_is_ubuntu(self, ssh, log_dir, criteria):
        """Operating system is Ubuntu.

        Validation: Inspects the system's os-release information for the word "Ubuntu".
        The test passes if Ubuntu is identified as the operating system and fails
        otherwise.
        """
        criteria(
            "PASS if: /etc/os-release contains 'Ubuntu'",
            "FAIL if: OS is not Ubuntu",
        )
        rc, out, _ = ssh.run_command("grep -i 'ubuntu' /etc/os-release 2>/dev/null | head -1")
        logger.info("OS: %s", out.strip()[:80])
        assert "ubuntu" in out.lower(), f"OS is not Ubuntu: {out}"






# ---------------------------------------------------------------------------

@pytest.mark.os
class TestBIOSACPIPower:
    """BIOS-017: ACPI power state configuration."""

    @pytest.mark.tc_id("OS-050")
    @pytest.mark.server_sanity
    def test_acpi_tables_present(self, ssh, log_dir, criteria):
        """BIOS-017 Step 1 — ACPI tables are present.

        Validation: The test lists the ACPI table files exposed under the firmware
        sysfs path and checks that the mandatory DSDT (Differentiated System
        Description Table) is among them. The DSDT table defines the power management
        and hardware configuration that the OS depends on, so its presence confirms
        ACPI is fully initialized by the firmware.
        """
        criteria(
            "PASS if: /sys/firmware/acpi/tables/ contains DSDT and other tables",
            "SKIP if: ACPI not supported",
        )
        rc, out, _ = ssh.run_command("ls /sys/firmware/acpi/tables/ 2>/dev/null")
        if not out.strip():
            pytest.skip("ACPI tables not accessible")

        tables = out.split()
        logger.info("ACPI tables: %s", tables[:10])
        assert "DSDT" in tables or "dsdt" in out.lower(), \
            f"DSDT table not found. Tables: {out.strip()[:100]}"

    @pytest.mark.tc_id("OS-051")
    @pytest.mark.server_sanity
    def test_acpi_power_states_available(self, ssh, log_dir, criteria):
        """BIOS-017 Step 1 — ACPI power states are available.

        Validation: The test reads the list of supported system sleep states from the
        kernel's power control interface and verifies that at least one state is
        available. This confirms the ACPI power management layer is operational and
        the OS can transition the system to low-power states when needed.
        """
        criteria(
            "PASS if: /sys/power/state lists available sleep states",
            "SKIP if: power state control not available",
        )
        rc, out, _ = ssh.run_command("cat /sys/power/state 2>/dev/null")
        if not out.strip():
            pytest.skip("Power state control not available")

        states = out.strip().split()
        logger.info("Available power states: %s", states)
        assert len(states) >= 1, "No power states available"

    @pytest.mark.tc_id("OS-052")
    @pytest.mark.server_sanity
    def test_acpi_no_errors_in_dmesg(self, ssh, log_dir, criteria):
        """BIOS-017 Step 9 — No ACPI errors in dmesg.

        Validation: The test searches the kernel ring buffer for genuine ACPI
        firmware/driver errors using the standard Linux ACPI error format
        ("ACPI Error:", "ACPI Exception:", "ACPI BUG:"). Broad patterns like
        'acpi.*error' are intentionally avoided because they match benign lines
        such as CXL capability flag names (e.g. CXLProtocolErrorReporting) and
        expected fallback messages (_OSC evaluation failed, trying _PDC).
        """
        criteria(
            "PASS if: dmesg contains no genuine ACPI Error / Exception / BUG messages",
            "FAIL if: real ACPI firmware or driver errors found in dmesg",
        )
        # Match the standard Linux ACPI error format. This avoids false positives from:
        #   - "_OSC: OS supports [CXLProtocolErrorReporting]"  (feature-flag name)
        #   - "_OSC evaluation for CPUs failed, trying _PDC"   (expected fallback)
        rc, out, _ = ssh.run_command(
            r"dmesg 2>/dev/null | grep -iE 'ACPI (Error|Exception|BUG):' | head -10",
            sudo=True
        )
        if out.strip():
            logger.warning("ACPI errors in dmesg:\n%s", out.strip()[:300])
        else:
            logger.info("No ACPI errors in dmesg")
        assert not out.strip(), f"ACPI errors in dmesg:\n{out.strip()[:400]}"
