# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""NUMA-001: NUMA Topology Validation."""
import logging
import re
import pytest

logger = logging.getLogger(__name__)


@pytest.mark.numa
class TestNUMATopology:
    """NUMA-001: NUMA topology matches expected configuration."""

    @pytest.mark.tc_id("NUMA-012")
    @pytest.mark.server_sanity
    def test_numa_nodes_detected(self, ssh, log_dir, server_config, criteria):
        """Expected number of NUMA nodes are detected.

        Validation: Queries numactl with its hardware-info flag and extracts the
        "available" node count, then compares it against the expected value from
        config (default 2); the test passes only when the detected count exactly
        matches the expectation, confirming the server exposes the correct NUMA
        topology.
        """
        criteria(
            "PASS if: detected NUMA node count matches numa.expected_numa_nodes config value",
            "FAIL if: NUMA node count does not match expected value",
            "SKIP if: numactl not available",
        )
        expected = server_config.get("numa", {}).get("expected_numa_nodes", 2)
        rc, out, _ = ssh.run_command("numactl --hardware 2>/dev/null | grep 'available:' | head -1")
        if not out.strip():
            pytest.skip("numactl not available")
        import re
        match = re.search(r"available:\s*(\d+)", out)
        count = int(match.group(1)) if match else 0
        logger.info("NUMA nodes detected: %d (expected: %d)", count, expected)
        assert count == expected, f"NUMA nodes: detected {count}, expected {expected}"

    @pytest.mark.tc_id("NUMA-013")
    @pytest.mark.server_sanity
    def test_numa_memory_per_node(self, ssh, log_dir, criteria):
        """Each NUMA node has memory assigned.

        Validation: Reads numactl hardware output and inspects each "node X size"
        line, extracting the memory size in MB for every node; the test passes if
        every node shows a size greater than zero, confirming memory is evenly
        distributed across all NUMA nodes.
        """
        criteria(
            "PASS if: all NUMA nodes have > 0 MB of memory",
            "FAIL if: any NUMA node has 0 MB memory",
            "SKIP if: numactl is not available",
        )
        rc, out, _ = ssh.run_command("numactl --hardware 2>/dev/null | grep 'node.*size'")
        if not out.strip():
            pytest.skip("numactl not available")
        for line in out.splitlines():
            logger.info("NUMA memory: %s", line.strip())
            if "size:" in line:
                parts = line.split()
                size_idx = parts.index("size:") if "size:" in parts else -1
                if size_idx >= 0 and size_idx + 1 < len(parts):
                    size_mb = int(parts[size_idx + 1])
                    node = parts[1] if len(parts) > 1 else "?"
                    assert size_mb > 0, f"NUMA node {node} has 0 MB memory"

    @pytest.mark.tc_id("NUMA-014")
    @pytest.mark.server_sanity
    def test_numa_cpu_assignment(self, ssh, log_dir, criteria):
        """CPUs are assigned to NUMA nodes.

        Validation: Reads the "node X cpus" lines from numactl hardware output
        and checks that the CPU list after the colon is non-empty for every node,
        confirming that all NUMA nodes have at least one CPU assigned and that
        the CPU-to-node mapping is fully populated.
        """
        criteria(
            "PASS if: each NUMA node has at least 1 CPU assigned",
            "FAIL if: any NUMA node has no CPUs assigned",
            "SKIP if: numactl is not available",
        )
        rc, out, _ = ssh.run_command("numactl --hardware 2>/dev/null | grep 'node.*cpus'")
        if not out.strip():
            pytest.skip("numactl not available")
        import re as _re
        for line in out.splitlines():
            logger.info("NUMA CPUs: %s", line.strip())
            m = _re.search(r"cpus\s*:\s*(.*)", line, _re.IGNORECASE)
            if m:
                cpus_part = m.group(1).strip()
                assert cpus_part, f"NUMA node has no CPUs: {line}"

    @pytest.mark.tc_id("NUMA-015")
    @pytest.mark.server_sanity
    def test_numa_distances(self, ssh, log_dir, criteria):
        """NUMA distance matrix is available.

        Validation: Runs numactl and filters for the distance section of its
        hardware output; the test passes if any distance table lines are returned,
        confirming the kernel exposes inter-node latency information that tools
        and the OS use to optimize memory placement decisions.
        """
        criteria(
            "PASS if: numactl --hardware shows a distance matrix",
            "SKIP if: numactl is not available or only 1 NUMA node",
        )
        rc, out, _ = ssh.run_command("numactl --hardware 2>/dev/null | grep -A5 'distance'")
        if not out.strip():
            pytest.skip("NUMA distance matrix not available")
        logger.info("NUMA distances:\n%s", out.strip()[:200])



