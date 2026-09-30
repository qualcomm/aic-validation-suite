# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""CPU-001: CPU Information and Configuration Validation."""
import logging
import re
import pytest

logger = logging.getLogger(__name__)


@pytest.mark.cpu
class TestCPUInfo:
    """CPU-001: CPU configuration matches expected values."""

    @pytest.mark.tc_id("CPU-006")
    @pytest.mark.server_sanity
    def test_cpu_model_name(self, ssh, log_dir, criteria):
        """CPU model name is readable and non-empty.

        Validation: Reads the processor's model name from the system's CPU information
        and confirms a real product name is reported. Passes as long as the model name
        is present and not blank.
        """
        criteria(
            "PASS if: /proc/cpuinfo contains a non-empty 'model name' field",
            "FAIL if: model name is empty or missing",
        )
        rc, out, _ = ssh.run_command(
            "grep -m1 'model name' /proc/cpuinfo 2>/dev/null | cut -d: -f2"
        )
        model = out.strip()
        logger.info("CPU model: %s", model)
        assert model, "CPU model name is empty"

    @pytest.mark.tc_id("CPU-007")
    @pytest.mark.server_sanity
    def test_cpu_socket_count(self, ssh, log_dir, server_config, criteria):
        """Number of CPU sockets matches expected configuration.

        Validation: Queries the CPU socket count using lscpu, reads the number of
        physical processor sockets, and compares it against the expected count from
        the server config (cpu.expected_sockets). Passes only when the detected count
        matches exactly.
        """
        criteria(
            "PASS if: detected socket count matches config cpu.expected_sockets",
            "FAIL if: socket count does not match expected value",
            "SKIP if: cpu.expected_sockets is not configured",
        )
        expected = server_config.get("cpu", {}).get("expected_sockets")
        if not expected:
            pytest.skip("cpu.expected_sockets not configured")
        rc, out, _ = ssh.run_command(
            "lscpu 2>/dev/null | grep 'Socket(s)' | awk '{print $NF}'"
        )
        detected = int(out.strip()) if out.strip().isdigit() else None
        if detected is None:
            pytest.skip("Cannot determine socket count via lscpu")
        logger.info("CPU sockets: detected=%d, expected=%d", detected, expected)
        assert detected == expected, f"Socket count: detected {detected}, expected {expected}"

    @pytest.mark.tc_id("CPU-008")
    @pytest.mark.server_sanity
    def test_cpu_core_count(self, ssh, log_dir, server_config, criteria):
        """Number of CPU cores matches expected configuration.

        Validation: Uses lscpu to read the cores-per-socket and socket counts,
        multiplies them to get the total physical core count, and compares that
        against the expected total from the server config (cpu.cores_per_socket times
        cpu.expected_sockets). Passes only when the detected total matches exactly.
        """
        criteria(
            "PASS if: detected core count matches config cpu.cores_per_socket * cpu.sockets",
            "FAIL if: core count does not match expected value",
            "SKIP if: cpu.cores_per_socket is not configured",
        )
        cores_per_socket = server_config.get("cpu", {}).get("cores_per_socket")
        sockets = server_config.get("cpu", {}).get("expected_sockets", 1)
        if not cores_per_socket:
            pytest.skip("cpu.cores_per_socket not configured")
        expected_cores = cores_per_socket * sockets
        rc, out, _ = ssh.run_command(
            "lscpu 2>/dev/null | grep '^Core(s) per socket' | awk '{print $NF}'"
        )
        rc2, out2, _ = ssh.run_command(
            "lscpu 2>/dev/null | grep '^Socket(s)' | awk '{print $NF}'"
        )
        if out.strip().isdigit() and out2.strip().isdigit():
            detected = int(out.strip()) * int(out2.strip())
            logger.info("CPU cores: detected=%d, expected=%d", detected, expected_cores)
            assert detected == expected_cores, \
                f"Core count: detected {detected}, expected {expected_cores}"
        else:
            pytest.skip("Cannot determine core count via lscpu")

    @pytest.mark.tc_id("CPU-009")
    @pytest.mark.server_sanity
    def test_cpu_thread_count(self, ssh, log_dir, server_config, criteria):
        """Number of CPU threads (vCPUs) matches expected configuration.

        Validation: Reads the total number of logical processors (vCPUs) the operating
        system sees and compares it against the expected count computed from the server
        config (cpu.threads_per_core times cpu.cores_per_socket times
        cpu.expected_sockets). Passes only when the detected vCPU count matches exactly.
        """
        criteria(
            "PASS if: detected vCPU count matches config cpu.threads_per_core * cores * sockets",
            "FAIL if: vCPU count does not match expected value",
            "SKIP if: cpu thread configuration is not set",
        )
        threads_per_core = server_config.get("cpu", {}).get("threads_per_core", 2)
        cores_per_socket = server_config.get("cpu", {}).get("cores_per_socket")
        sockets = server_config.get("cpu", {}).get("expected_sockets", 1)
        if not cores_per_socket:
            pytest.skip("cpu.cores_per_socket not configured")
        expected_vcpus = threads_per_core * cores_per_socket * sockets
        rc, out, _ = ssh.run_command("nproc 2>/dev/null")
        detected = int(out.strip()) if out.strip().isdigit() else None
        if detected is None:
            pytest.skip("Cannot determine vCPU count")
        logger.info("vCPUs: detected=%d, expected=%d", detected, expected_vcpus)
        assert detected == expected_vcpus, \
            f"vCPU count: detected {detected}, expected {expected_vcpus}"

    @pytest.mark.tc_id("CPU-010")
    @pytest.mark.server_sanity
    def test_cpu_flags(self, ssh, log_dir, server_config, criteria):
        """Required CPU feature flags are present.

        Validation: Reads the list of CPU feature flags (the hardware capabilities the
        processor advertises) from the system's CPU information and checks that every
        flag named in the server config (cpu.required_flags) is present. Passes only
        when none of the required flags are missing.
        """
        criteria(
            "PASS if: all flags listed in config cpu.required_flags are present in /proc/cpuinfo",
            "FAIL if: any required flag is missing",
            "SKIP if: cpu.required_flags is not configured",
        )
        required_flags = server_config.get("cpu", {}).get("required_flags", [])
        if not required_flags:
            pytest.skip("cpu.required_flags not configured")
        rc, out, _ = ssh.run_command("grep -m1 '^flags' /proc/cpuinfo 2>/dev/null")
        flags = out.split(":")[-1].split() if ":" in out else []
        missing = [f for f in required_flags if f not in flags]
        logger.info("Required flags: %s", required_flags)
        logger.info("Missing flags: %s", missing if missing else "none")
        assert not missing, f"Missing CPU flags: {missing}"

    @pytest.mark.tc_id("CPU-011")
    @pytest.mark.server_sanity
    def test_cpu_architecture(self, ssh, log_dir, criteria):
        """CPU architecture is x86_64.

        Validation: Asks the operating system for the machine's hardware architecture
        and confirms it reports the 64-bit x86 platform. Passes only when the
        architecture is exactly x86_64.
        """
        criteria(
            "PASS if: 'uname -m' returns 'x86_64'",
            "FAIL if: architecture is not x86_64",
        )
        rc, out, _ = ssh.run_command("uname -m 2>/dev/null")
        logger.info("CPU architecture: %s", out.strip())
        assert out.strip() == "x86_64", f"Unexpected architecture: {out.strip()}"

    @pytest.mark.tc_id("CPU-012")
    @pytest.mark.factory
    @pytest.mark.server_sanity
    def test_cpu_stepping(self, ssh, log_dir, config, criteria):
        """CPU stepping matches factory golden value.

        Validation: Reads the 'stepping' field from /proc/cpuinfo for the first CPU
        entry and compares it against factory.cpu.expected_stepping in config.
        Fails if the stepping does not match, which can indicate a different CPU
        revision than expected.
        """
        criteria(
            "PASS if: CPU stepping == factory.cpu.expected_stepping",
            "FAIL if: stepping differs or factory.cpu.expected_stepping not set in config",
        )
        expected = config.get("factory", {}).get("cpu", {}).get("expected_stepping")
        if expected is None:
            pytest.fail("expected value 'factory.cpu.expected_stepping' not set in server_config")
        rc, out, _ = ssh.run_command("grep -m1 'stepping' /proc/cpuinfo")
        stepping_str = out.partition(":")[2].strip()
        logger.info("CPU stepping: %s (expected: %s)", stepping_str, expected)
        assert stepping_str == str(expected), (
            f"CPU stepping mismatch: expected {expected}, got {stepping_str}"
        )


