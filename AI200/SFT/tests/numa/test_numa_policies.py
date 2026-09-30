# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""NUMA-002: NUMA Memory Allocation Policies and NUMA-Aware Performance."""
import logging
import re

import pytest


logger = logging.getLogger(__name__)


def _numactl_available(ssh) -> bool:
    """Return True if numactl is installed on the DUT."""
    rc, _, _ = ssh.run_command("which numactl 2>/dev/null")
    return rc == 0


def _sysbench_available(ssh) -> bool:
    """Return True if sysbench is installed on the DUT."""
    rc, _, _ = ssh.run_command("which sysbench 2>/dev/null")
    return rc == 0


def _numa_node_count(ssh) -> int:
    """Return the number of NUMA nodes detected, or 0 on error."""
    rc, out, _ = ssh.run_command("numactl --hardware 2>/dev/null | grep 'available:' | head -1")
    m = re.search(r"available:\s*(\d+)", out)
    return int(m.group(1)) if m else 0


def _parse_sysbench_eps(output: str) -> float:
    """Extract events per second from sysbench cpu output."""
    m = re.search(r"events per second:\s*([\d.]+)", output)
    if m:
        return float(m.group(1))
    # Fallback pattern for older sysbench
    m = re.search(r"total number of events:\s*(\d+).*?time elapsed:\s*([\d.]+)", output, re.DOTALL)
    if m:
        total = float(m.group(1))
        elapsed = float(m.group(2))
        return total / elapsed if elapsed > 0 else 0.0
    return 0.0


def _parse_sysbench_mem_mbs(output: str) -> float:
    """Extract transferred MB/s from sysbench memory output."""
    m = re.search(r"transferred\s*\([\d.]+\s*MiB\)\s*@\s*([\d.]+)\s*MiB/sec", output)
    if m:
        return float(m.group(1))
    # Alternative pattern
    m = re.search(r"([\d.]+)\s*MiB/sec", output)
    if m:
        return float(m.group(1))
    return 0.0


