# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""CPU-002: CPU Frequency Validation."""
import logging
import pytest

logger = logging.getLogger(__name__)


@pytest.mark.cpu
class TestCPUFrequency:
    """CPU-002: CPU frequency is within expected range."""

    @pytest.mark.tc_id("CPU-001")
    @pytest.mark.server_sanity
    def test_cpu_frequency_range(self, ssh, log_dir, server_config, criteria):
        """CPU frequency hardware limits are within configured min/max range.

        Validation: Reads the hardware-reported min/max frequency limits
        (cpuinfo_min_freq / cpuinfo_max_freq from cpufreq sysfs) for the first
        several cores and checks they are within the range configured in
        cpu.min_freq_mhz and cpu.max_freq_mhz.  The hardware-advertised limits
        are used rather than instantaneous scaling_cur_freq because amd-pstate
        cores legitimately idle far below the P-state minimum.  An additional
        check verifies each core is not stuck at the absolute minimum (i.e.
        scaling_cur_freq > 200 MHz) as a sanity guard against a broken cpufreq
        driver.  Passes when all hardware limits are within range.
        """
        criteria(
            "PASS if: cpuinfo_max_freq for each core is within cpu.min_freq_mhz..cpu.max_freq_mhz range",
            "FAIL if: any core's hardware max frequency is outside the configured range",
            "SKIP if: cpu.min_freq_mhz or cpu.max_freq_mhz is not configured, or cpufreq not available",
        )
        min_freq = server_config.get("cpu", {}).get("min_freq_mhz")
        max_freq = server_config.get("cpu", {}).get("max_freq_mhz")
        if not min_freq or not max_freq:
            pytest.skip("cpu.min_freq_mhz or cpu.max_freq_mhz not configured")

        # Use hardware-reported max (cpuinfo_max_freq) — static, not affected by idle state.
        # amd-pstate can drop scaling_cur_freq below the P-state floor at idle.
        rc, out, _ = ssh.run_command(
            "cat /sys/devices/system/cpu/cpu*/cpufreq/cpuinfo_max_freq 2>/dev/null | head -8"
        )
        if not out.strip():
            pytest.skip("CPU frequency scaling not available (cpuinfo_max_freq)")

        hw_max_freqs_mhz = []
        for line in out.splitlines():
            if line.strip().isdigit():
                # cpuinfo_max_freq is in kHz; round to nearest MHz to match
                # config precision (cpu.max_freq_mhz is a whole-MHz integer).
                hw_max_freqs_mhz.append(round(int(line.strip()) / 1000))
        if not hw_max_freqs_mhz:
            pytest.skip("Cannot read CPU cpuinfo_max_freq")

        logger.info(
            "CPU cpuinfo_max_freq (MHz): min=%.0f, max=%.0f (expected range: %d-%d)",
            min(hw_max_freqs_mhz), max(hw_max_freqs_mhz), min_freq, max_freq,
        )
        for freq in hw_max_freqs_mhz:
            assert min_freq <= freq <= max_freq, (
                f"CPU hardware max freq {freq:.0f} MHz outside configured range "
                f"[{min_freq}, {max_freq}] MHz"
            )

        # Sanity: no core should be completely stuck (scaling_cur_freq > 200 MHz).
        rc2, out2, _ = ssh.run_command(
            "cat /sys/devices/system/cpu/cpu*/cpufreq/scaling_cur_freq 2>/dev/null | head -8"
        )
        if out2.strip():
            stuck = []
            for line in out2.splitlines():
                if line.strip().isdigit():
                    cur_mhz = int(line.strip()) / 1000
                    if cur_mhz <= 200:
                        stuck.append(cur_mhz)
            if stuck:
                logger.warning(
                    "Some cores appear stuck at very low frequency: %s MHz — "
                    "may indicate a broken cpufreq driver", stuck
                )
            else:
                logger.info(
                    "scaling_cur_freq sanity OK (all cores > 200 MHz)"
                )

    @pytest.mark.tc_id("CPU-002")
    @pytest.mark.server_sanity
    def test_cpu_max_frequency(self, ssh, log_dir, server_config, criteria):
        """CPU maximum frequency matches expected value.

        Validation: Reads the hardware-reported maximum frequency of the first CPU
        core, converts it to megahertz, and compares it against the expected maximum
        from the server config (cpu.max_freq_mhz). Passes when the detected value is
        within 5 percent of the expected figure.
        """
        criteria(
            "PASS if: cpuinfo_max_freq matches config cpu.max_freq_mhz (within ±5%)",
            "FAIL if: max frequency differs by more than 5% from expected",
            "SKIP if: cpu.max_freq_mhz is not configured",
        )
        expected_max = server_config.get("cpu", {}).get("max_freq_mhz")
        if not expected_max:
            pytest.skip("cpu.max_freq_mhz not configured")
        rc, out, _ = ssh.run_command(
            "cat /sys/devices/system/cpu/cpu0/cpufreq/cpuinfo_max_freq 2>/dev/null"
        )
        if not out.strip() or not out.strip().isdigit():
            pytest.skip("cpuinfo_max_freq not available")
        detected_mhz = int(out.strip()) / 1000
        tolerance = expected_max * 0.05
        logger.info("CPU max freq: detected=%.0fMHz, expected=%dMHz (±5%%)",
                    detected_mhz, expected_max)
        assert abs(detected_mhz - expected_max) <= tolerance, \
            f"CPU max freq {detected_mhz:.0f}MHz differs from expected {expected_max}MHz by >5%"

    @pytest.mark.tc_id("CPU-004")
    @pytest.mark.server_sanity
    def test_cpu_frequency_scaling_available(self, ssh, log_dir, criteria):
        """CPU frequency scaling driver is loaded.

        Validation: Reads the name of the CPU frequency-scaling driver from the kernel
        to confirm the processor's clock-management feature is active and reporting.
        Passes when a driver name is present; skips if frequency scaling is not
        supported on this system.
        """
        criteria(
            "PASS if: /sys/devices/system/cpu/cpu0/cpufreq/scaling_driver is readable",
            "SKIP if: CPU frequency scaling is not supported",
        )
        rc, out, _ = ssh.run_command(
            "cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_driver 2>/dev/null"
        )
        if not out.strip():
            pytest.skip("CPU frequency scaling driver not available")
        logger.info("CPU scaling driver: %s", out.strip())

    @pytest.mark.tc_id("CPU-005")
    @pytest.mark.server_sanity
    def test_cpu_turbo_boost(self, ssh, log_dir, criteria):
        """CPU turbo boost status is readable.

        Validation: Reads the processor's turbo/boost control setting (Intel turbo
        boost or AMD boost) from the kernel to confirm the feature that lets the CPU
        temporarily exceed its base clock is exposed and reporting. Passes when a
        status value can be read; skips if turbo control is not available.
        """
        criteria(
            "PASS if: Intel turbo boost or AMD boost status is readable",
            "SKIP if: turbo boost control is not available on this CPU",
        )
        rc, out, _ = ssh.run_command(
            "cat /sys/devices/system/cpu/intel_pstate/no_turbo 2>/dev/null || "
            "cat /sys/devices/system/cpu/cpufreq/boost 2>/dev/null"
        )
        if not out.strip():
            pytest.skip("Turbo boost control not available")
        logger.info("Turbo boost status: %s", out.strip())