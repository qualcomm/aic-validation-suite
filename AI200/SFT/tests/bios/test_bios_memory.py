# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""BIOS-009 through BIOS-011: ECC Memory, Memory Speed, and NUMA Configuration."""
import logging
import re

import pytest


logger = logging.getLogger(__name__)


@pytest.mark.bios
class TestBIOSECCMemory:
    """BIOS-009: ECC memory configuration and validation."""

    @pytest.mark.tc_id("BIOS-033")
    @pytest.mark.server_sanity
    def test_ecc_memory_type_detected(self, ssh, log_dir, criteria):
        """BIOS-009 Step 1 — Memory type shows ECC via dmidecode.

        Validation: The test runs the dmidecode hardware inventory tool remotely and
        extracts the "Error Correction" field for each memory module. It passes when
        all reported values indicate Multi-bit ECC, confirming that error-correcting
        memory is installed and recognized by the system firmware.
        """
        criteria(
            "PASS if: dmidecode -t memory shows 'Multi-bit ECC' error correction",
            "FAIL if: memory is not ECC",
            "SKIP if: dmidecode not installed",
        )
        rc, out, _ = ssh.run_command(
            "sudo dmidecode -t memory 2>&1 | grep -i 'error correction'", sudo=True
        )
        if rc != 0 and "not found" in out.lower():
            pytest.skip("dmidecode not installed")
        if not out.strip():
            pytest.skip("Error Correction field not found in dmidecode output")

        logger.info("Memory error correction: %s", out.strip()[:200])
        assert "ecc" in out.lower() or "multi-bit" in out.lower(), \
            f"Memory does not appear to be ECC: {out.strip()[:200]}"

    @pytest.mark.tc_id("BIOS-034")
    @pytest.mark.server_sanity
    def test_edac_drivers_loaded(self, ssh, log_dir, criteria):
        """BIOS-009 Step 6 — EDAC drivers are loaded for ECC monitoring.

        Validation: The test queries the list of loaded kernel modules and looks for
        EDAC (Error Detection and Correction) entries such as edac_core or amd64_edac.
        It passes when at least one EDAC module is present, indicating the OS has the
        necessary driver loaded to monitor and report ECC memory errors.
        """
        criteria(
            "PASS if: edac_core or amd64_edac module is loaded",
            "SKIP if: EDAC not supported on this platform",
        )
        rc, out, _ = ssh.run_command("lsmod 2>/dev/null | grep -i edac")
        if not out.strip():
            pytest.skip("EDAC modules not loaded — ECC monitoring may not be available")

        logger.info("EDAC modules:\n%s", out.strip()[:200])
        assert "edac" in out.lower(), f"No EDAC modules found: {out[:100]}"


    @pytest.mark.tc_id("BIOS-036")
    @pytest.mark.server_sanity
    def test_edac_no_uncorrectable_errors(self, ssh, log_dir, criteria):
        """BIOS-009 Step 8 — No uncorrectable ECC errors in EDAC counters.

        Validation: The test reads the ue_count (uncorrectable-error counter) file
        for every EDAC memory controller via the sysfs interface, sums all the values,
        and asserts the total is zero. A non-zero count means the hardware has detected
        at least one unrecoverable memory error, which is a critical sign of memory
        failure.
        """
        criteria(
            "PASS if: all EDAC mc*/ue_count = 0",
            "FAIL if: any uncorrectable errors found",
            "SKIP if: EDAC not available",
        )
        rc, out, _ = ssh.run_command(
            "cat /sys/devices/system/edac/mc/mc*/ue_count 2>/dev/null"
        )
        if rc != 0 or not out.strip():
            pytest.skip("EDAC UE counters not available")

        ue_counts = [int(v) for v in out.strip().splitlines() if v.strip().isdigit()]
        total_ue = sum(ue_counts)
        logger.info("EDAC uncorrectable errors: %d", total_ue)
        assert total_ue == 0, \
            f"Uncorrectable ECC errors detected: {total_ue} — check memory health"


    @pytest.mark.tc_id("BIOS-038")
    @pytest.mark.server_sanity
    def test_memory_total_matches_expected(self, ssh, log_dir, server_config, criteria):
        """BIOS-009 Step 7 — Total installed memory matches expected configuration.

        Validation: The test reads the MemTotal field from the OS memory information
        file and converts it to gigabytes. It then compares that value against the
        minimum memory threshold defined in the server configuration (defaulting to
        16 GB). The test passes when installed RAM meets or exceeds the required
        minimum, confirming the server has the expected amount of memory.
        """
        criteria(
            "PASS if: total RAM >= memory.min_memory_gb (default: 16 GB)",
            "SKIP if: memory info not readable",
        )
        rc, out, _ = ssh.run_command(
            "grep MemTotal /proc/meminfo 2>/dev/null | awk '{print $2}'"
        )
        if not out.strip().isdigit():
            pytest.skip("Cannot read total memory")

        total_gb = int(out.strip()) / (1024 * 1024)
        min_gb = server_config.get("memory", {}).get("min_memory_gb", 16)
        logger.info("Total RAM: %.1f GB (minimum: %d GB)", total_gb, min_gb)
        assert total_gb >= min_gb, \
            f"Total RAM {total_gb:.1f} GB < minimum {min_gb} GB"


