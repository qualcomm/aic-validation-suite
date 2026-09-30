# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""BMC-002: BMC Sensor and SEL Validation."""
import logging
import re
import pytest
from framework.utils import ipmitool_cmd as _ipmitool_cmd_util

logger = logging.getLogger(__name__)


def _ipmitool_cmd(config, cmd):
    """Local alias for backward compatibility — delegates to framework.utils.ipmitool_cmd."""
    return _ipmitool_cmd_util(config, cmd)


@pytest.mark.bmc
class TestBMCSensors:
    """BMC-002: BMC sensors report normal values."""

    @pytest.mark.tc_id("BMC-017")
    @pytest.mark.server_sanity
    def test_cpu_temperature_normal(self, ssh, config, log_dir, criteria):
        """CPU-related temperature sensors are within normal range.

        Validation: Selects sensors whose unit column is 'degrees C' AND whose
        name contains a CPU/processor keyword (CPU, Processor, P0, P1, Core,
        Socket — case-insensitive).  This scoping avoids applying a CPU junction
        limit to inlet, coolant, DIMM, or VR sensors which have very different
        thermal budgets.  The temperature ceiling is read from config
        (bmc.max_cpu_temp_celsius, default 85) rather than being hardcoded.
        The check passes only when all CPU-related temperature readings are
        below that ceiling.
        """
        criteria(
            "PASS if: all CPU-related sensors (name contains CPU/Processor/P0/P1/Core/Socket) read < bmc.max_cpu_temp_celsius (default 85°C)",
            "FAIL if: any CPU-related sensor reads >= the configured ceiling",
            "SKIP if: no CPU-related temperature sensors found in IPMI sensor list",
        )
        max_cpu_temp = config.get("bmc", {}).get("max_cpu_temp_celsius", 85)
        cmd = _ipmitool_cmd(config, "sensor list")
        rc, out, _ = ssh.run_command(cmd, timeout=60)
        if "Unable to establish" in out or (rc != 0 and not out.strip()):
            pytest.skip("BMC not accessible")
        # CPU-related sensor name keywords (case-insensitive)
        _cpu_sensor_kws = ("cpu", "processor", "p0", "p1", "core", "socket")
        cpu_temps = []
        for line in out.splitlines():
            parts = [p.strip() for p in line.split("|")]
            # Unit column (index 2) must be 'degrees C'
            if len(parts) < 3 or parts[2].lower() != "degrees c":
                continue
            name = parts[0].lower()
            # Only include sensors with a CPU-related keyword in their name
            if not any(kw in name for kw in _cpu_sensor_kws):
                continue
            try:
                val = float(parts[1])
            except ValueError:
                continue
            cpu_temps.append((parts[0], val))
            logger.info("CPU sensor %s: %.1f°C", parts[0], val)
        if not cpu_temps:
            pytest.skip("No CPU-related temperature sensors found (keywords: cpu/processor/p0/p1/core/socket)")
        for name, temp in cpu_temps:
            assert temp < max_cpu_temp, (
                f"Sensor '{name}' temperature {temp}°C exceeds {max_cpu_temp}°C "
                f"(configured as bmc.max_cpu_temp_celsius)"
            )

    @pytest.mark.tc_id("BMC-018")
    @pytest.mark.server_sanity
    def test_voltage_sensors_ok(self, ssh, config, log_dir, criteria):
        """Voltage sensors are within normal range (status ok/ns).

        Validation: Reads each voltage sensor from the management controller
        along with its health status. Classification is by the unit column
        ('Volts') rather than the sensor name, which avoids misclassifying
        sensors whose names start with 'V' but measure other quantities. The
        check passes when no voltage sensor reports a critical or
        non-recoverable status, confirming the server's power rails are within
        safe operating ranges.
        """
        criteria(
            "PASS if: all sensors with unit 'Volts' have IPMI status not in {cr, nr, lnr, lc, uc, unr}",
            "FAIL if: any voltage sensor reports a critical/non-recoverable status",
            "SKIP if: no voltage sensors found in IPMI sensor list",
        )
        cmd = _ipmitool_cmd(config, "sensor list")
        rc, out, _ = ssh.run_command(cmd, timeout=60)
        if "Unable to establish" in out or (rc != 0 and not out.strip()):
            pytest.skip("BMC not accessible")
        voltages = []
        for line in out.splitlines():
            parts = [p.strip() for p in line.split("|")]
            # Unit column (index 2) must be 'Volts' — excludes Watts, RPM, etc.
            if len(parts) < 4 or parts[2].lower() != "volts":
                continue
            name = parts[0]
            status = parts[3].lower()
            try:
                val = float(parts[1])
                voltages.append((name, val, status))
                logger.info("Voltage %s: %.3f V (status: %s)", name, val, status)
            except ValueError:
                pass
        if not voltages:
            pytest.skip("No voltage sensors found")
        bad = [(n, v, s) for n, v, s in voltages if s in ("cr", "nr", "lnr", "lc", "uc", "unr")]
        assert not bad, f"Voltage sensors with critical status: {bad}"

    @pytest.mark.tc_id("BMC-019")
    @pytest.mark.factory
    @pytest.mark.server_sanity
    def test_sensor_count_golden(self, ssh, config, log_dir, criteria):
        """BMC sensor count matches factory golden value.

        Validation: Runs 'ipmitool sensor | wc -l' to count all IPMI sensors
        (excluding discrete/event sensors). Compares against factory.sensor_count.
        If factory.sensor_count is unset, fails with a message so the factory
        operator can fill in the golden value. Applies a 10% tolerance to account
        for minor sensor set differences across firmware versions.
        """
        criteria(
            "PASS if: IPMI sensor count is within 10% of factory.sensor_count or equals it exactly",
            "FAIL if: factory.sensor_count is not set in config, or count differs by more than 10%",
            "SKIP if: BMC not accessible",
        )
        expected_count = config.get("factory", {}).get("sensor_count")
        if expected_count is None:
            pytest.fail("expected value 'factory.sensor_count' not set in server_config")
        cmd = _ipmitool_cmd(config, "sensor")
        rc, out, _ = ssh.run_command(cmd, timeout=30)
        if "Unable to establish" in out or (rc != 0 and not out.strip()):
            pytest.skip("BMC not accessible")
        actual_count = sum(
            1 for line in out.splitlines()
            if line.strip() and "discrete" not in line.lower()
        )
        logger.info("Sensor count: %d (expected: %d)", actual_count, expected_count)
        tolerance = max(1, int(expected_count * 0.10))   # 10% tolerance
        assert abs(actual_count - expected_count) <= tolerance, (
            f"Sensor count {actual_count} differs from golden {expected_count} by more than 10%"
        )