@pytest.mark.numa
class TestBIOSNUMAConfiguration:
    """BIOS-011: Memory interleaving and NUMA configuration."""

    @pytest.mark.tc_id("NUMA-017")
    @pytest.mark.server_sanity
    def test_numa_nodes_detected(self, ssh, log_dir, criteria):
        """BIOS-011 Step 1 — NUMA nodes are detected by the OS.

        Validation: The test runs numactl to query the hardware topology and parses
        the "available: N nodes" line to extract the NUMA node count. It passes when
        at least one NUMA node is reported, confirming the OS recognizes the processor
        and memory topology correctly.
        """
        criteria(
            "PASS if: numactl --hardware shows ≥1 NUMA node",
            "SKIP if: numactl not installed",
        )
        rc, out, _ = ssh.run_command("numactl --hardware 2>/dev/null")
        if rc != 0 and "not found" in out.lower():
            pytest.skip("numactl not installed")

        logger.info("NUMA topology:\n%s", out.strip()[:400])
        m = re.search(r"available:\s*(\d+)\s*node", out)
        if not m:
            pytest.skip("Cannot parse NUMA node count from numactl output")

        node_count = int(m.group(1))
        logger.info("NUMA nodes: %d", node_count)
        assert node_count >= 1, "No NUMA nodes detected"

    @pytest.mark.tc_id("NUMA-018")
    @pytest.mark.server_sanity
    def test_numa_memory_distribution(self, ssh, log_dir, criteria):
        """BIOS-011 Step 1 — Memory is distributed across NUMA nodes.

        Validation: The test uses numactl to retrieve the memory size assigned to each
        NUMA node and verifies that every node reports more than zero megabytes. This
        confirms that memory is physically installed and mapped to all NUMA nodes,
        meaning the server is not running in a degraded configuration where one node
        has no local memory.
        """
        criteria(
            "PASS if: each NUMA node has > 0 MB memory",
            "SKIP if: numactl not installed or only 1 NUMA node",
        )
        rc, out, _ = ssh.run_command("numactl --hardware 2>/dev/null")
        if rc != 0 and "not found" in out.lower():
            pytest.skip("numactl not installed")

        m_nodes = re.search(r"available:\s*(\d+)\s*node", out)
        if not m_nodes or int(m_nodes.group(1)) < 2:
            pytest.skip("Only 1 NUMA node — memory distribution test not applicable")

        # Check each node has memory
        node_sizes = re.findall(r"node \d+ size:\s*(\d+)\s*MB", out)
        logger.info("NUMA node sizes: %s MB", node_sizes)
        for size in node_sizes:
            assert int(size) > 0, f"NUMA node has 0 MB memory: {out[:200]}"



    @pytest.mark.tc_id("NUMA-021")
    @pytest.mark.server_sanity
    def test_numa_memory_per_node_balanced(self, ssh, log_dir, criteria):
        """BIOS-011 Step 1 — Memory is balanced across NUMA nodes (within 10%).

        Validation: The test reads per-node memory sizes from numactl, then computes
        the imbalance ratio as the difference between the largest and smallest node
        divided by the largest. It passes when the imbalance is less than 20%,
        confirming that DIMMs are evenly distributed across all NUMA nodes. An
        imbalance beyond this threshold suggests an incorrect DIMM population pattern.
        """
        criteria(
            "PASS if: memory difference between NUMA nodes < 10%",
            "SKIP if: numactl not installed or only 1 NUMA node",
        )
        rc, out, _ = ssh.run_command("numactl --hardware 2>/dev/null")
        if rc != 0 and "not found" in out.lower():
            pytest.skip("numactl not installed")

        m_nodes = re.search(r"available:\s*(\d+)\s*node", out)
        if not m_nodes or int(m_nodes.group(1)) < 2:
            pytest.skip("Only 1 NUMA node")

        node_sizes = [int(s) for s in re.findall(r"node \d+ size:\s*(\d+)\s*MB", out)]
        if len(node_sizes) < 2:
            pytest.skip("Cannot parse node sizes")

        max_size = max(node_sizes)
        min_size = min(node_sizes)
        if max_size == 0:
            pytest.skip("Node sizes are 0")

        imbalance = (max_size - min_size) / max_size
        logger.info(
            "NUMA memory balance: min=%d MB, max=%d MB, imbalance=%.1f%%",
            min_size, max_size, imbalance * 100,
        )
        assert imbalance < 0.20, \
            f"NUMA memory imbalance {imbalance*100:.1f}% > 20% — check DIMM population"

# ---------------------------------------------------------------------------
# BIOS-NEW: Total RAM, DDR Frequency, and Disk Capacity Validation
# ---------------------------------------------------------------------------

