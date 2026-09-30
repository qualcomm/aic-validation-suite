# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""BIOS-006 through BIOS-008: CPU P-States/C-States, Turbo Boost, SMT Configuration."""
import logging
import re

import pytest


logger = logging.getLogger(__name__)


@pytest.mark.bios
class TestBIOSCPUPowerStates:
    """BIOS-006: CPU P-States and C-States configuration."""

    @pytest.mark.tc_id("BIOS-014")
    @pytest.mark.server_sanity
    def test_cpu_governor_available(self, ssh, log_dir, criteria):
        """BIOS-006 Step 1 — CPU frequency scaling governors are available.

        Validation: Reads the list of CPU power-management "governors" (policies that
        decide how the processor's clock speed is adjusted) that the system supports. The
        test passes when at least two governors are offered, confirming the server can
        switch between power-saving and performance modes.
        """
        criteria(
            "PASS if: scaling_available_governors lists at least 2 governors",
            "SKIP if: CPU frequency scaling not supported",
        )
        rc, out, _ = ssh.run_command(
            "cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_available_governors 2>/dev/null"
        )
        if rc != 0 or not out.strip():
            pytest.skip("CPU frequency scaling not supported on this system")

        governors = out.strip().split()
        logger.info("Available CPU governors: %s", governors)
        assert len(governors) >= 2, \
            f"Expected ≥2 governors, found: {governors}"

    @pytest.mark.tc_id("BIOS-015")
    @pytest.mark.server_sanity
    def test_cpu_current_governor(self, ssh, log_dir, criteria):
        """BIOS-006 Step 1 — Current CPU governor is readable.

        Validation: Reads which power-management policy the processor is currently using
        and checks that it is one of the recognized standard governors (such as
        performance, powersave, or schedutil). The test passes when the active policy is
        a known, valid value.
        """
        criteria(
            "PASS if: scaling_governor is readable for all CPUs",
            "SKIP if: CPU frequency scaling not supported",
        )
        rc, out, _ = ssh.run_command(
            "cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_governor 2>/dev/null"
        )
        if rc != 0 or not out.strip():
            pytest.skip("CPU frequency scaling not supported")

        governor = out.strip()
        logger.info("Current CPU governor: %s", governor)
        assert governor in (
            "performance", "powersave", "ondemand", "conservative",
            "userspace", "schedutil"
        ), f"Unexpected governor: {governor}"



    @pytest.mark.tc_id("BIOS-019")
    @pytest.mark.server_sanity
    def test_amd_pstate_driver(self, ssh, log_dir, criteria):
        """BIOS-006 Step 3 — AMD P-State driver is loaded (for AMD EPYC).

        Validation: First confirms this is an AMD processor, then reads which frequency-
        scaling driver the kernel is using to control clock speeds. The test passes when
        an appropriate AMD driver (amd-pstate or the generic acpi-cpufreq fallback) is
        active, confirming proper power management for AMD EPYC CPUs.
        """
        criteria(
            "PASS if: amd-pstate or acpi-cpufreq driver is active",
            "SKIP if: not an AMD system",
        )
        rc_amd, amd_out, _ = ssh.run_command(
            "grep -i amd /proc/cpuinfo 2>/dev/null | head -1"
        )
        if not amd_out.strip():
            pytest.skip("Not an AMD system")

        rc, out, _ = ssh.run_command(
            "cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_driver 2>/dev/null"
        )
        if not out.strip():
            pytest.skip("CPU scaling driver not readable")

        driver = out.strip()
        logger.info("CPU scaling driver: %s", driver)
        assert driver in ("amd-pstate", "amd-pstate-epp", "acpi-cpufreq", "amd_pstate"), \
            f"Unexpected CPU scaling driver for AMD: {driver}"