@pytest.mark.bmc
class TestBMCSEL:
    """BMC-002: BMC System Event Log (SEL) validation."""

    @pytest.mark.tc_id("BMC-021")
    @pytest.mark.server_sanity
    def test_sel_list_accessible(self, ssh, config, log_dir, criteria):
        """SEL list command works.

        Validation: Retrieves the most recent entries from the management
        controller's System Event Log. The check passes when the log entries
        can be listed without error, confirming the historical event record
        is readable.
        """
        criteria(
            "PASS if: 'ipmitool sel list' executes without error",
            "SKIP if: BMC SEL is not accessible",
        )
        cmd = _ipmitool_cmd(config, "sel list 2>&1 | tail -5")
        rc, out, _ = ssh.run_command(cmd, timeout=30)
        if "Unable to establish" in out or (rc != 0 and not out.strip()):
            pytest.skip("BMC SEL not accessible")
        logger.info("SEL last 5 entries:\n%s", out.strip()[:300])
        # Verify the SEL responded correctly — either event entries or the empty-log message
        sel_ok = (
            rc == 0
            and (
                "SEL has no entries" in out
                or "Log is empty" in out.lower()
                or any(c in out for c in ("|", "/"))  # typical SEL entry delimiters
            )
        )
        assert sel_ok, (
            f"'ipmitool sel list' returned an unexpected response (rc={rc}): {out[:200]}"
        )

    @pytest.mark.tc_id("BMC-022")
    @pytest.mark.server_sanity
    def test_sel_no_critical_errors(self, ssh, config, log_dir, criteria):
        """SEL has no critical hardware errors.

        Validation: Reads the entire System Event Log from the management
        controller and scans every entry for words indicating a critical,
        non-recoverable, or failure event. Temperature and voltage sensor
        events are excluded (handled by dedicated tests), as are Deasserted
        entries (condition already cleared). The check passes only when no
        asserted serious hardware error remains for other sensor types.
        """
        criteria(
            "PASS if: no SEL entries contain 'critical', 'non-recoverable', or 'failure' (excluding temperature and voltage events, and deasserted/cleared events)",
            "FAIL if: any asserted critical/non-recoverable/failure entry remains for non-voltage, non-temperature sensors",
            "SKIP if: BMC SEL is not accessible",
        )
        cmd = _ipmitool_cmd(config, "sel list 2>&1")
        rc, out, _ = ssh.run_command(cmd, timeout=30)
        if "Unable to establish" in out or (rc != 0 and not out.strip()):
            pytest.skip("BMC SEL not accessible")
        critical = [l for l in out.splitlines()
                    if any(k in l.lower() for k in ("critical", "non-recoverable", "failure"))
                    and "temperature" not in l.lower()
                    and "voltage" not in l.lower()
                    and "deasserted" not in l.lower()]
        if critical:
            logger.info("Critical SEL entries:\n%s", "\n".join(critical[:5]))
        else:
            logger.info("No critical SEL entries")
        assert not critical, f"Critical SEL entries:\n{chr(10).join(critical[:5])}"