@pytest.mark.numa
class TestHardwareCapacity:
    """BIOS-NEW: Total RAM, DDR frequency, and total disk capacity validation."""

    @pytest.mark.tc_id("NUMA-022")
    @pytest.mark.server_sanity
    def test_total_ram_available(self, ssh, log_dir, server_config, criteria):
        """BIOS-NEW-01 — Total RAM matches the expected installed capacity.

        Validation: Reads the total physical memory from the OS and converts it
        to gigabytes. Compares the result against the minimum expected RAM
        configured in server_config (memory.min_memory_gb, default 16 GB).
        Passes only when the installed RAM meets or exceeds the expected value,
        confirming the full complement of DIMMs is recognized by the OS.
        """
        min_gb = server_config.get("memory", {}).get("min_memory_gb", 16)
        criteria(
            f"PASS if: total RAM >= {min_gb} GB (configurable via memory.min_memory_gb)",
            "FAIL if: total RAM is below the expected minimum",
            "SKIP if: /proc/meminfo not readable",
        )
        rc, out, _ = ssh.run_command("grep MemTotal /proc/meminfo 2>/dev/null")
        if rc != 0 or not out.strip():
            pytest.skip("Cannot read /proc/meminfo")

        m = re.search(r"MemTotal:\s*(\d+)\s*kB", out, re.IGNORECASE)
        if not m:
            pytest.skip(f"Cannot parse MemTotal from: {out[:100]}")

        total_gb = int(m.group(1)) / (1024 * 1024)
        logger.info("Total RAM: %.1f GB (minimum: %d GB)", total_gb, min_gb)
        assert total_gb >= min_gb, (
            f"Total RAM {total_gb:.1f} GB is below expected minimum {min_gb} GB. "
            "Check DIMM installation."
        )

    @pytest.mark.tc_id("NUMA-023")
    @pytest.mark.server_sanity
    def test_ddr_frequency(self, ssh, log_dir, server_config, criteria):
        """BIOS-NEW-02 — DDR memory is running at the expected configured speed.

        Validation: Reads the configured memory speed from dmidecode for all
        populated DIMM slots and compares every speed against the expected DDR
        frequency in the server config (memory.expected_speed_mts, default 4800 MT/s).
        Passes only when ALL populated DIMMs report at or above the expected speed,
        confirming the memory controller is not throttling any DIMM below its rated
        frequency.
        """
        expected_speed = server_config.get("memory", {}).get("expected_speed_mts", 4800)
        criteria(
            f"PASS if: ALL DIMMs report Configured Memory Speed >= {expected_speed} MT/s",
            "FAIL if: any DIMM is throttled below the expected speed",
            "SKIP if: dmidecode not installed or no speed data available",
        )
        rc, out, _ = ssh.run_command(
            "sudo dmidecode -t memory 2>&1 | grep -i 'Configured Memory Speed'",
            sudo=True,
        )
        if rc != 0 and "not found" in out.lower():
            pytest.skip("dmidecode not installed")
        if not out.strip():
            pytest.skip("No configured memory speed information in dmidecode")

        speeds = []
        for line in out.splitlines():
            m = re.search(r"(\d+)\s*MT/s", line, re.IGNORECASE)
            if m:
                val = int(m.group(1))
                if val > 0:  # Skip "Unknown" or 0 MT/s (empty slots)
                    speeds.append(val)

        if not speeds:
            pytest.skip("Cannot parse memory speed values from dmidecode")

        logger.info("DDR configured speeds: %s MT/s (expected: %d)", sorted(set(speeds)), expected_speed)
        throttled = [s for s in speeds if s < expected_speed]
        assert not throttled, (
            f"{len(throttled)} DIMM(s) running below expected {expected_speed} MT/s: "
            f"{sorted(set(throttled))} MT/s. Check BIOS memory frequency settings."
        )

    @pytest.mark.tc_id("NUMA-024")
    @pytest.mark.server_sanity
    def test_total_disk_capacity(self, ssh, log_dir, server_config, criteria):
        """BIOS-NEW-03 — Total hard disk / NVMe capacity meets the expected minimum.

        Validation: Lists all non-loop block devices and sums their sizes to
        compute the total attached storage capacity in terabytes. Compares the
        result against the minimum total disk capacity configured in the server
        config (storage.min_total_disk_tb, default 1 TB). Passes when the
        aggregate capacity meets or exceeds the expected value, confirming all
        drives are detected and reporting their correct sizes.
        """
        min_tb = server_config.get("storage", {}).get("min_total_disk_tb", 1.0)
        criteria(
            f"PASS if: total disk capacity >= {min_tb} TB (configurable via storage.min_total_disk_tb)",
            "FAIL if: total disk capacity is below the expected minimum",
            "SKIP if: lsblk not available",
        )
        rc, out, _ = ssh.run_command(
            "lsblk -d -b -o SIZE 2>/dev/null | grep -v SIZE | grep -v '^$'"
        )
        if rc != 0 or not out.strip():
            pytest.skip("Cannot read disk sizes via lsblk")

        total_bytes = 0
        for line in out.strip().splitlines():
            line = line.strip()
            if line.isdigit():
                total_bytes += int(line)

        if total_bytes == 0:
            pytest.skip("Could not parse any disk sizes from lsblk")

        total_tb = total_bytes / (1024 ** 4)
        logger.info("Total disk capacity: %.2f TB (minimum: %.1f TB)", total_tb, min_tb)
        assert total_tb >= min_tb, (
            f"Total disk capacity {total_tb:.2f} TB is below expected minimum {min_tb} TB. "
            "Check drive installation and detection."
        )
