# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""
CPU-PERF-004: CPU Stress Test with Thermal Monitoring
Validate CPU stability under sustained load and monitor thermal characteristics.
"""
import pytest
import time
import logging
from framework.utils import (
    parse_max_temp_celsius, parse_temp_from_ipmitool,
    check_thermal_throttle, make_log_dir
)

logger = logging.getLogger(__name__)
TEST_ID = "CPU-PERF-004"


@pytest.mark.cpu
@pytest.mark.slow
class TestCPUStress:
    """CPU-PERF-004: CPU Stress Test with Thermal Monitoring"""

    @pytest.mark.tc_id("CPU-015")
    @pytest.mark.server_sanity
    def test_baseline_temperature(self, ssh, cpu_config):
        """Record baseline CPU temperature before stress test.

        Validation: Reads the current CPU temperature before any load is applied,
        first via lm-sensors and falling back to the BMC/IPMI sensor list if needed,
        and confirms it is below the configured maximum (cpu.max_temp_celsius,
        default 85C). Passes when the idle temperature is under the limit, guarding
        against starting a stress test on an already-overheating system.
        """
        log_dir = make_log_dir(TEST_ID)
        max_temp = cpu_config.get("max_temp_celsius", 85)

        # Try lm-sensors first
        rc, out, _ = ssh.run_command("sensors 2>/dev/null")
        temp = parse_max_temp_celsius(out) if rc == 0 else None

        # Fallback to ipmitool
        if temp is None:
            rc2, out2, _ = ssh.run_command(
                "ipmitool -I open sensor list 2>/dev/null || "
                "ipmitool sdr list 2>/dev/null",
                sudo=True
            )
            temp = parse_temp_from_ipmitool(out2) if rc2 == 0 else None

        if temp is not None:
            logger.info("Baseline CPU temperature: %.1f°C (max allowed: %d°C)",
                        temp, max_temp)
            assert temp < max_temp, (
                f"Baseline temperature {temp}°C already exceeds limit {max_temp}°C!\n"
                f"Check cooling system before running stress test."
            )
        else:
            logger.warning("Could not read baseline temperature — continuing")

    @pytest.mark.tc_id("CPU-016")
    @pytest.mark.server_sanity
    def test_cpu_stress_stability(self, ssh, cpu_config):
        """
        Run CPU stress test for configured duration.
        Default: 1 minute per iteration (configurable via stress_duration_minutes).
        Full validation: 120 minutes.

        Validation: Launches the stress-ng tool to fully exercise the processor for a
        configured length of time (cpu.stress_duration_minutes, default 1 minute),
        deliberately leaving 16 cores free so the SSH session stays responsive. Passes
        only if stress-ng runs to completion with a success exit code, indicating the
        CPU remained stable under sustained heavy load.
        """
        log_dir = make_log_dir(TEST_ID)
        duration_min = cpu_config.get("stress_duration_minutes", 30)
        duration_sec = duration_min * 60
        vcpus = cpu_config.get("expected_vcpus", 32)
        max_temp = cpu_config.get("max_temp_celsius", 85)

        logger.info("Starting %d-minute CPU stress test on %d CPUs...",
                    duration_min, vcpus)

        # Leave 16 CPUs free for sshd/OS — saturating all CPUs starves the SSH session
        stress_cpus = max(1, vcpus - 16)
        logger.info("Stressing %d of %d CPUs (reserving 16 for sshd/OS)", stress_cpus, vcpus)

        # Resolve stress-ng binary (allow custom path via config)
        stress_bin = cpu_config.get("stress_ng_path", "")
        if not stress_bin:
            rc_w, w_out, _ = ssh.run_command("which stress-ng 2>/dev/null")
            stress_bin = w_out.strip() if rc_w == 0 and w_out.strip() else "stress-ng"

        # Launch stress-ng (all CPU methods, metrics logging)
        stress_cmd = (
            f"{stress_bin} --cpu {stress_cpus} --cpu-method all "
            f"--metrics --timeout {duration_sec}s "
            f"--log-file /tmp/stress-ng-{TEST_ID}.log 2>&1"
        )
        rc, out, err = ssh.run_command(
            stress_cmd, sudo=True,
            timeout=duration_sec + 120  # extra buffer
        )

        assert rc == 0, (
            f"stress-ng exited with code {rc}.\n"
            f"  stdout: {out[:500]}\n  stderr: {err[:500]}\n"
            f"  Check: system stability, hardware errors"
        )
        logger.info("stress-ng completed successfully after %d minutes", duration_min)

    @pytest.mark.tc_id("CPU-017")
    @pytest.mark.server_sanity
    def test_temperature_during_stress(self, ssh, cpu_config):
        """
        Run a short stress burst and verify temperature stays below limit.
        (Separate from the long stability test for faster CI feedback.)
        """
        log_dir = make_log_dir(TEST_ID)
        max_temp = cpu_config.get("max_temp_celsius", 85)
        vcpus = cpu_config.get("expected_vcpus", 32)

        # Reserve 16 CPUs for sshd/OS — same policy as test_cpu_stress_stability
        stress_cpus = max(1, vcpus - 16)
        duration_sec = cpu_config.get("stress_duration_minutes", 1) * 60

        logger.info("Running %ds stress burst for thermal check (%d of %d CPUs)...",
                    duration_sec, stress_cpus, vcpus)
        rc_w, w_out, _ = ssh.run_command("which stress-ng 2>/dev/null")
        stress_bin = w_out.strip() if rc_w == 0 and w_out.strip() else "stress-ng"
        ssh.run_command(
            f"nohup {stress_bin} --cpu {stress_cpus} --timeout {duration_sec}s "
            f"> /tmp/stress_thermal.log 2>&1 &",
            sudo=True, timeout=10
        )

        # Sample temperature every 15 seconds for the stress duration
        sample_count = max(2, duration_sec // 15)
        temps = []
        for i in range(sample_count):
            time.sleep(15)
            rc, out, _ = ssh.run_command("sensors 2>/dev/null")
            t = parse_max_temp_celsius(out) if rc == 0 else None
            if t is not None:
                temps.append(t)
                logger.info("  Sample %d: %.1f°C", i + 1, t)


        if not temps:
            logger.warning("No temperature readings available — skipping thermal check")
            return

        max_observed = max(temps)
        logger.info("Max temperature during stress: %.1f°C (limit: %d°C)",
                    max_observed, max_temp)
        assert max_observed < max_temp, (
            f"Temperature exceeded limit during stress!\n"
            f"  Max observed: {max_observed:.1f}°C\n"
            f"  Limit: {max_temp}°C\n"
            f"  Check cooling system and thermal paste"
        )

    @pytest.mark.tc_id("CPU-018")
    @pytest.mark.server_sanity
    def test_no_thermal_throttling(self, ssh):
        """Verify no thermal throttling events in dmesg after stress test."""
        log_dir = make_log_dir(TEST_ID)
        rc, out, _ = ssh.run_command("dmesg | tail -200")

        throttle_events = check_thermal_throttle(out)
        if throttle_events:
            logger.warning("Thermal throttle events detected:\n%s",
                           "\n".join(throttle_events))
        else:
            logger.info("No thermal throttling events detected post-stress")

        assert not throttle_events, (
            f"Thermal throttling detected in dmesg!\n"
            f"Events:\n" + "\n".join(throttle_events) + "\n"
            f"Check: cooling system, TDP settings in BIOS"
        )

    @pytest.mark.tc_id("CPU-019")
    @pytest.mark.server_sanity
    def test_no_hardware_errors_post_stress(self, ssh):
        """Verify no MCE or uncorrected hardware errors after stress test.

        Validation: Scans the kernel ring buffer for genuine hardware fault
        signatures: real CPU MCE events (mce: prefix), machine check exceptions,
        CPER records with fatal or non-fatal severity, and uncorrected/uncorrectable
        error lines.  CPER records with 'event severity: corrected' are intentionally
        not matched — those are auto-corrected PCIe/RAS events that the hardware
        resolved without any action required ("corrected by h/w and requires no
        further action").  Fails only on evidence of a true uncorrected fault.
        """
        log_dir = make_log_dir(TEST_ID)

        # Severity-aware dmesg scan.  Match genuine fault signals only:
        #   mce:                           — Linux MCE subsystem events (CPU hardware errors)
        #   machine check exception/events — kernel MCE summary messages
        #   event severity: fatal|non-fatal — CPER/APEI records that were NOT auto-corrected
        #   uncorrected error|uncorrectable — generic kernel uncorrected-error reports
        # Intentionally NOT matched:
        #   "[Hardware Error]: event severity: corrected" — CPER records auto-corrected by h/w
        #   "[Hardware Error]: Hardware error from APEI..." — header line of corrected CPER block
        # Kept exclusions:
        #   "in-kernel mce decoding enabled" — informational MCE decoder init message
        #   "unchecked msr access"           — AMD kernel MSR probe, not a HW fault
        rc, dmesg_out, _ = ssh.run_command(
            r"dmesg | grep -iE 'mce:|machine check exception|machine check events logged"
            r"|event severity:.*(fatal|non-fatal)|uncorrected error|uncorrectable error'"
            r" | grep -iv 'in-kernel mce decoding enabled'"
            r" | grep -iv 'unchecked msr access'"
            r" | tail -50",
            sudo=True
        )

        # Check RAS daemon errors
        rc2, ras_out, _ = ssh.run_command(
            "ras-mc-ctl --errors 2>/dev/null || echo 'rasdaemon not available'",
            sudo=True
        )

        # Check journalctl for critical errors
        rc3, journal_out, _ = ssh.run_command(
            "journalctl -b -p err --no-pager | tail -50"
        )

        if dmesg_out.strip():
            bad_lines = [line for line in dmesg_out.splitlines() if line.strip()]
            assert not bad_lines, (
                f"Hardware errors detected in dmesg after stress test:\n"
                + "\n".join(bad_lines[:10])
            )
        logger.info("No hardware errors detected post-stress")