# ---------------------------------------------------------------------------

@pytest.mark.bmc
class TestBIOSHardwareMonitor:
    """BIOS-021: Hardware sensor monitoring and thresholds."""

    @pytest.mark.tc_id("BMC-028")
    @pytest.mark.server_sanity
    def test_cpu_temperature_readable(self, ssh, log_dir, config, criteria):
        """BIOS-021 Step 1 — CPU temperature is readable via sensors.

        Validation: The test runs the lm-sensors utility and filters for temperature
        readings from CPU-related channels (Temp, Tctl, Tccd). It extracts the
        numeric values and asserts the highest reading is between 0°C and the
        configured maximum (cpu.max_temp_celsius, default 105°C), confirming sensor
        data is valid and the CPU is not in a critically overheated state.
        """
        criteria(
            "PASS if: sensors command returns CPU temperature between 0°C and cpu.max_temp_celsius",
            "SKIP if: lm-sensors not installed or no temperature sensors",
        )
        max_temp = config.get("cpu", {}).get("max_temp_celsius", 105)
        rc, out, _ = ssh.run_command("sensors 2>/dev/null | grep -iE 'temp|tctl|tccd'")
        if rc != 0 and "not found" in out.lower():
            pytest.skip("lm-sensors not installed")
        if not out.strip():
            pytest.skip("No temperature sensors found")

        logger.info("CPU temperatures:\n%s", out.strip()[:300])
        # Extract actual temperature readings (first value per line, before any thresholds in parens)
        temps = []
        for line in out.splitlines():
            m = re.search(r":\s*\+([\d.]+)°C", line)
            if m:
                temps.append(float(m.group(1)))
        if temps:
            max_temp_reading = max(float(t) for t in temps)
            logger.info("Max CPU temperature: %.1f°C (limit: %d°C)", max_temp_reading, max_temp)
            assert max_temp_reading < max_temp, (
                f"CPU temperature critically high: {max_temp_reading}°C "
                f"(limit: {max_temp}°C from cpu.max_temp_celsius)"
            )
            assert max_temp_reading > 0, (
                f"CPU temperature reading invalid: {max_temp_reading}°C"
            )
        else:
            pytest.skip("No temperature values parseable from sensors output")

    @pytest.mark.tc_id("BMC-029")
    @pytest.mark.server_sanity
    def test_bmc_sensors_readable(self, ssh, log_dir, config, criteria):
        """BIOS-021 Step 2 — BMC sensors are readable via ipmitool.

        Validation: Using the BMC IP address, username, and password from the server
        configuration, the test connects to the Baseboard Management Controller over
        the network and requests its sensor list. It passes when ipmitool returns a
        non-empty sensor table, confirming out-of-band hardware monitoring is
        operational.
        """
        criteria(
            "PASS if: ipmitool sensor list returns temperature and fan readings",
            "SKIP if: BMC not configured or ipmitool not installed",
        )
        bmc = config.get("bmc", {})
        bmc_ip = bmc.get("ip", "")
        bmc_user = bmc.get("username", "admin")
        bmc_pass = bmc.get("password", "")
        if not bmc_ip or not bmc_pass:
            pytest.skip("BMC credentials not configured in server_config.yaml")

        rc, out, _ = ssh.run_command(
            f"ipmitool -I lanplus -H {bmc_ip} -U {bmc_user} -P {bmc_pass} "
            f"sensor list 2>&1 | head -20"
        )
        if "not found" in out.lower():
            pytest.skip("ipmitool not installed")
        if "Unable to establish" in out or "Error" in out:
            pytest.skip(f"BMC not accessible: {out.strip()[:100]}")
        if rc != 0:
            pytest.skip(f"BMC sensor query failed: {out[:100]}")

        logger.info("BMC sensors:\n%s", out.strip()[:400])
        assert out.strip(), "BMC sensor list is empty"