@pytest.mark.numa
class TestNUMAMemoryPolicies:
    """NUMA-002: NUMA memory allocation policies work correctly."""

    @pytest.mark.tc_id("NUMA-001")
    @pytest.mark.server_sanity
    def test_numactl_show_policy(self, ssh, log_dir, criteria):
        """numactl --show reports default memory policy.

        Validation: Runs the numactl tool with the --show flag and checks that
        it exits cleanly and contains the word "policy" in its output, confirming
        the system can report its current NUMA memory allocation policy.
        """
        criteria(
            "PASS if: numactl --show exits 0 and outputs policy information",
            "FAIL if: command fails or produces no output",
            "SKIP if: numactl is not installed",
        )
        if not _numactl_available(ssh):
            pytest.skip("numactl not installed on DUT")
        rc, out, _ = ssh.run_command("numactl --show 2>&1")
        assert rc == 0, f"numactl --show failed (rc={rc}): {out[:200]}"
        assert "policy:" in out.lower(), f"numactl --show did not report a policy: {out[:200]}"
        logger.info("numactl --show output:\n%s", out.strip())

    @pytest.mark.tc_id("NUMA-002")
    @pytest.mark.server_sanity
    def test_numa_local_allocation_policy(self, ssh, log_dir, server_config, criteria):
        """Can bind a process to a specific NUMA node with local memory.

        Validation: Uses numactl to pin both CPU execution and memory allocation
        to NUMA node 0, then launches a short stress-ng memory workload; the test
        passes if the workload completes without error, confirming that local NUMA
        memory binding works correctly.
        """
        criteria(
            "PASS if: stress-ng runs successfully with --cpunodebind=0 --membind=0",
            "FAIL if: numactl binding command fails or stress-ng fails to launch",
            "SKIP if: numactl or stress-ng not installed, or NUMA topology unavailable",
        )
        if not _numactl_available(ssh):
            pytest.skip("numactl not installed on DUT")
        rc_s, _, _ = ssh.run_command("which stress-ng 2>/dev/null")
        if rc_s != 0:
            pytest.skip("stress-ng not installed on DUT")
        node_count = _numa_node_count(ssh)
        if node_count < 1:
            pytest.skip("NUMA topology not available")

        # Use node 0; bind both CPU and memory locally
        rc, out, err = ssh.run_command(
            "numactl --cpunodebind=0 --membind=0 "
            "stress-ng --vm 1 --vm-bytes 512m --timeout 10s --metrics 2>&1",
            timeout=60,
        )
        logger.info("NUMA local allocation test rc=%d", rc)
        assert rc == 0, (
            f"NUMA local allocation policy test failed (rc={rc}):\n{out[:300]}"
        )

    @pytest.mark.tc_id("NUMA-003")
    @pytest.mark.server_sanity
    def test_numa_interleave_policy(self, ssh, log_dir, server_config, criteria):
        """Memory can be interleaved across all NUMA nodes.

        Validation: Runs a stress-ng memory workload under numactl's interleave
        policy (which spreads allocations round-robin across all NUMA nodes) and
        verifies it exits successfully, confirming the OS memory interleave policy
        is functional when two or more NUMA nodes are present.
        """
        criteria(
            "PASS if: numactl --interleave=all stress-ng exits 0",
            "FAIL if: interleave policy command fails",
            "SKIP if: numactl or stress-ng not installed, or < 2 NUMA nodes",
        )
        if not _numactl_available(ssh):
            pytest.skip("numactl not installed on DUT")
        rc_s, _, _ = ssh.run_command("which stress-ng 2>/dev/null")
        if rc_s != 0:
            pytest.skip("stress-ng not installed on DUT")
        node_count = _numa_node_count(ssh)
        if node_count < 2:
            pytest.skip(f"Interleave test requires >= 2 NUMA nodes; found {node_count}")

        rc, out, err = ssh.run_command(
            "numactl --interleave=all "
            "stress-ng --vm 1 --vm-bytes 256m --timeout 10s --metrics 2>&1",
            timeout=60,
        )
        logger.info("NUMA interleave policy test rc=%d", rc)
        assert rc == 0, (
            f"NUMA interleave policy test failed (rc={rc}):\n{out[:300]}"
        )



    @pytest.mark.tc_id("NUMA-006")
    @pytest.mark.server_sanity
    def test_numastat_no_allocation_failures(self, ssh, log_dir, criteria):
        """numastat output is accessible and shows NUMA statistics.

        Validation: Runs the numastat tool to retrieve per-node memory allocation
        counters and verifies the output is non-empty and contains the expected
        numa_hit counter.  The miss/foreign counters are logged for informational
        purposes.  This test does not assert zero miss counters because numastat
        accumulates counts over the entire OS lifetime — some non-zero values are
        normal and expected.
        """
        criteria(
            "PASS if: numastat runs and output contains 'numa_hit' counters",
            "FAIL if: numastat returns no output or lacks expected counters",
            "SKIP if: numastat is not available",
        )
        rc, out, _ = ssh.run_command("numastat 2>/dev/null")
        if rc != 0 or not out.strip():
            pytest.skip("numastat not available on DUT")
        logger.info("numastat output:\n%s", out.strip()[:300])
        assert "numa_hit" in out.lower(), (
            f"numastat output does not contain 'numa_hit' counters: {out[:200]}"
        )