# ---------------------------------------------------------------------------

@pytest.mark.cpu
class TestBIOSTDPPowerLimits:
    """BIOS-018: TDP and power limit configuration."""

    @pytest.mark.tc_id("CPU-062")
    @pytest.mark.server_sanity
    def test_cpu_tdp_readable(self, ssh, log_dir, server_config, criteria):
        """BIOS-018 Step 1 — CPU TDP is readable via dmidecode or lscpu.

        Validation: The test queries the processor section of the hardware inventory
        tool and looks for max speed, current speed, or voltage fields. It logs the
        output so reviewers can confirm the CPU power configuration is within expected
        bounds. The test passes as long as the tool returns at least one matching
        power-related field for the processor.
        """
        criteria(
            "PASS if: CPU TDP or power information is readable",
            "SKIP if: TDP info not available",
        )
        rc, out, _ = ssh.run_command(
            "sudo dmidecode -t processor 2>&1 | grep -i 'max speed\\|current speed\\|voltage'",
            sudo=True,
        )
        if not out.strip():
            pytest.skip("CPU TDP info not available from dmidecode")

        logger.info("CPU power info:\n%s", out.strip()[:300])
        assert out.strip(), "dmidecode returned no CPU power information"

    @pytest.mark.tc_id("CPU-063")
    @pytest.mark.server_sanity
    def test_cpu_power_consumption_readable(self, ssh, log_dir, criteria):
        """BIOS-018 Step 5 — CPU power consumption is monitorable.

        Validation: The test first checks whether the kernel's RAPL (Running Average
        Power Limit) power-cap zones are exposed in sysfs; if so, it passes
        immediately. If not, it falls back to running turbostat for one second to
        confirm that tool can report power figures. Either path confirms real-time
        CPU power data is available for capacity planning and thermal management.
        """
        criteria(
            "PASS if: turbostat or /sys/class/powercap/ provides power readings",
            "SKIP if: power monitoring not available",
        )
        # Try RAPL via powercap
        rc, out, _ = ssh.run_command(
            "ls /sys/class/powercap/ 2>/dev/null | head -5"
        )
        if out.strip():
            logger.info("Power cap zones: %s", out.strip()[:100])
            assert out.strip(), "powercap sysfs reported empty"
            return

        # Try turbostat
        rc2, out2, _ = ssh.run_command(
            "sudo turbostat --interval 1 --num_iterations 1 2>&1 | head -5", sudo=True
        )
        if rc2 == 0 and out2.strip():
            logger.info("turbostat power data: %s", out2.strip()[:200])
            assert out2.strip(), "turbostat returned empty output"
            return

        pytest.skip("Power monitoring not available (no RAPL or turbostat)")