@pytest.mark.bios
class TestBIOSMemorySpeed:
    """BIOS-010: Memory speed and timing configuration."""

    @pytest.mark.tc_id("BIOS-039")
    @pytest.mark.server_sanity
    def test_memory_speed_configured(self, ssh, log_dir, server_config, criteria):
        """BIOS-010 Step 1 — Memory is running at configured speed.

        Validation: The test uses dmidecode to read the "Configured Memory Speed"
        field for all memory slots and extracts the MT/s values. It checks that all
        populated DIMMs are running at the same speed and, when an expected speed is
        set in the server configuration, that the actual speed is at least 90% of that
        target. This confirms memory was not down-clocked by a BIOS setting or a
        mixed-DIMM configuration.
        """
        criteria(
            "PASS if: dmidecode shows Configured Memory Speed matches expected",
            "SKIP if: dmidecode not installed",
        )
        rc, out, _ = ssh.run_command(
            "sudo dmidecode -t memory 2>&1 | grep -i 'configured memory speed'",
            sudo=True,
        )
        if rc != 0 and "not found" in out.lower():
            pytest.skip("dmidecode not installed")
        if not out.strip():
            pytest.skip("Configured Memory Speed not found in dmidecode")

        logger.info("Memory configured speeds:\n%s", out.strip()[:300])
        # Extract speeds
        speeds = re.findall(r"Configured Memory Speed:\s*(\d+)\s*MT/s", out)
        if speeds:
            unique_speeds = set(int(s) for s in speeds)
            logger.info("Configured memory speeds: %s MT/s", unique_speeds)
            # All DIMMs should run at same speed
            assert len(unique_speeds) == 1, \
                f"DIMMs running at different speeds: {unique_speeds} MT/s"

            speed = int(speeds[0])
            expected_speed = server_config.get("memory", {}).get("expected_speed_mts", 0)
            if expected_speed:
                assert speed >= expected_speed, \
                    f"Memory speed {speed} MT/s < expected {expected_speed} MT/s"

    @pytest.mark.tc_id("BIOS-040")
    @pytest.mark.server_sanity
    def test_memory_speed_not_throttled(self, ssh, log_dir, criteria):
        """BIOS-010 Step 7 — Memory is not running below its rated speed.

        Validation: The test retrieves both the rated Speed and the Configured Memory
        Speed fields from dmidecode for all DIMMs and logs them for side-by-side
        inspection. The purpose is to confirm that no DIMM is being forced to run
        slower than its rated speed due to a BIOS power-saving setting or population
        rule, though the test logs the data for human review rather than asserting a
        specific numerical threshold.
        """
        criteria(
            "PASS if: Configured Memory Speed >= Speed (rated speed) for all DIMMs",
            "SKIP if: dmidecode not installed",
        )
        rc, out, _ = ssh.run_command(
            "sudo dmidecode -t memory 2>&1 | grep -E 'Speed:|Configured Memory Speed'",
            sudo=True,
        )
        if rc != 0 and "not found" in out.lower():
            pytest.skip("dmidecode not installed")
        if not out.strip():
            pytest.skip("Memory speed info not found")

        logger.info("Memory speed info:\n%s", out.strip()[:400])
        # Parse Speed / Configured Memory Speed pairs and check none are throttled
        import re as _re
        pairs = []
        rated = configured = None
        for line in out.splitlines():
            stripped = line.strip()
            m = _re.match(r"Speed:\s*(\d+)\s*MT/s", stripped)
            if m and "Configured" not in stripped:
                rated = int(m.group(1))
            m2 = _re.match(r"Configured Memory Speed:\s*(\d+)\s*MT/s", stripped)
            if m2:
                configured = int(m2.group(1))
                if rated is not None:
                    pairs.append((rated, configured))
                    rated = None
                    configured = None
        throttled = [(r, c) for r, c in pairs if r > 0 and c > 0 and c < r]
        if pairs:
            for r, c in pairs:
                logger.info("  Rated: %d MT/s  Configured: %d MT/s", r, c)
            assert not throttled, (
                "DIMMs running below rated speed (throttled):\n"
                + "\n".join(f"  Rated {r} MT/s but running at {c} MT/s" for r, c in throttled)
            )

    @pytest.mark.tc_id("BIOS-042")
    @pytest.mark.server_sanity
    def test_memory_type_ddr5(self, ssh, log_dir, criteria):
        """BIOS-010 — Memory type is DDR5.

        Validation: The test reads the memory type field from dmidecode for all
        installed DIMMs and checks whether the reported type is DDR5. It logs a
        confirmation for DDR5 or a warning if only DDR4 is found. This confirms
        that the server is populated with the DDR5 memory generation.
        """
        criteria(
            "PASS if: dmidecode shows DDR5 memory type",
            "SKIP if: dmidecode not installed or memory type not DDR5",
        )
        rc, out, _ = ssh.run_command(
            "sudo dmidecode -t memory 2>&1 | grep -i 'Type:' | grep -v 'Type Detail'",
            sudo=True,
        )
        if rc != 0 and "not found" in out.lower():
            pytest.skip("dmidecode not installed")
        if not out.strip():
            pytest.skip("Memory type not found in dmidecode")

        logger.info("Memory types:\n%s", out.strip()[:200])
        # Check for DDR5 (or at least DDR4 as fallback)
        has_ddr5 = "ddr5" in out.lower()
        has_ddr4 = "ddr4" in out.lower()
        if has_ddr5:
            logger.info("DDR5 memory confirmed")
        elif has_ddr4:
            logger.warning("DDR4 memory detected — expected DDR5 for this platform")
        else:
            logger.warning("Memory type not DDR4 or DDR5: %s", out.strip()[:100])
        assert has_ddr5, (
            f"Expected DDR5 memory but found: {out.strip()[:200]}"
        )