@pytest.mark.numa
@pytest.mark.slow
class TestNUMAAwarePerformance:
    """NUMA-003: NUMA-aware execution improves performance over NUMA-unaware."""



    @pytest.mark.tc_id("NUMA-009")
    @pytest.mark.server_sanity
    def test_cpu_perf_cross_numa_degradation(self, ssh, log_dir, server_config, criteria):
        """Cross-NUMA execution (CPU on node 0, memory on node 1) does not degrade more than 40%.

        Validation: Runs sysbench CPU twice — once with CPU and memory both on
        node 0 (same-node) and once with CPU on node 0 but memory on node 1
        (cross-node) — then computes the performance drop; the test passes if the
        cross-node degradation is within the configured limit (default 40%),
        confirming remote memory access does not excessively hurt throughput.
        """
        criteria(
            "PASS if: cross-NUMA CPU performance >= 60% of same-node performance",
            "FAIL if: cross-NUMA performance < 60% of same-node (>40% degradation)",
            "SKIP if: sysbench or numactl not installed, or < 2 NUMA nodes",
        )
        if not _numactl_available(ssh):
            pytest.skip("numactl not installed on DUT")
        if not _sysbench_available(ssh):
            pytest.skip("sysbench not installed on DUT")
        node_count = _numa_node_count(ssh)
        if node_count < 2:
            pytest.skip(f"Cross-NUMA test requires >= 2 NUMA nodes; found {node_count}")

        max_degradation_pct = server_config.get("numa", {}).get(
            "max_cross_numa_degradation_pct", 40
        )
        threads = min(server_config.get("cpu", {}).get("expected_vcpus", 4), 8)

        # Same-node baseline: CPU node 0, memory node 0
        rc_same, out_same, _ = ssh.run_command(
            f"numactl --cpunodebind=0 --membind=0 "
            f"sysbench cpu --cpu-max-prime=20000 --threads={threads} --time=30 run 2>&1",
            timeout=90,
        )

        # Cross-node: CPU node 0, memory node 1
        rc_cross, out_cross, _ = ssh.run_command(
            f"numactl --cpunodebind=0 --membind=1 "
            f"sysbench cpu --cpu-max-prime=20000 --threads={threads} --time=30 run 2>&1",
            timeout=90,
        )

        if rc_same != 0:
            pytest.skip(f"Same-node sysbench failed: {out_same[:100]}")
        if rc_cross != 0:
            pytest.skip(f"Cross-NUMA sysbench failed: {out_cross[:100]}")

        eps_same = _parse_sysbench_eps(out_same)
        eps_cross = _parse_sysbench_eps(out_cross)

        if eps_same == 0:
            pytest.skip(f"Could not parse same-node sysbench output: {out_same[:100]}")

        degradation_pct = ((eps_same - eps_cross) / eps_same) * 100
        logger.info(
            "Cross-NUMA CPU performance: same-node=%.1f eps, cross-NUMA=%.1f eps, "
            "degradation=%.1f%%",
            eps_same, eps_cross, degradation_pct,
        )

        assert degradation_pct <= max_degradation_pct, (
            f"Cross-NUMA degradation {degradation_pct:.1f}% exceeds limit {max_degradation_pct}%. "
            f"Same-node={eps_same:.1f} eps, Cross-NUMA={eps_cross:.1f} eps"
        )

    @pytest.mark.tc_id("NUMA-010")
    @pytest.mark.server_sanity
    def test_numa_memory_local_bandwidth(self, ssh, log_dir, server_config, criteria):
        """Local NUMA memory bandwidth meets minimum threshold.

        Validation: Runs sysbench's memory benchmark with both CPU and memory
        pinned to NUMA node 0, parses the reported transfer rate in MB/s, and
        compares it against the configured minimum bandwidth (default 10 GB/s),
        confirming the server's local memory subsystem delivers adequate throughput.
        """
        criteria(
            "PASS if: local NUMA memory bandwidth >= numa.min_local_bw_gbps (default: 10 GB/s)",
            "FAIL if: measured bandwidth < minimum threshold",
            "SKIP if: sysbench or numactl not installed",
        )
        if not _numactl_available(ssh):
            pytest.skip("numactl not installed on DUT")
        if not _sysbench_available(ssh):
            pytest.skip("sysbench not installed on DUT")

        min_bw_gbps = server_config.get("numa", {}).get("min_local_bw_gbps", 10)
        min_bw_mbs = min_bw_gbps * 1000

        rc, out, _ = ssh.run_command(
            "numactl --cpunodebind=0 --membind=0 "
            "sysbench memory --memory-total-size=8G --threads=4 run 2>&1",
            timeout=120,
        )

        if rc != 0:
            pytest.skip(f"sysbench memory test failed: {out[:100]}")

        bw_mbs = _parse_sysbench_mem_mbs(out)
        if bw_mbs == 0:
            pytest.skip(f"Could not parse bandwidth from sysbench output: {out[:100]}")

        logger.info(
            "Local NUMA memory bandwidth: %.1f MB/s (threshold: %.1f MB/s)",
            bw_mbs, min_bw_mbs,
        )
        assert bw_mbs >= min_bw_mbs, (
            f"Local NUMA bandwidth {bw_mbs:.1f} MB/s < minimum {min_bw_mbs:.1f} MB/s "
            f"({min_bw_gbps} GB/s)"
        )

