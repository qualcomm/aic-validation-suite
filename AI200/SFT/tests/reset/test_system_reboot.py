# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""REBOOT-001: Linux System Reboot Validation for Qualcomm AI200.

Issues ``sudo reboot`` on the DUT, waits for the server to come back online
(polling SSH through the jump host), then verifies that every AI200 QID
reports ``Ready`` status via ``qaic-util -j``.

Config schema (under ``tests.system_reboot:`` in server_config.yaml)::

  tests:
    system_reboot:
      enabled: true
      pre_wait_seconds: 180       # wait after issuing reboot before polling SSH
      poll_timeout_seconds: 900   # max wait for SSH to come back (through jump host)
      poll_interval_seconds: 15   # SSH reconnect poll cadence
      settle_seconds: 15          # wait after reconnect before qaic-util -j

Running::

  pytest tests/reset/test_system_reboot.py -m reboot -v
  pytest tests/reset/ -m "reset and reboot" -v

Notes:
- This test is **disruptive** — it reboots the whole server.  Run it separately
  with ``-m reboot``; it is automatically excluded from ``-m "not reboot"`` runs.
- The DUT is behind a jump host so SSH reconnect polls ``ssh.connect()``
  (which rebuilds the direct-tcpip tunnel) rather than raw TCP.
- The test FAILS (not skips) when any QID is not Ready after reboot, or when the
  server does not come back within ``poll_timeout_seconds``.
"""
import json
import logging
import pytest

from tests.reset._reset_common import (
    resolve_reboot_config,
    reboot_and_verify_ready,
    write_evidence,
)

logger = logging.getLogger(__name__)


@pytest.mark.reset
@pytest.mark.reboot
class TestSystemReboot:
    """REBOOT-001: Linux system reboot + AI200 QID readiness validation."""

    @pytest.mark.tc_id("RESET-003")
    @pytest.mark.server_sanity
    def test_system_reboot_qaic_ready(self, ssh, config, log_dir, criteria):
        """Reboot server via 'sudo reboot' and verify all AI200 QIDs return Ready.

        Validation: Issues a non-blocking 'sudo reboot' on the DUT, waits
        pre_wait_seconds for the server to go down, then polls for SSH
        reconnection (through the configured jump host) up to
        poll_timeout_seconds.  After reconnecting it waits settle_seconds for
        the qaic driver stack to load, then runs qaic-util -j and checks that
        every QID reports status Ready and that the device count is at least as
        large as the pre-reboot count.  The test FAILS if SSH does not return
        within the poll window, if any QID is not Ready, or if fewer devices
        are visible after reboot than before.
        """
        cfg = resolve_reboot_config(config, "system_reboot")

        criteria(
            "PASS if: after 'sudo reboot' SSH reconnects within poll_timeout_seconds "
            "AND every AI200 QID reports status Ready "
            "AND post-reboot device count >= pre-reboot count",
            "FAIL if: SSH does not return within poll_timeout_seconds, "
            "OR any QID is not Ready, OR device count drops after reboot",
            "SKIP if: tests.system_reboot.enabled is false, "
            "OR no sudo_password / ssh_password in config (cannot issue sudo reboot)",
        )

        # Guard: enabled
        if not cfg.get("enabled", True):
            pytest.skip("tests.system_reboot.enabled is false in server_config.yaml")

        # Guard: need a password to issue sudo reboot
        srv = config.get("server", {})
        sudo_pw = srv.get("sudo_password") or srv.get("ssh_password", "")
        if not sudo_pw:
            pytest.skip(
                "No sudo_password or ssh_password in server config — "
                "cannot issue 'sudo reboot'"
            )

        logger.info(
            "System reboot config: pre_wait=%.0fs  poll_timeout=%.0fs  "
            "poll_interval=%.0fs  settle=%.0fs",
            cfg["pre_wait_seconds"],
            cfg["poll_timeout_seconds"],
            cfg["poll_interval_seconds"],
            cfg["settle_seconds"],
        )

        # Run the full reboot + readiness cycle
        result = reboot_and_verify_ready(
            ssh=ssh,
            config=config,
            reboot_cmd="reboot",
            cfg=cfg,
            log_dir=log_dir,
            label="system_reboot",
        )

        logger.info(
            "System reboot result: reconnected=%s  expected_qids=%d  "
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
                f"{cfg['poll_timeout_seconds']:.0f}s after 'sudo reboot'"
            )

        if result["reconnected"] and not result["all_ready"]:
            if result["not_ready"]:
                failures.append(
                    f"{len(result['not_ready'])} QID(s) not Ready after reboot:\n  "
                    + "\n  ".join(result["not_ready"][:20])
                )
            elif result["actual_count"] == 0:
                failures.append(
                    "qaic-util returned 0 devices after reboot "
                    "(tool unavailable or all devices missing)"
                )
            elif result["expected_count"] > 0 and result["actual_count"] < result["expected_count"]:
                missing = result["expected_count"] - result["actual_count"]
                failures.append(
                    f"{missing} QID(s) missing after reboot: "
                    f"expected {result['expected_count']}, got {result['actual_count']}"
                )

        assert not failures, (
            f"System reboot validation FAILED ({len(failures)} issue(s)):\n  "
            + "\n  ".join(failures)
        )

        logger.info(
            "System reboot PASSED: all %d QIDs Ready (SSH back in %.1fs)",
            result["actual_count"],
            result["elapsed_to_ssh_s"],
        )
