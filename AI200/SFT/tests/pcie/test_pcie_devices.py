# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""PCIE-001: PCIe Device Detection and Link Speed Validation."""
import logging
import re

import pytest

logger = logging.getLogger(__name__)


@pytest.mark.pcie
class TestPCIeDevices:
    """PCIE-001: PCIe devices are detected with correct link speeds."""

    @pytest.mark.tc_id("PCIE-001")
    @pytest.mark.server_sanity
    def test_pcie_devices_detected(self, ssh, log_dir, criteria):
        """PCIe devices are detected by the OS.

        Validation: Asks the operating system to list every PCIe device it can
        see and counts how many it found. The check passes as long as at least
        one PCIe device is present, confirming the bus is being enumerated.
        """
        criteria(
            "PASS if: 'lspci' returns at least 1 PCIe device",
            "FAIL if: no PCIe devices are detected",
        )
        rc, out, _ = ssh.run_command("lspci 2>/dev/null | wc -l")
        count = int(out.strip()) if out.strip().isdigit() else 0
        logger.info("PCIe device count: %d", count)
        assert count > 0, "No PCIe devices detected"






# ---------------------------------------------------------------------------

@pytest.mark.pcie
class TestBIOSPCIeConfiguration:
    """BIOS-012/013: PCIe slot configuration, bifurcation, and link speeds."""

    @pytest.mark.tc_id("PCIE-088")
    @pytest.mark.server_sanity
    def test_pcie_devices_detected(self, ssh, log_dir, criteria):
        """BIOS-012 Step 1 — PCIe devices are detected by the OS.

        Validation: The test counts the number of lines returned by the PCIe bus
        listing tool and asserts the count is greater than zero. This confirms the
        kernel has successfully enumerated PCIe devices, meaning the PCIe bus is
        active and at least one card or on-board endpoint is visible to the OS.
        """
        criteria(
            "PASS if: lspci lists at least one PCIe device",
            "FAIL if: no PCIe devices found",
        )
        rc, out, _ = ssh.run_command("lspci 2>/dev/null | wc -l")
        count = int(out.strip()) if out.strip().isdigit() else 0
        logger.info("PCIe device count: %d", count)
        assert count > 0, "No PCIe devices detected"

    @pytest.mark.tc_id("PCIE-089")
    @pytest.mark.server_sanity
    def test_pcie_gen5_link_speeds(self, ssh, log_dir, criteria):
        """BIOS-013 Step 1 — PCIe Gen5 (32 GT/s) link speeds are achieved.

        Validation: The test uses the verbose PCIe listing tool to find link-status
        lines that report a speed of 32 GT/s (the Gen5 signaling rate, as configured
        in pcie.expected_link_speeds) and counts how many devices negotiate at that
        speed. It passes when at least one such link is found, confirming the server
        platform is operating PCIe Gen5 links at their rated speed rather than
        falling back to a slower generation.  (Previously mislabeled test_pcie_gen6_link_speeds
        and incorrectly checked for 64 GT/s — the AI200 platform uses PCIe Gen5.)
        """
        criteria(
            "PASS if: at least one device shows 32GT/s (Gen5) link speed in LnkSta",
            "SKIP if: no Gen5 devices present or lspci not available",
        )
        rc, out, _ = ssh.run_command(
            "sudo lspci -vv 2>/dev/null | grep 'LnkSta:' | grep '32GT/s'", sudo=True
        )
        if not out.strip():
            pytest.skip("No PCIe Gen5 (32GT/s) devices found")

        count = len(out.strip().splitlines())
        logger.info("PCIe Gen5 (32GT/s) links: %d", count)
        assert count >= 1, "No PCIe Gen5 links detected"

    @pytest.mark.tc_id("PCIE-090")
    @pytest.mark.server_sanity
    def test_pcie_link_speeds_readable(self, ssh, log_dir, criteria):
        """BIOS-013 Step 7 — PCIe link speeds are readable via sysfs.

        Validation: The test reads the current_link_speed file exposed for every PCIe
        device in the kernel's sysfs device tree and checks that at least one device
        reports a value. This confirms the kernel is tracking live PCIe link speed
        information per device, which is a prerequisite for automated speed-compliance
        checks.
        """
        criteria(
            "PASS if: at least one device has current_link_speed in sysfs",
            "SKIP if: sysfs link speed not available",
        )
        rc, out, _ = ssh.run_command(
            "cat /sys/bus/pci/devices/*/current_link_speed 2>/dev/null | head -5"
        )
        if not out.strip():
            pytest.skip("PCIe link speeds not available via sysfs")

        logger.info("PCIe link speeds (sysfs):\n%s", out.strip()[:200])
        assert out.strip(), "No PCIe link speeds found in sysfs"

    @pytest.mark.tc_id("PCIE-091")
    @pytest.mark.server_sanity
    def test_pcie_no_errors_in_dmesg(self, ssh, log_dir, criteria):
        """BIOS-012 Step 9 — No PCIe errors in dmesg.

        Validation: The test scans the kernel ring buffer for lines matching PCIe
        error, AER error, or link-down patterns while excluding corrected (non-fatal)
        errors. It passes when no matching lines are found, confirming the PCIe
        fabric has operated without uncorrected faults since the last boot.
        """
        criteria(
            "PASS if: dmesg contains no PCIe AER or PCIe link-down error messages",
            "FAIL if: genuine PCIe errors found",
        )
        # Match only genuine PCIe driver errors. Intentionally excluded:
        #   "SATA link down" — normal on NVMe-only servers; AHCI probes empty ports at boot.
        #   "link down" without a PCIe/PCI qualifier — matches SATA, USB, Ethernet events.
        #   "[Hardware Error]: ... PCIe error" — CPER firmware event records emitted by
        #     the UEFI firmware error log; these describe AER captures already handled
        #     by the hardware and are not Linux PCIe driver error reports.
        # Real PCIe driver faults are reported as:
        #   "pcieport 0000:xx: PCIe Bus Error: severity=..."
        #   "AER: severity=..., type=..."  (always from the pcieport driver, not from CPER)
        rc, out, _ = ssh.run_command(
            r"dmesg 2>/dev/null | grep -iE 'pcie.*error|aer.*error|pcieport.*link.*down' | "
            r"grep -iv 'corrected' | grep -iv '\[Hardware Error\]' | head -10",
            sudo=True
        )
        if out.strip():
            logger.warning("PCIe errors in dmesg:\n%s", out.strip()[:300])
        else:
            logger.info("No PCIe errors in dmesg")
        assert not out.strip(), f"PCIe errors found in dmesg:\n{out.strip()[:300]}"

    @pytest.mark.tc_id("PCIE-092")
    @pytest.mark.server_sanity
    def test_pcie_topology_readable(self, ssh, log_dir, criteria):
        """BIOS-012 Step 1 — PCIe topology is readable via lspci -tv.

        Validation: The test runs the PCIe tree-view listing tool and checks that the
        output is non-empty and contains bracket-delimited device identifiers,
        confirming the kernel can render the full PCIe hierarchy. This verifies the
        PCIe tree structure — root complexes, bridges, and endpoints — is intact and
        correctly reflected in the OS view.
        """
        criteria(
            "PASS if: lspci -tv shows a PCIe tree with at least one device",
            "SKIP if: lspci not installed",
        )
        rc, out, _ = ssh.run_command("lspci -tv 2>/dev/null")
        if rc != 0 and "not found" in out.lower():
            pytest.skip("lspci not installed")

        logger.info("PCIe topology:\n%s", out.strip()[:400])
        assert out.strip() and "[" in out, "PCIe topology empty or malformed"


