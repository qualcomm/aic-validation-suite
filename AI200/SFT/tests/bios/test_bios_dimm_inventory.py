# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""MEM-002: Per-DIMM Inventory and Speed Validation."""
import logging
import pytest
from framework.utils import parse_dimm_info

logger = logging.getLogger(__name__)


@pytest.mark.bios
@pytest.mark.factory
class TestDIMMInventory:
    """MEM-002: Per-DIMM locator, size, part number, and speed match golden."""

    @pytest.mark.tc_id("BIOS-029")
    @pytest.mark.server_sanity
    def test_dimm_count_exact(self, ssh, log_dir, config, criteria):
        """Populated DIMM slot count matches factory expected count.

        Validation: Runs 'dmidecode -t memory' and counts slots where Size is
        not 'No Module Installed'. Compares against factory.memory.expected_dimm_count.
        Fails if the count does not match exactly.
        """
        criteria(
            "PASS if: populated DIMM count == factory.memory.expected_dimm_count",
            "FAIL if: count differs or factory.memory.expected_dimm_count not set",
            "SKIP if: dmidecode is not available",
        )
        expected_count = config.get("factory", {}).get("memory", {}).get("expected_dimm_count")
        if expected_count is None:
            pytest.fail(
                "expected value 'factory.memory.expected_dimm_count' not set in server_config"
            )
        rc, out, _ = ssh.run_command("dmidecode -t memory 2>/dev/null", sudo=True, timeout=30)
        if rc != 0 or not out.strip():
            pytest.skip("dmidecode not available")
        dimms = parse_dimm_info(out)
        logger.info("Populated DIMM count: %d (expected: %d)", len(dimms), expected_count)
        assert len(dimms) == expected_count, (
            f"DIMM count mismatch: expected {expected_count}, got {len(dimms)}"
        )

    @pytest.mark.tc_id("BIOS-030")
    @pytest.mark.server_sanity
    def test_dimm_part_number_golden(self, ssh, log_dir, config, criteria):
        """All DIMMs have the expected part number (model).

        Validation: Runs 'dmidecode -t memory', parses the Part Number field
        for each populated DIMM, and compares against factory.memory.expected_dimm_part.
        Fails if any DIMM has a different part number.
        """
        criteria(
            "PASS if: all populated DIMMs have Part Number == factory.memory.expected_dimm_part",
            "FAIL if: any DIMM part number differs or config key unset",
            "SKIP if: dmidecode not available",
        )
        expected_part = config.get("factory", {}).get("memory", {}).get("expected_dimm_part")
        if not expected_part:
            pytest.fail(
                "expected value 'factory.memory.expected_dimm_part' not set in server_config"
            )
        rc, out, _ = ssh.run_command("dmidecode -t memory 2>/dev/null", sudo=True, timeout=30)
        if rc != 0 or not out.strip():
            pytest.skip("dmidecode not available")
        dimms = parse_dimm_info(out)
        if not dimms:
            pytest.skip("No populated DIMMs found by dmidecode")
        failures = []
        for d in dimms:
            part = d.get("Part Number", "").strip()
            locator = d.get("Locator", d.get("Bank Locator", "?"))
            logger.info("  %s: Part Number=%s", locator, part)
            if part != expected_part:
                failures.append(f"{locator}: expected '{expected_part}', got '{part}'")
        assert not failures, "DIMM part number mismatch:\n" + "\n".join(failures)

    @pytest.mark.tc_id("BIOS-031")
    @pytest.mark.factory
    @pytest.mark.server_sanity
    def test_dimm_size_golden(self, ssh, log_dir, config, criteria):
        """All DIMMs are the expected size.

        Validation: Parses 'dmidecode -t memory' Size field for each populated
        DIMM and compares against factory.memory.expected_dimm_size_gb (in GB).
        Fails if any DIMM shows a different size, indicating mixed or wrong capacity.
        """
        criteria(
            "PASS if: all populated DIMMs have Size == factory.memory.expected_dimm_size_gb GB",
            "FAIL if: any DIMM size differs or config key unset",
            "SKIP if: dmidecode not available",
        )
        expected_gb = config.get("factory", {}).get("memory", {}).get("expected_dimm_size_gb")
        if expected_gb is None:
            pytest.fail(
                "expected value 'factory.memory.expected_dimm_size_gb' not set in server_config"
            )
        rc, out, _ = ssh.run_command("dmidecode -t memory 2>/dev/null", sudo=True, timeout=30)
        if rc != 0 or not out.strip():
            pytest.skip("dmidecode not available")
        dimms = parse_dimm_info(out)
        if not dimms:
            pytest.skip("No populated DIMMs found")
        failures = []
        for d in dimms:
            size_str = d.get("Size", "").strip()          # e.g. "64 GB" or "65536 MB"
            locator = d.get("Locator", "?")
            # Normalize to GB
            if "GB" in size_str:
                size_gb = int(size_str.split()[0])
            elif "MB" in size_str:
                size_gb = int(size_str.split()[0]) // 1024
            else:
                size_gb = None
            logger.info("  %s: Size=%s (parsed %s GB)", locator, size_str, size_gb)
            if size_gb is not None and size_gb != expected_gb:
                failures.append(
                    f"{locator}: expected {expected_gb} GB, got {size_gb} GB ({size_str})"
                )
        assert not failures, "DIMM size mismatch:\n" + "\n".join(failures)

    @pytest.mark.tc_id("BIOS-032")
    @pytest.mark.factory
    @pytest.mark.server_sanity
    def test_dimm_speed_golden(self, ssh, log_dir, config, criteria):
        """All DIMMs operate at the expected speed.

        Validation: Parses 'dmidecode -t memory' Speed and Configured Memory
        Speed fields for each populated DIMM and compares against
        factory.memory.expected_dimm_speed_mts. Fails if any DIMM's configured
        speed does not match.
        """
        criteria(
            "PASS if: all DIMMs Configured Speed == factory.memory.expected_dimm_speed_mts MT/s",
            "FAIL if: any DIMM speed differs or config key unset",
            "SKIP if: dmidecode not available",
        )
        expected_speed = (
            config.get("factory", {}).get("memory", {}).get("expected_dimm_speed_mts")
        )
        if expected_speed is None:
            pytest.fail(
                "expected value 'factory.memory.expected_dimm_speed_mts' not set in server_config"
            )
        rc, out, _ = ssh.run_command("dmidecode -t memory 2>/dev/null", sudo=True, timeout=30)
        if rc != 0 or not out.strip():
            pytest.skip("dmidecode not available")
        dimms = parse_dimm_info(out)
        if not dimms:
            pytest.skip("No populated DIMMs found")
        failures = []
        for d in dimms:
            # Prefer Configured Memory Speed; fall back to Speed
            speed_str = (
                d.get("Configured Memory Speed")
                or d.get("Configured Clock Speed")
                or d.get("Speed", "")
            ).strip()
            locator = d.get("Locator", "?")
            # Parse "6400 MT/s" → 6400
            speed_val = None
            for part in speed_str.split():
                if part.isdigit():
                    speed_val = int(part)
                    break
            logger.info("  %s: Speed=%s (parsed %s)", locator, speed_str, speed_val)
            if speed_val is not None and speed_val != expected_speed:
                failures.append(
                    f"{locator}: expected {expected_speed} MT/s, "
                    f"got {speed_val} ({speed_str})"
                )
        assert not failures, "DIMM speed mismatch:\n" + "\n".join(failures)
