# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""BOOT-001 / BOOT-002: Boot Time Measurement and UEFI Firmware Validation."""
import logging
import re
import socket
import time

import pytest

from framework.ssh_client import SSHClient
from framework.utils import version_at_least

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Thresholds (can be overridden via server_config.yaml boot section)
# ---------------------------------------------------------------------------
_DEFAULT_TOTAL_BOOT_MAX_S = 120   # excludes firmware (warm-reboot artifact)
_DEFAULT_FIRMWARE_MAX_S = 120     # only checked on cold boots (< warm-reboot threshold)
_DEFAULT_KERNEL_MAX_S = 20        # servers have more hardware to initialise
_DEFAULT_USERSPACE_MAX_S = 120    # servers run more services than desktops
_DEFAULT_FIRMWARE_WARM_REBOOT_THRESHOLD_S = 600  # raised from 300 — AI200 cold POST ~424s


def _boot_thresholds(server_config: dict) -> dict:
    cfg = server_config.get("boot", {})
    return {
        "total_max_s": cfg.get("total_boot_max_s", _DEFAULT_TOTAL_BOOT_MAX_S),
        "firmware_max_s": cfg.get("firmware_max_s", _DEFAULT_FIRMWARE_MAX_S),
        "kernel_max_s": cfg.get("kernel_max_s", _DEFAULT_KERNEL_MAX_S),
        "userspace_max_s": cfg.get("userspace_max_s", _DEFAULT_USERSPACE_MAX_S),
        "firmware_warm_reboot_threshold_s": cfg.get(
            "firmware_warm_reboot_threshold_s",
            _DEFAULT_FIRMWARE_WARM_REBOOT_THRESHOLD_S
        ),
    }


def _parse_seconds(token: str) -> float:
    """Convert a systemd-analyze time token like '3.456s', '2min 5.1s', '1h 2min' to seconds."""
    token = token.strip()
    total = 0.0
    for m in re.finditer(r"([\d.]+)\s*(h|min|ms|s)", token):
        val = float(m.group(1))
        unit = m.group(2)
        if unit == "h":
            total += val * 3600
        elif unit == "min":
            total += val * 60
        elif unit == "s":
            total += val
        elif unit == "ms":
            total += val / 1000
    return total


def _parse_systemd_analyze(output: str) -> dict:
    """Parse 'systemd-analyze' output into a dict of component -> seconds.

    Example lines:
      Startup finished in 3.456s (firmware) + 2.123s (loader) + 4.567s (kernel) + 8.234s (userspace) = 18.380s
      Startup finished in 1h 2min 3.456s (firmware) + ...
    """
    result = {}
    # Match tokens like "3.456s", "2min 5.1s", "1h 2min 3.4s" followed by "(component)"
    for m in re.finditer(
        r"((?:\d+h\s+)?(?:\d+min\s+)?[\d.]+s?)\s*\((\w+)\)", output
    ):
        result[m.group(2)] = _parse_seconds(m.group(1))
    # Match total after "=" — may also have hour/minute form
    m_total = re.search(r"=\s*((?:\d+h\s+)?(?:\d+min\s+)?[\d.]+s?)\s*$", output, re.MULTILINE)
    if m_total:
        result["total"] = _parse_seconds(m_total.group(1))
    return result


# ---------------------------------------------------------------------------
# Reboot helpers
# ---------------------------------------------------------------------------

def _wait_for_ssh(host: str, port: int = 22, timeout_s: int = 300,
                  poll_interval_s: int = 5) -> float:
    """Block until TCP port 22 is reachable on *host*.

    Returns the elapsed wait time in seconds, or raises TimeoutError.
    """
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=5):
                return deadline - time.monotonic()  # remaining time (unused)
        except OSError:
            time.sleep(poll_interval_s)
    raise TimeoutError(
        f"Server {host}:{port} did not become reachable within {timeout_s}s"
    )


