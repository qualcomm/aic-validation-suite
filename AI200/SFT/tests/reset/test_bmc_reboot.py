# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""REBOOT-002: BMC Power Cycle Validation for Qualcomm AI200.

Issues ``sudo ipmitool chassis power cycle`` **in-band on the DUT** (local KCS
interface over SSH), waits for the server to come back online (polling SSH
through the jump host), then verifies that every AI200 QID reports ``Ready``
status via ``qaic-util -j``.

This is a **colder** reset than ``sudo reboot`` — the BMC cuts power to the
host and brings it back, exercising the full UEFI POST sequence.  Allow
``poll_timeout_seconds`` to be large enough to accommodate the POST time.

Config schema (under ``tests.bmc_reboot:`` in server_config.yaml)::

  tests:
    bmc_reboot:
      enabled: true
      pre_wait_seconds: 180       # wait after power-cycle command before polling SSH
      poll_timeout_seconds: 900   # max wait for SSH (cold POST + boot can take ~15 min)
      poll_interval_seconds: 15   # SSH reconnect poll cadence
      settle_seconds: 15          # wait after reconnect before qaic-util -j

Running::

  pytest tests/reset/test_bmc_reboot.py -m reboot -v
  pytest tests/reset/ -m "reset and reboot" -v

Notes:
- This test is **disruptive** — it cold-cycles the host's power.  Run it
  separately with ``-m reboot``; excluded from ``-m "not reboot"`` runs.
- The command is run **in-band** via the DUT's local KCS interface
  (``sudo ipmitool chassis power cycle``) — not via the BMC's LAN interface.
- The DUT is behind a jump host so SSH reconnect polls ``ssh.connect()``
  (which rebuilds the direct-tcpip tunnel) rather than raw TCP.
- The test FAILS (not skips) when any QID is not Ready after the power cycle,
  or when the server does not come back within ``poll_timeout_seconds``.