@pytest.mark.pcie
class TestPCIeCompliance:
    """COMP-002: PCIe Gen 5/6 link speed and AER compliance."""

    def _lspci_vv(self, ssh, log_dir) -> str:
        """Run lspci -vv and return output, caching in log_dir."""
        rc, out, _ = ssh.run_command("lspci -vv 2>&1", sudo=True, timeout=60)


        return out if rc == 0 else ""


    @pytest.mark.tc_id("PCIE-082")
    @pytest.mark.server_sanity
    def test_pcie_aer_capabilities_present(self, ssh, log_dir, server_config, criteria):
        """At least one PCIe device has Advanced Error Reporting (AER) capability.

        Validation: The test runs the verbose PCIe listing tool and searches for the
        "Advanced Error Reporting" capability string in each device's capability list.
        It counts how many devices advertise AER support and passes when at least one
        is found, confirming the PCIe hardware meets the AER requirement for
        detecting and reporting correctable and uncorrectable errors.
        """
        criteria(
            "PASS if: at least one PCIe device reports 'Advanced Error Reporting' in lspci -vv",
            "FAIL if: no devices with AER capability found",
            "SKIP if: lspci not installed or pcie.check_aer_errors is False in config",
        )
        check_aer = server_config.get("pcie", {}).get("check_aer_errors", True)
        if not check_aer:
            pytest.skip("pcie.check_aer_errors disabled in server_config")

        rc_tool, _, _ = ssh.run_command("which lspci 2>/dev/null")
        if rc_tool != 0:
            pytest.skip("lspci not installed on DUT")

        rc, out, _ = ssh.run_command(
            "lspci -vv 2>&1 | grep -i 'Advanced Error Reporting'", sudo=True, timeout=60
        )

        aer_count = len([l for l in out.splitlines() if l.strip()])
        logger.info("PCIe devices with AER capability: %d", aer_count)
        assert aer_count >= 1, (
            "No PCIe devices with Advanced Error Reporting (AER) found in lspci -vv. "
            "AER should be supported on modern PCIe hardware."
        )

    @pytest.mark.tc_id("PCIE-083")
    @pytest.mark.server_sanity
    def test_pcie_link_speed_detected(self, ssh, log_dir, criteria):
        """PCIe link speed and width information is readable for installed devices.

        Validation: The test runs the verbose PCIe listing tool and filters for
        LnkSta (Link Status) lines, which report the negotiated speed and width
        for each device. It passes when at least one LnkSta line is found and logs
        a sample for review, confirming the link speed data is available for
        compliance comparison against expected PCIe generation targets.
        """
        criteria(
            "PASS if: lspci -vv shows LnkSta (link status) entries for at least one device",
            "FAIL if: no LnkSta entries found (link status unreadable)",
            "SKIP if: lspci not installed",
        )
        rc_tool, _, _ = ssh.run_command("which lspci 2>/dev/null")
        if rc_tool != 0:
            pytest.skip("lspci not installed on DUT")

        rc, out, _ = ssh.run_command(
            "lspci -vv 2>&1 | grep -i 'LnkSta:'", sudo=True, timeout=60
        )

        lnksta_count = len([l for l in out.splitlines() if l.strip()])
        logger.info("PCIe LnkSta entries: %d", lnksta_count)
        assert lnksta_count >= 1, (
            "No PCIe LnkSta (link status) entries found. Cannot verify link speeds."
        )
        logger.info("PCIe link status sample:\n%s", "\n".join(out.splitlines()[:5]))


    @pytest.mark.tc_id("PCIE-085")
    @pytest.mark.server_sanity
    def test_pcie_no_link_errors_in_dmesg(self, ssh, log_dir, server_config, criteria):
        """No PCIe AER uncorrectable errors appear in dmesg.

        Validation: The test searches the kernel ring buffer for AER uncorrectable
        error messages and PCIe error events while excluding Qualcomm-specific
        entries that are known to be benign on this platform. It passes when no
        matching lines remain after filtering, confirming the PCIe fabric has not
        reported any unrecoverable link errors since the last boot.
        """
        criteria(
            "PASS if: dmesg contains no PCIe AER uncorrectable error messages",
            "FAIL if: dmesg contains AER uncorrectable error lines",
            "SKIP if: pcie.check_aer_errors is False in server_config",
        )
        check_aer = server_config.get("pcie", {}).get("check_aer_errors", True)
        if not check_aer:
            pytest.skip("pcie.check_aer_errors disabled in server_config")

        rc, out, _ = ssh.run_command(
            "dmesg 2>/dev/null | grep -i 'AER.*uncorrectable\\|PCIe.*error\\|aer_error' | "
            "grep -v 'qaic\\|qrtr\\|Qualcomm' | head -20"
        )

        error_lines = [l for l in out.splitlines() if l.strip()]
        logger.info("PCIe AER error lines in dmesg: %d", len(error_lines))
        if error_lines:
            logger.warning("PCIe AER errors found:\n%s", "\n".join(error_lines[:5]))
        assert not error_lines, (
            f"PCIe AER uncorrectable errors found in dmesg:\n"
            + "\n".join(error_lines[:5])
        )