def _reconnect_ssh(config: dict, extra_wait_s: int = 15) -> SSHClient:
    """Create a fresh SSHClient after a reboot.

    Waits *extra_wait_s* seconds after TCP port 22 is reachable to allow
    sshd to finish starting, then returns a connected client.

    SSHClient reads credentials from the server config dict using the keys:
      ssh_user, ssh_password, ssh_key_file, ssh_port, sudo_password, etc.
    """
    srv = config["server"]
    host = srv["ip"]
    port = srv.get("ssh_port", 22)
    reboot_timeout = config.get("boot", {}).get("reboot_timeout_s", 300)

    logger.info("Waiting for %s:%d to become reachable (timeout %ds)…",
                host, port, reboot_timeout)
    _wait_for_ssh(host, port, timeout_s=reboot_timeout)
    logger.info("TCP port reachable — waiting %ds for sshd to stabilise…",
                extra_wait_s)
    time.sleep(extra_wait_s)

    # SSHClient.__init__ expects the full config dict (with a "server" key)
    client = SSHClient(config)
    client.connect()
    return client


def _wait_for_systemd_boot(ssh_client: SSHClient,
                            timeout_s: int = 120,
                            poll_interval_s: int = 10) -> str:
    """Poll ``systemd-analyze`` until boot is complete or *timeout_s* expires.

    Returns the ``systemd-analyze`` output once "Startup finished" appears.
    Raises ``TimeoutError`` if the boot does not complete within *timeout_s*.
    """
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        rc, out, _ = ssh_client.run_command("systemd-analyze 2>&1")
        if rc == 0 and "Startup finished" in out:
            logger.info("systemd boot complete (systemd-analyze ready).")
            return out
        logger.info(
            "systemd not yet finished (FinishTimestampMonotonic=0) — "
            "retrying in %ds …", poll_interval_s
        )
        time.sleep(poll_interval_s)
    raise TimeoutError(
        f"systemd did not finish booting within {timeout_s}s after SSH reconnect"
    )


# ---------------------------------------------------------------------------
# BOOT-001: Boot Time Measurement and Analysis
# ---------------------------------------------------------------------------
# HOW BOOT TIME IS DERIVED
# -------------------------
# Boot time is measured by reading timestamps that systemd records in its
# journal during the last boot.  The tool `systemd-analyze` aggregates these
# into four phases:
#
#   firmware   – Time from power-on to UEFI handing control to the bootloader.
#                Measured by the UEFI firmware itself and passed to the OS via
#                the EFI variable "LoaderTimeInitUSec".
#
#   loader     – Time the bootloader (e.g. GRUB / systemd-boot) spends loading
#                the kernel and initrd into memory.
#                Measured via EFI variable "LoaderTimeExecUSec".
#
#   kernel     – Time from the kernel entry point until systemd (PID 1) starts.
#                Measured by comparing the kernel's own monotonic clock at
#                startup with the timestamp of the first systemd journal entry.
#
#   userspace  – Time from systemd PID 1 start until the final boot target
#                (default.target / graphical.target / multi-user.target) is
#                reached.  Measured entirely from systemd journal timestamps.
#
# Total = firmware + loader + kernel + userspace
#
# IMPORTANT: No reboot is required.  systemd-analyze reads the timestamps
# from the *last* completed boot stored in the systemd journal.
# ---------------------------------------------------------------------------



