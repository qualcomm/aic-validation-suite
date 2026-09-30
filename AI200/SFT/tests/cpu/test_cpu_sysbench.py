# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""
CPU-PERF-003: Multi-Core CPU Performance - Sysbench
Measure multi-threaded CPU performance using prime number calculation.
"""
import pytest
import logging
from framework.utils import parse_sysbench_cpu_eps, make_log_dir

logger = logging.getLogger(__name__)
TEST_ID = "CPU-PERF-003"


@pytest.mark.cpu
class TestCPUSysbench:
    """CPU-PERF-003: Multi-Core CPU Performance - Sysbench"""

    @pytest.mark.tc_id("CPU-021")
    @pytest.mark.server_sanity
    def test_sysbench_installed(self, ssh):
        """Verify sysbench is installed on the server.

        Validation: Runs the sysbench version command on the server and checks
        that it exits successfully, confirming the benchmark tool is available
        before any performance tests are attempted.
        """
        rc, out, _ = ssh.run_command("sysbench --version")
        assert rc == 0, (
            "sysbench not found. Run: python setup/install_dependencies.py"
        )
        logger.info("sysbench version: %s", out.strip())

    @pytest.mark.tc_id("CPU-022")
    @pytest.mark.server_sanity
    def test_single_thread_performance(self, ssh, cpu_config):
        """Single-threaded sysbench CPU: must exceed 1000 events/sec.

        Validation: Runs a 30-second single-threaded sysbench prime-number
        workload and extracts the events-per-second score from its output.
        The test passes only if that score meets or exceeds the configured
        minimum (default 1000 events/sec), confirming the CPU delivers
        adequate single-core compute throughput.
        """
        log_dir = make_log_dir(TEST_ID)
        min_eps = cpu_config.get("sysbench_single_thread_min_eps", 1000)
        run_time = cpu_config.get("sysbench_run_time_sec", 30)

        rc, out, err = ssh.run_command(
            f"sysbench cpu --cpu-max-prime=20000 --threads=1 --time={run_time} run",
            timeout=run_time + 90
        )
        assert rc == 0, f"sysbench single-thread failed:\n{err}"

        eps = parse_sysbench_cpu_eps(out)
        assert eps is not None, f"Could not parse events/sec from:\n{out}"

        logger.info("Single-thread: %.2f events/sec (min: %d)", eps, min_eps)
        assert eps >= min_eps, (
            f"Single-thread performance too low.\n"
            f"  Got: {eps:.2f} events/sec\n"
            f"  Minimum: {min_eps} events/sec"
        )




    @pytest.mark.tc_id("CPU-026")
    @pytest.mark.server_sanity
    def test_thread_scaling_sweep(self, ssh, cpu_config):
        """Run sysbench at 1,2,4,8,16,32 threads and log scaling curve.

        Validation: Executes sysbench six times with thread counts of 1, 2, 4,
        8, 16, and 32, recording the events-per-second at each level.  The test
        then verifies that performance increases at each doubling of thread count
        (allowing up to a 20% regression tolerance), confirming that the CPU
        scheduler and cache hierarchy scale correctly with parallelism.
        """
        log_dir = make_log_dir(TEST_ID)
        run_time = cpu_config.get("sysbench_run_time_sec", 30)
        results = []

        for threads in [1, 2, 4, 8, 16, 32]:
            rc, out, _ = ssh.run_command(
                f"sysbench cpu --cpu-max-prime=20000 --threads={threads} --time={run_time} run",
                timeout=run_time + 60
            )
            eps = parse_sysbench_cpu_eps(out) if rc == 0 else None
            results.append((threads, eps))
            logger.info("  %2d threads: %s eps", threads,
                        f"{eps:.0f}" if eps else "FAILED")


        # Verify performance increases with thread count
        valid = [(t, e) for t, e in results if e is not None]
        assert len(valid) >= 4, "Too many thread counts failed"

        # Each doubling of threads should increase performance
        for i in range(1, len(valid)):
            t_prev, e_prev = valid[i - 1]
            t_curr, e_curr = valid[i]
            assert e_curr > e_prev * 0.8, (
                f"Performance did not scale from {t_prev} to {t_curr} threads: "
                f"{e_prev:.0f} -> {e_curr:.0f} eps"
            )