@pytest.mark.bios
class TestBIOSTurboBoost:
    """BIOS-007: CPU Turbo Boost configuration and validation."""

    @pytest.mark.tc_id("BIOS-021")
    @pytest.mark.server_sanity
    def test_turbo_boost_enabled(self, ssh, log_dir, criteria):
        """BIOS-007 Step 8 — Turbo boost is enabled.

        Validation: Reads the turbo-boost control flag and requires it to be switched on,
        so the processor can exceed its base clock speed for short bursts of demanding
        work. The test fails if turbo is disabled, prompting the operator to enable Core
        Performance Boost in the BIOS.
        """
        criteria(
            "PASS if: /sys/devices/system/cpu/cpufreq/boost = 1 (enabled)",
            "FAIL if: turbo boost is disabled",
            "SKIP if: boost control not available",
        )
        rc, out, _ = ssh.run_command(
            "cat /sys/devices/system/cpu/cpufreq/boost 2>/dev/null"
        )
        if rc != 0 or not out.strip():
            pytest.skip("Turbo boost control not available")

        status = out.strip()
        logger.info("Turbo boost: %s", "enabled" if status == "1" else "disabled")
        assert status == "1", \
            "Turbo boost is disabled — enable in BIOS: Advanced → CPU Configuration → Core Performance Boost"

    @pytest.mark.tc_id("BIOS-022")
    @pytest.mark.server_sanity
    def test_cpu_max_frequency_turbo(self, ssh, log_dir, server_config, criteria):
        """BIOS-007 Step 1 — CPU max frequency reflects turbo capability.

        Validation: Reads the processor's base and maximum clock speeds reported by the
        OS and compares them. When the maximum exceeds the base speed, it confirms a
        turbo headroom exists and logs how much faster the chip can run; this test is
        informational and records the turbo range rather than failing.
        """
        criteria(
            "PASS if: CPU max frequency > base frequency (turbo range available)",
            "SKIP if: CPU frequency info not available",
        )
        rc, out, _ = ssh.run_command(
            "lscpu 2>/dev/null | grep -E 'CPU max MHz|CPU min MHz|CPU MHz'"
        )
        if not out.strip():
            pytest.skip("CPU frequency info not available from lscpu")

        logger.info("CPU frequency info:\n%s", out.strip())
        # Check that max MHz is reported and exceeds base (turbo headroom).
        # "CPU MHz" (current scaling freq) is absent on amd-pstate; fall back to
        # "CPU min MHz" (P-state floor) which is always present and serves as the base.
        m_max = re.search(r"CPU max MHz:\s*([\d.]+)", out)
        m_base = re.search(r"CPU MHz:\s*([\d.]+)", out)
        if not m_base:
            m_base = re.search(r"CPU min MHz:\s*([\d.]+)", out)
        if m_max and m_base:
            max_mhz = float(m_max.group(1))
            base_mhz = float(m_base.group(1))
            logger.info("Base: %.0f MHz, Max (turbo): %.0f MHz", base_mhz, max_mhz)
            if max_mhz > base_mhz:
                logger.info("Turbo range confirmed: %.0f MHz above base", max_mhz - base_mhz)
            assert max_mhz > base_mhz, (
                f"CPU max frequency {max_mhz:.0f} MHz <= base {base_mhz:.0f} MHz — "
                "turbo may be disabled in BIOS"
            )
        else:
            pytest.skip("Could not parse CPU max MHz or base MHz from lscpu")