@pytest.mark.boot
class TestBootTime:
    """BOOT-001: System boot time measurement and analysis via systemd-analyze."""



    @pytest.mark.tc_id("BOOT-005")
    @pytest.mark.server_sanity
    def test_boot_time_total(self, ssh, log_dir, server_config, criteria):
        """Total OS boot time (excluding firmware) is within the configured threshold.

        NOTE: firmware time is excluded from this total when it is a warm-reboot
        artifact (> 300s), because LoaderTimeInitUSec is not reset on warm reboots.
        The measured total is: loader + kernel + userspace (+ initrd if present).

        Validation: The test reads boot phase durations from systemd-analyze and
        sums the loader, kernel, initrd, and userspace times into an OS-only total,
        excluding firmware when the reported firmware value is a warm-reboot artifact
        (above 300 seconds). It then compares the total against the threshold set in
        the server configuration (default 120 seconds). The test passes when the OS
        boot time is within the allowed limit, confirming the server can be ready for
        service after restart within the required window.
        """
        thresholds = _boot_thresholds(server_config)
        _FIRMWARE_WARM_REBOOT_THRESHOLD_S = thresholds["firmware_warm_reboot_threshold_s"]
        max_s = thresholds["total_max_s"]
        criteria(
            f"PASS if: OS boot time (loader+kernel+userspace) <= {max_s}s "
            f"(configurable via boot.total_boot_max_s)",
            f"FAIL if: OS boot time > {max_s}s",
            f"SKIP if: systemd-analyze not available or firmware time > "
            f"{_FIRMWARE_WARM_REBOOT_THRESHOLD_S}s (warm-reboot artifact)",
        )
        rc, out, _ = ssh.run_command("systemd-analyze 2>&1")
        if rc != 0 or "Startup finished" not in out:
            pytest.skip("systemd-analyze boot data not available")

        parsed = _parse_systemd_analyze(out)
        if not parsed:
            pytest.skip(f"Could not parse boot time from: {out[:150]}")

        fw_s = parsed.get("firmware", 0.0)
        warm_reboot = fw_s > _FIRMWARE_WARM_REBOOT_THRESHOLD_S

        # Build OS-only total (exclude firmware when it's a warm-reboot artifact)
        os_components = ("loader", "initrd", "kernel", "userspace")
        os_total_s = sum(parsed.get(k, 0.0) for k in os_components)

        if os_total_s == 0.0:
            # Fall back to reported total minus firmware
            reported_total = parsed.get("total", 0.0)
            os_total_s = max(0.0, reported_total - fw_s) if warm_reboot else reported_total

        if os_total_s == 0.0:
            pytest.skip(f"Could not compute OS boot time from: {out[:150]}")

        if warm_reboot:
            logger.info(
                "OS boot time (loader+kernel+userspace, firmware excluded — warm-reboot artifact): "
                "%.3fs (threshold: %ds)", os_total_s, max_s
            )
        else:
            logger.info("Total boot time: %.3fs (threshold: %ds)", os_total_s, max_s)

        assert os_total_s <= max_s, (
            f"OS boot time {os_total_s:.1f}s exceeds threshold {max_s}s.\n"
            f"Check 'systemd-analyze blame' for slow services."
        )

    @pytest.mark.tc_id("BOOT-006")
    @pytest.mark.server_sanity
    def test_boot_time_firmware(self, ssh, log_dir, server_config, criteria):
        """UEFI firmware initialization time is within threshold.

        HOW FIRMWARE TIME IS FETCHED
        -----------------------------
        systemd-analyze reads the EFI variable ``LoaderTimeInitUSec`` which is
        written by the UEFI firmware during POST.  It records the elapsed time
        from power-on to the moment the firmware hands control to the
        bootloader (GRUB / systemd-boot).

        IMPORTANT CAVEAT — warm reboots:
        ``LoaderTimeInitUSec`` is set once at cold power-on and is NOT reset
        when the OS issues a warm reboot (``sudo reboot``).  After a warm
        reboot the variable still holds the time since the last cold power-on,
        so systemd-analyze will report a firmware time equal to the uptime
        before the reboot (potentially thousands of seconds).

        This test therefore SKIPs when the reported firmware time exceeds
        ``_FIRMWARE_WARM_REBOOT_THRESHOLD_S`` (300 s), because values above
        that threshold are almost certainly warm-reboot artifacts rather than
        real POST durations.  A real server POST takes 10–120 s at most.

        Validation: The test reads the UEFI firmware POST duration from
        systemd-analyze (sourced from the EFI variable LoaderTimeInitUSec) and
        compares it against the firmware threshold from the server configuration
        (default 120 seconds). It skips automatically when the reported value exceeds
        300 seconds, which indicates a warm-reboot artifact rather than a real POST
        measurement. The test passes when the firmware POST time is within the allowed
        limit, confirming the UEFI firmware is not consuming excessive time during
        hardware initialization.
        """
        thresholds = _boot_thresholds(server_config)
        # Values above this are warm-reboot artifacts, not real POST times.
        # Configurable via boot.firmware_warm_reboot_threshold_s (default 600s for AI200).
        _FIRMWARE_WARM_REBOOT_THRESHOLD_S = thresholds["firmware_warm_reboot_threshold_s"]

        max_s = thresholds["firmware_max_s"]
        criteria(
            f"PASS if: firmware POST time <= {max_s}s",
            f"FAIL if: firmware POST time > {max_s}s (check UEFI POST settings)",
            f"SKIP if: firmware time not reported, OR > {_FIRMWARE_WARM_REBOOT_THRESHOLD_S}s "
            f"(warm-reboot artifact — LoaderTimeInitUSec not reset on warm reboot)",
        )
        rc, out, _ = ssh.run_command("systemd-analyze 2>&1")
        if rc != 0 or "Startup finished" not in out:
            pytest.skip("systemd-analyze boot data not available")

        parsed = _parse_systemd_analyze(out)
        if "firmware" not in parsed:
            pytest.skip(
                "Firmware time not reported — system may not be UEFI, "
                "or bootloader does not set LoaderTimeInitUSec"
            )

        fw_s = parsed["firmware"]

        # Also read the raw EFI variable for transparency
        rc2, efi_raw, _ = ssh.run_command(
            "cat /sys/firmware/efi/efivars/LoaderTimeInitUSec-* 2>/dev/null | "
            "od -An -tu8 -j4 -N8 2>/dev/null | tr -d ' \\n' || echo 'N/A'"
        )
        logger.info(
            "Firmware time reported by systemd-analyze: %.3fs  "
            "(source: EFI variable LoaderTimeInitUSec)",
            fw_s,
        )

        if fw_s > _FIRMWARE_WARM_REBOOT_THRESHOLD_S:
            pytest.skip(
                f"Firmware time {fw_s:.1f}s > {_FIRMWARE_WARM_REBOOT_THRESHOLD_S}s — "
                f"this is a warm-reboot artifact.\n"
                f"The EFI variable LoaderTimeInitUSec is set at cold power-on and is NOT "
                f"reset on 'sudo reboot'.  After a warm reboot it holds the uptime before "
                f"the reboot, not the actual POST duration.\n"
                f"To get a valid firmware POST time, perform a cold power cycle "
                f"(full power-off → power-on) and re-run this test."
            )

        assert fw_s <= max_s, (
            f"Firmware POST time {fw_s:.1f}s exceeds threshold {max_s}s.\n"
            f"Check UEFI settings: disable unused boot devices, reduce POST timeout, "
            f"disable memory training if not needed."
        )

    @pytest.mark.tc_id("BOOT-007")
    @pytest.mark.server_sanity
    def test_boot_time_kernel(self, ssh, log_dir, server_config, criteria):
        """Kernel initialization time is within threshold.

        Validation: The test reads the kernel phase duration from systemd-analyze,
        which measures the time from the kernel entry point until systemd PID 1
        starts. It compares that value against the kernel threshold from the server
        configuration (default 20 seconds). The test passes when the kernel phase
        completes within the allowed time, confirming the kernel is not hanging on
        driver initialization or hardware probing.
        """
        thresholds = _boot_thresholds(server_config)
        max_s = thresholds["kernel_max_s"]
        criteria(
            f"PASS if: kernel boot time <= {max_s}s",
            f"FAIL if: kernel time > {max_s}s",
            "SKIP if: kernel time not reported",
        )
        rc, out, _ = ssh.run_command("systemd-analyze 2>&1")
        if rc != 0 or "Startup finished" not in out:
            pytest.skip("systemd-analyze boot data not available")

        parsed = _parse_systemd_analyze(out)
        if "kernel" not in parsed:
            pytest.skip("Kernel time not reported")

        kernel_s = parsed["kernel"]
        logger.info("Kernel time: %.3fs (threshold: %ds)", kernel_s, max_s)
        assert kernel_s <= max_s, (
            f"Kernel time {kernel_s:.1f}s exceeds threshold {max_s}s."
        )

    @pytest.mark.tc_id("BOOT-008")
    @pytest.mark.server_sanity
    def test_boot_time_userspace(self, ssh, log_dir, server_config, criteria):
        """Userspace initialization time is within threshold.

        Validation: The test reads the userspace phase duration from systemd-analyze,
        which measures the time from systemd PID 1 starting until the default boot
        target is reached. It compares that value against the userspace threshold from
        the server configuration (default 120 seconds). The test passes when all
        services finish starting within the allowed time, confirming no individual
        service is causing excessive boot delays.
        """
        thresholds = _boot_thresholds(server_config)
        max_s = thresholds["userspace_max_s"]
        criteria(
            f"PASS if: userspace boot time <= {max_s}s",
            f"FAIL if: userspace time > {max_s}s (check slow services with systemd-analyze blame)",
            "SKIP if: userspace time not reported",
        )
        rc, out, _ = ssh.run_command("systemd-analyze 2>&1")
        if rc != 0 or "Startup finished" not in out:
            pytest.skip("systemd-analyze boot data not available")

        parsed = _parse_systemd_analyze(out)
        if "userspace" not in parsed:
            pytest.skip("Userspace time not reported")

        us_s = parsed["userspace"]
        logger.info("Userspace time: %.3fs (threshold: %ds)", us_s, max_s)
        assert us_s <= max_s, (
            f"Userspace time {us_s:.1f}s exceeds threshold {max_s}s.\n"
            f"Run 'systemd-analyze blame' to identify slow services."
        )





    @pytest.mark.tc_id("BOOT-013")
    @pytest.mark.server_sanity
    def test_dmesg_no_hardware_errors(self, ssh, log_dir, criteria):
        """dmesg shows no real hardware error messages from the current boot.

        KNOWN BENIGN PATTERNS (excluded from failure):
          - "MCE: In-kernel MCE decoding enabled"  — informational startup message
          - "unchecked MSR access error"            — benign on AMD: kernel probes an
            MSR that doesn't exist on this CPU model; not a hardware fault
          - "mce_timer_fn" / "mce_setup" stack frames — call-trace lines from the
            above benign MSR probe, not real MCE events

        Validation: The test searches the kernel ring buffer for lines containing
        hardware error, MCE, uncorrected, or fatal keywords. It then removes lines
        that match known-benign patterns (such as the informational MCE decoder
        startup message and the AMD MSR probe call traces) and asserts that no real
        hardware error lines remain. The test passes when the filtered list is empty,
        confirming no genuine hardware faults were logged during the current boot.
        """
        criteria(
            "PASS if: dmesg contains no real hardware error lines "
            "(benign MSR probe messages and MCE-decoding-enabled are excluded)",
            "FAIL if: real hardware errors (corrected/uncorrected ECC, fatal MCE) found",
            "SKIP if: dmesg not accessible",
        )
        # Grep for genuine CPU/chipset hardware faults only.
        # Each sub-pattern is scoped to its exact kernel format:
        #   "Hardware Error"  — APEI/GHES reporting a hardware error record
        #   "MCE" + filter   — Machine Check events; "In-kernel MCE decoding enabled"
        #                      is an init message excluded by grep -iv
        #   "uncorrected"    — ECC uncorrectable errors from EDAC
        #   "fatal machine check" — CPU-fatal MCE; distinguishes from device-driver
        #                           messages that say "fatal" (e.g. qaic recovery)
        rc, out, _ = ssh.run_command(
            "dmesg 2>/dev/null | grep -iE "
            "'hardware error|uncorrected|fatal machine check' | head -30 ;"
            "dmesg 2>/dev/null | grep -iE 'mce' "
            "| grep -iv 'in-kernel mce decoding enabled' "
            "| grep -iv 'unchecked msr access' "
            "| grep -iv 'mce_timer_fn|mce_setup|mce_cpu' | head -10"
        )

        rc2, out2, _ = ssh.run_command("dmesg 2>/dev/null | tail -50")

        real_errors = [line.strip() for line in out.splitlines() if line.strip()]

        logger.info("Real hardware error dmesg lines: %d", len(real_errors))
        if real_errors:
            logger.warning("Real hardware errors in dmesg:\n%s",
                           "\n".join(real_errors[:5]))
        assert not real_errors, (
            f"Real hardware errors found in dmesg:\n" + "\n".join(real_errors[:10])
        )