"""
import logging
import pytest

from tests.reset._reset_common import (
    resolve_reboot_config,
    reboot_and_verify_ready,
)

logger = logging.getLogger(__name__)


@pytest.mark.reset
@pytest.mark.reboot
@pytest.mark.bmc
class TestBMCReboot:
    """REBOOT-002: BMC cold power cycle + AI200 QID readiness validation."""

    @pytest.mark.tc_id("RESET-002")
    @pytest.mark.server_sanity
    def test_bmc_power_cycle_qaic_ready(self, ssh, config, log_dir, criteria):
        """Power-cycle server via 'sudo ipmitool chassis power cycle' and verify QIDs Ready.

        Validation: Issues a non-blocking 'sudo ipmitool chassis power cycle'
        in-band on the DUT (local KCS interface), waits pre_wait_seconds for
        power to cut and boot to begin, then polls for SSH reconnection through
        the configured jump host up to poll_timeout_seconds.  After reconnecting
        it waits settle_seconds for the qaic driver stack to load, then runs
        qaic-util -j and checks that every QID reports status Ready and that the
        device count is at least as large as the pre-reboot count.  A cold power
        cycle exercises the full UEFI POST sequence and is therefore slower than
        a warm reboot; poll_timeout_seconds should be sized accordingly (default
        900 s).  The test FAILS if SSH does not return within the poll window, if
        any QID is not Ready, or if fewer devices are visible after the cycle
        than before.
        """
        cfg = resolve_reboot_config(config, "bmc_reboot")

        criteria(
            "PASS if: after 'sudo ipmitool chassis power cycle' SSH reconnects within "
            "poll_timeout_seconds AND every AI200 QID reports status Ready "
            "AND post-cycle device count >= pre-cycle count",
            "FAIL if: SSH does not return within poll_timeout_seconds, "
            "OR any QID is not Ready, OR device count drops after power cycle",
            "SKIP if: tests.bmc_reboot.enabled is false, "
            "OR no sudo_password / ssh_password in config, "
            "OR ipmitool not installed on DUT",
        )

        # Guard: enabled
        if not cfg.get("enabled", True):
            pytest.skip("tests.bmc_reboot.enabled is false in server_config.yaml")

        # Guard: need a password to issue sudo ipmitool
        srv = config.get("server", {})
        sudo_pw = srv.get("sudo_password") or srv.get("ssh_password", "")
        if not sudo_pw:
            pytest.skip(
                "No sudo_password or ssh_password in server config — "
                "cannot issue 'sudo ipmitool chassis power cycle'"
            )

        # Guard: ipmitool available on DUT
        rc_chk, _, _ = ssh.run_command(
            "command -v ipmitool >/dev/null 2>&1", timeout=10
        )
        if rc_chk != 0:
            pytest.skip(
                "ipmitool not found on DUT (in-band KCS interface requires "
                "ipmitool to be installed). Install with: apt-get install ipmitool"
            )

        logger.info(
            "BMC power cycle config: pre_wait=%.0fs  poll_timeout=%.0fs  "
            "poll_interval=%.0fs  settle=%.0fs",
            cfg["pre_wait_seconds"],
            cfg["poll_timeout_seconds"],
            cfg["poll_interval_seconds"],
            cfg["settle_seconds"],
        )

        # Warn if poll_timeout_seconds is too tight for a cold POST (~15 min = 900 s).
        # A healthy AI200 can take 15 min for a full UEFI POST; leaving no margin means
        # a normal POST can race the deadline and produce a false FAIL.
        # Recommended minimum: pre_wait_seconds + 1350 s (15-min POST + 50% margin).
        _min_recommended_poll_timeout = 1200
        if cfg["poll_timeout_seconds"] < _min_recommended_poll_timeout:
            logger.warning(
                "poll_timeout_seconds=%.0f is below the recommended minimum of %d s "
                "(AI200 cold POST can take ~15 min; margin recommended). "
                "Consider setting tests.bmc_reboot.poll_timeout_seconds >= %d in config.",
                cfg["poll_timeout_seconds"],
                _min_recommended_poll_timeout,
                _min_recommended_poll_timeout,
            )

        # Run the full power-cycle + readiness cycle
        result = reboot_and_verify_ready(
            ssh=ssh,
            config=config,
            reboot_cmd="ipmitool chassis power cycle",
            cfg=cfg,
            log_dir=log_dir,
            label="bmc_reboot",
        )

        logger.info(
            "BMC power cycle result: reconnected=%s  expected_qids=%d  "
            "actual_qids=%d  all_ready=%s  elapsed_to_ssh=%.1fs",
            result["reconnected"],
            result["expected_count"],
            result["actual_count"],
            result["all_ready"],
            result["elapsed_to_ssh_s"],
        )

        # ── Assertions ────────────────────────────────────────────────────────
        failures = []

        if not result["reconnected"]:
            failures.append(
                f"Server did not become reachable via SSH within "
                f"{cfg['poll_timeout_seconds']:.0f}s after 'sudo ipmitool chassis power cycle'"
            )

        if result["reconnected"] and not result["all_ready"]:
            if result["not_ready"]:
                failures.append(
                    f"{len(result['not_ready'])} QID(s) not Ready after power cycle:\n  "
                    + "\n  ".join(result["not_ready"][:20])
                )
            elif result["actual_count"] == 0:
                failures.append(
                    "qaic-util returned 0 devices after power cycle "
                    "(tool unavailable or all devices missing)"
                )
            elif result["expected_count"] > 0 and result["actual_count"] < result["expected_count"]:
                missing = result["expected_count"] - result["actual_count"]
                failures.append(
                    f"{missing} QID(s) missing after power cycle: "
                    f"expected {result['expected_count']}, got {result['actual_count']}"
                )

        assert not failures, (
            f"BMC power cycle validation FAILED ({len(failures)} issue(s)):\n  "
            + "\n  ".join(failures)
        )

        logger.info(
            "BMC power cycle PASSED: all %d QIDs Ready (SSH back in %.1fs)",
            result["actual_count"],
            result["elapsed_to_ssh_s"],
        )