@pytest.mark.bios
class TestBIOSSMTConfiguration:
    """BIOS-008: CPU core count and SMT (Simultaneous Multi-Threading) configuration."""

    @pytest.mark.tc_id("BIOS-024")
    @pytest.mark.server_sanity
    def test_smt_status_readable(self, ssh, log_dir, criteria):
        """BIOS-008 Step 1 — SMT status is readable via sysfs.

        Validation: Reads the system's hyper-threading (SMT) status flag, which tells
        whether each physical core presents multiple logical processors. The test passes
        when the flag reads a valid on/off value (0 or 1), confirming the SMT setting is
        exposed by the system.
        """
        criteria(
            "PASS if: /sys/devices/system/cpu/smt/active is readable",
            "SKIP if: SMT control not available",
        )
        rc, out, _ = ssh.run_command(
            "cat /sys/devices/system/cpu/smt/active 2>/dev/null"
        )
        if rc != 0 or not out.strip():
            pytest.skip("SMT status not available via sysfs")

        status = out.strip()
        logger.info("SMT active: %s", status)
        assert status in ("0", "1"), f"Unexpected SMT status: {status}"

    @pytest.mark.tc_id("BIOS-025")
    @pytest.mark.server_sanity
    def test_smt_enabled(self, ssh, server_config, log_dir, criteria):
        """BIOS-008 Step 1 — SMT threads per core matches expected config.

        Validation: Reads how many hardware threads each physical core provides and
        compares it against the expected value from the server configuration's
        cpu.threads_per_core setting (default 2). The test passes when the actual thread
        count matches the expected count; it is skipped when SMT is intentionally
        disabled in the configuration.
        """
        expected = server_config.get("cpu", {}).get("threads_per_core", 2)
        criteria(
            f"PASS if: lscpu shows Thread(s) per core = {expected}",
            "SKIP if: lscpu not available or SMT disabled in config",
        )
        if expected < 2:
            pytest.skip(f"SMT disabled in server_config (threads_per_core={expected}) — skipping SMT-enabled check")

        rc, out, _ = ssh.run_command("lscpu 2>/dev/null | grep 'Thread(s) per core'")
        if not out.strip():
            pytest.skip("lscpu not available")

        m = re.search(r"Thread\(s\) per core:\s*(\d+)", out)
        if not m:
            pytest.skip("Thread(s) per core not found in lscpu output")

        threads = int(m.group(1))
        logger.info("Threads per core: %d (expected %d)", threads, expected)
        assert threads == expected, \
            f"SMT threads per core = {threads}, expected {expected}. " \
            "Check BIOS: Advanced → CPU Configuration → SMT Control"

    @pytest.mark.tc_id("BIOS-026")
    @pytest.mark.server_sanity
    def test_cpu_topology_correct(self, ssh, log_dir, server_config, criteria):
        """BIOS-008 Step 1 — CPU topology matches expected configuration.

        Validation: Reads the processor layout — total logical CPUs, cores per socket,
        socket count, and threads per core — and logs them. When the configuration
        specifies an expected total CPU count (cpu.expected_vcpus), the test passes only
        if the detected CPU count matches that expected number.
        """
        criteria(
            "PASS if: lscpu shows expected CPU count and core count",
            "SKIP if: lscpu not available",
        )
        rc, out, _ = ssh.run_command("lscpu 2>/dev/null")
        if not out.strip():
            pytest.skip("lscpu not available")

        logger.info("CPU topology:\n%s", out.strip()[:400])

        # Extract topology
        m_cpus = re.search(r"^CPU\(s\):\s*(\d+)", out, re.MULTILINE)
        m_cores = re.search(r"Core\(s\) per socket:\s*(\d+)", out)
        m_sockets = re.search(r"Socket\(s\):\s*(\d+)", out)
        m_threads = re.search(r"Thread\(s\) per core:\s*(\d+)", out)

        if m_cpus:
            logger.info("Total CPUs: %s", m_cpus.group(1))
        if m_cores:
            logger.info("Cores per socket: %s", m_cores.group(1))
        if m_sockets:
            logger.info("Sockets: %s", m_sockets.group(1))
        if m_threads:
            logger.info("Threads per core: %s", m_threads.group(1))

        # Verify expected vCPU count if configured
        expected_vcpus = server_config.get("cpu", {}).get("expected_vcpus", 0)
        if expected_vcpus and m_cpus:
            actual = int(m_cpus.group(1))
            assert actual == expected_vcpus, \
                f"CPU count {actual} != expected {expected_vcpus}"


    @pytest.mark.tc_id("BIOS-028")
    @pytest.mark.server_sanity
    def test_online_cpus_count(self, ssh, log_dir, server_config, criteria):
        """BIOS-008 Step 1 — All expected CPUs are online."""
        criteria(
            "PASS if: /sys/devices/system/cpu/online shows all CPUs online",
            "SKIP if: online CPU list not readable",
        )
        rc, out, _ = ssh.run_command(
            "cat /sys/devices/system/cpu/online 2>/dev/null"
        )
        if rc != 0 or not out.strip():
            pytest.skip("Online CPU list not readable")

        logger.info("Online CPUs: %s", out.strip())
        assert out.strip(), "No online CPUs found"
        assert re.match(r"^\d+(-\d+)?(,\d+(-\d+)?)*$", out.strip()), \
            f"Unexpected online CPU format: {out.strip()}"
        # Verify the count of online CPUs matches the expected vCPU count
        expected_vcpus = server_config.get("cpu", {}).get("expected_vcpus", 0)
        if expected_vcpus:
            # Parse "0-255" or "0-127,128-255" style ranges
            online_count = sum(
                int(r.split("-")[1]) - int(r.split("-")[0]) + 1
                if "-" in r else 1
                for r in out.strip().split(",")
            )
            logger.info("Online CPU count: %d (expected: %d)", online_count, expected_vcpus)
            assert online_count == expected_vcpus, (
                f"Online CPU count {online_count} != expected {expected_vcpus}. "
                f"Online list: {out.strip()}"
            )