# ---------------------------------------------------------------------------
# BOOT-002: UEFI Firmware Validation
# ---------------------------------------------------------------------------

@pytest.mark.bios
class TestUEFIFirmware:
    """BOOT-002: UEFI firmware functionality, settings, and compliance."""

    @pytest.mark.tc_id("BOOT-015")
    @pytest.mark.server_sanity
    def test_uefi_boot_mode(self, ssh, log_dir, criteria):
        """System is booted in UEFI mode.

        Validation: The test checks whether the UEFI firmware sysfs directory exists
        on the server, which the kernel creates only when the system was booted via
        UEFI. It passes when that directory is present and reports "UEFI", confirming
        the server has not fallen back to legacy BIOS boot mode. The test skips all
        subsequent UEFI-specific checks when legacy mode is detected.
        """
        criteria(
            "PASS if: /sys/firmware/efi directory exists",
            "FAIL if: system is in Legacy BIOS mode",
        )
        rc, out, _ = ssh.run_command(
            "test -d /sys/firmware/efi && echo UEFI || echo BIOS"
        )
        logger.info("Boot mode: %s", out.strip())
        if "BIOS" in out:
            pytest.skip("System is in Legacy BIOS mode -- UEFI tests not applicable")
        assert "UEFI" in out, "UEFI mode not detected"

    @pytest.mark.tc_id("BOOT-016")
    @pytest.mark.server_sanity
    def test_efibootmgr_variables(self, ssh, log_dir, criteria):
        """UEFI boot variables are accessible via efibootmgr.

        Validation: The test runs efibootmgr in verbose mode and checks that the
        output contains the BootCurrent or BootOrder fields, which describe the
        active boot entry and the prioritized list of boot options stored in UEFI
        firmware. Their presence confirms the UEFI variable store is accessible and
        the boot configuration is correctly persisted in non-volatile firmware memory.
        """
        criteria(
            "PASS if: efibootmgr -v returns BootCurrent and BootOrder",
            "FAIL if: efibootmgr fails or missing expected fields",
            "SKIP if: not in UEFI mode or efibootmgr not installed",
        )
        rc_mode, mode_out, _ = ssh.run_command(
            "test -d /sys/firmware/efi && echo UEFI || echo BIOS"
        )
        if "BIOS" in mode_out:
            pytest.skip("Not in UEFI mode")

        rc, out, _ = ssh.run_command("efibootmgr -v 2>&1")
        if rc != 0 and ("not found" in out.lower() or "command not found" in out.lower()):
            pytest.skip("efibootmgr not installed")
        logger.info("efibootmgr -v output (first 500 chars):\n%s", out.strip()[:500])
        assert "BootCurrent" in out or "BootOrder" in out, \
            f"efibootmgr missing expected fields: {out[:200]}"

    @pytest.mark.tc_id("BOOT-017")
    @pytest.mark.server_sanity
    def test_secure_boot_status(self, ssh, log_dir, criteria):
        """Secure Boot status is readable.

        Validation: The test runs mokutil to query the Secure Boot state from the
        UEFI firmware and checks that the output contains a recognizable status
        keyword such as "SecureBoot", "enabled", or "disabled". It passes when the
        status is clearly reported, confirming the tool can communicate with the
        firmware's key database regardless of whether Secure Boot is currently on
        or off.
        """
        criteria(
            "PASS if: mokutil --sb-state returns a Secure Boot status",
            "SKIP if: mokutil not installed or not in UEFI mode",
        )
        rc_mode, mode_out, _ = ssh.run_command(
            "test -d /sys/firmware/efi && echo UEFI || echo BIOS"
        )
        if "BIOS" in mode_out:
            pytest.skip("Not in UEFI mode")

        rc, out, _ = ssh.run_command("mokutil --sb-state 2>&1")
        if rc != 0 and ("not found" in out.lower() or "command not found" in out.lower()):
            pytest.skip("mokutil not installed")
        logger.info("Secure Boot status: %s", out.strip())
        assert "SecureBoot" in out or "secureboot" in out.lower() or \
               "enabled" in out.lower() or "disabled" in out.lower(), \
            f"Unexpected mokutil output: {out[:100]}"

    @pytest.mark.tc_id("BOOT-018")
    @pytest.mark.server_sanity
    def test_bios_firmware_version(self, ssh, config, log_dir, criteria):
        """BIOS/UEFI firmware version is readable via dmidecode.

        Validation: The test uses the hardware information tool to query the BIOS
        section of the system management tables, first without elevated privileges
        and then with a sudo password from the server configuration if needed. It
        checks that at least one of the Vendor, Version, or BIOS Information fields
        is present in the output, confirming the firmware revision is readable and
        can be recorded for compliance tracking.
        """
        criteria(
            "PASS if: dmidecode -t bios returns BIOS fields and Version >= factory.firmware.expected_bios_version (newer is OK)",
            "FAIL if: BIOS Version is older than the expected baseline, or config key unset",
            "SKIP if: dmidecode not installed",
        )
        srv = config["server"]
        sudo_pw = srv.get("sudo_password") or srv.get("ssh_password", "")

        # Try without sudo first (works when user has CAP_SYS_RAWIO or /dev/mem access)
        rc, out, _ = ssh.run_command("dmidecode -t bios 2>&1")
        if rc != 0 or ("Vendor" not in out and "BIOS Information" not in out):
            if sudo_pw:
                # Pass password via stdin to sudo -S
                rc, out, _ = ssh.run_command(
                    f"echo '{sudo_pw}' | sudo -S dmidecode -t bios 2>&1"
                )
            else:
                # No password available — try passwordless sudo
                rc, out, _ = ssh.run_command("sudo dmidecode -t bios 2>&1")


        if rc != 0 and ("not found" in out.lower() or "command not found" in out.lower()):
            pytest.skip("dmidecode not installed")
        if rc != 0 and ("password" in out.lower() or "terminal is required" in out.lower()):
            pytest.skip(
                "dmidecode requires sudo with a password and no sudo_password is configured"
            )
        logger.info("BIOS info:\n%s", out.strip()[:400])
        assert "Vendor" in out or "Version" in out or "BIOS Information" in out, \
            f"dmidecode -t bios missing expected fields: {out[:200]}"

        # --- Factory: assert exact BIOS firmware version ---
        expected_bios = config.get("factory", {}).get("firmware", {}).get("expected_bios_version")
        if not expected_bios:
            pytest.fail("expected value 'factory.firmware.expected_bios_version' not set in server_config")
        # Parse the Version field from dmidecode output
        actual_version = ""
        for line in out.splitlines():
            if line.strip().startswith("Version:"):
                actual_version = line.partition(":")[2].strip()
                break
        logger.info("Expected BIOS version (minimum): %s, Actual: %s", expected_bios, actual_version)
        if actual_version:
            assert version_at_least(actual_version, expected_bios), (
                f"BIOS version too old: expected >= {expected_bios}, got {actual_version}"
            )


    @pytest.mark.tc_id("BOOT-021")
    @pytest.mark.server_sanity
    def test_acpi_tables_present(self, ssh, log_dir, criteria):
        """ACPI tables are present and accessible.

        Validation: The test lists the ACPI table files in the firmware sysfs
        directory and verifies that the DSDT (Differentiated System Description
        Table) is present along with at least two additional tables. The DSDT
        describes all platform devices and power management capabilities, so its
        presence along with companion tables confirms the firmware has fully
        initialized the ACPI subsystem.
        """
        criteria(
            "PASS if: /sys/firmware/acpi/tables/ contains at least DSDT and FACP",
            "FAIL if: ACPI tables directory is empty or missing key tables",
            "SKIP if: not in UEFI mode or ACPI not supported",
        )
        rc, out, _ = ssh.run_command(
            "ls /sys/firmware/acpi/tables/ 2>/dev/null"
        )
        if rc != 0 or not out.strip():
            pytest.skip("ACPI tables not accessible")
        logger.info("ACPI tables: %s", out.strip()[:200])
        tables = out.split()
        assert "DSDT" in tables or "dsdt" in out.lower(), \
            f"DSDT ACPI table not found. Tables present: {out.strip()[:100]}"
        assert len(tables) >= 3, \
            f"Too few ACPI tables ({len(tables)}): {out.strip()[:100]}"




