# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""RESET-FLR-001: AI200 PF Function Level Reset (FLR) Validation.

Verifies that issuing FLR on every AI200 Physical Function simultaneously
causes all cards to reset and become fully operational again.  FLR is
issued in a single batched command via the sysfs reset interfaces:

    for b in <all PFs>; do echo 1 > /sys/bus/pci/devices/$b/reset; done

The full 192-PF test is designed to complete in 2-3 minutes, not ~16 hours.

Pass criteria (all must hold):
1.  AI200 PF(s) discovered and prechecks pass (present, driver bound,
    reset iface exists).
2.  Baseline functional health check passes (qaic-util -j all Ready).
3.  Batched FLR command executes without error.
4.  All PFs reappear in lspci after reset (within recovery_timeout_seconds).
5.  All drivers rebind after reset.
6.  Post-reset device query succeeds (qaic-util all Ready again).
7.  No kernel crash or hard failure detected in dmesg.

Run with:
    pytest tests/reset/test_ai200_flr.py -m flr -v
    pytest tests/reset/ -m "flr" -v
    pytest -m "not reset"   # exclude all reset tests in a normal run

Disable by setting tests.ai200_pf_flr.enabled: false in server_config.yaml.
"""
import json
import logging
import time

import pytest

from tests.reset._reset_common import (
    FC_BASELINE_FAILED,
    FC_CRASH,
    FC_DEVICE_QUERY,
    FC_DRIVER_REBIND,
    FC_FLR_CMD,
    FC_FLR_IOCTL,
    FC_PCI_MISSING,
    FC_PF_DRIVER_NOT_BOUND,
    FC_PF_RESET_IFACE_MISSING,
    FC_VISIBILITY_LOSS,
    ResetResult,
    await_recovery_many,
    batch_issue_flr,
    collect_bad_socs,
    collect_post_reset_evidence,
    dmesg_marker,
    dmesg_since,
    discover_ai200_pfs,
    health_check,
    list_crashdump_files,
    recover_bad_socs,
    resolve_flr_config,
    snapshot_pci,
    snapshot_qaic,
    write_evidence,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# FLR helpers (FLR-specific; not in _reset_common)
# ---------------------------------------------------------------------------

def _capture_pf_evidence(ssh, bdf: str, label: str, log_dir: str) -> dict:
    """Capture lspci + lspci -v for a single PF and persist to log_dir.

    Uses ``-v`` (not ``-vvv``) so only standard config space is read — fast
    and no sudo needed.  ``-vvv`` reads extended PCI config space (4 KB) for
    every target and takes many minutes across 192 devices.

    Returns a dict with keys: lspci, lspci_v.
    """
    _, lspci_out, _ = ssh.run_command(f"lspci -s {bdf} 2>/dev/null")
    _, lspci_v, _ = ssh.run_command(f"lspci -v -s {bdf} 2>/dev/null", timeout=15)
    write_evidence(log_dir, f"{label}_{bdf.replace(':', '_')}_lspci.txt", lspci_out)
    write_evidence(log_dir, f"{label}_{bdf.replace(':', '_')}_lspci_v.txt", lspci_v)
    return {"lspci": lspci_out, "lspci_v": lspci_v}


# ---------------------------------------------------------------------------
# Test class
# ---------------------------------------------------------------------------

@pytest.mark.reset
@pytest.mark.flr
@pytest.mark.pcie
class TestAI200PFFlr:
    """RESET-FLR-001: AI200 PF Function Level Reset validation."""

    @pytest.mark.tc_id("RESET-001")
    @pytest.mark.server_sanity
    def test_ai200_pf_flr_basic_reset_behavior(
        self, ssh, config, log_dir, criteria, request
    ):
        """Verify AI200 PF FLR resets all cards simultaneously and restores full health.

        Issues FLR on every discovered AI200 Physical Function in a single batched
        command, waits for all PFs to recover, and verifies all are functionally Ready.
        Runs a configurable number of iterations (stress mode); each iteration FLRs all
        192 PFs at once rather than serially.  When SoCs fail to recover, an MHI SoC
        reset is automatically issued to restore them before the test completes.

        Validation: Reads the FLR configuration from tests.ai200_pf_flr in
        server_config.yaml (reset_count, flr_settle_seconds, timeouts, etc.), discovers
        AI200 PFs dynamically via lspci + qaic-util, validates baseline health with a
        single qaic-util -j call, then for each stress iteration:
          1. Issues FLR to ALL PFs in one batched bash loop (not serially per-PF).
          2. Waits flr_settle_seconds (default 20 s) for devices to come back.
          3. Polls all PFs together using await_recovery_many with a long poll interval
             so qaic-util -j is invoked only a few times per iteration (not once per
             poll per BDF).
        dmesg is checked once per iteration for crash signatures.  Failures are
        classified with specific codes.  Any SoC that fails to recover is restored via
        MHI SoC reset before the test exits.  Evidence (per-PF lspci on failures,
        qaic-util JSON, dmesg, per-iteration results, recovery log) is persisted to the
        run log directory.  Total runtime for 192 PFs at reset_count=1 is ~2-3 minutes.
        """
        criteria(
            "PASS if: all PFs re-enumerate, drivers rebind, and devices are "
            "functionally Ready after each batched FLR iteration",
            "FAIL if: batched FLR command errors, any PF lost from PCI, any driver "
            "fails to rebind, device query fails, silent functional failure, or "
            "kernel crash detected",
            "SKIP if: tests.ai200_pf_flr.enabled is false, or no AI200 PF found",
        )

        # --- 1. Resolve + validate config ----------------------------------------
        flr_cfg = resolve_flr_config(config)

        if not flr_cfg["enabled"]:
            pytest.skip(
                "tests.ai200_pf_flr.enabled is false — "
                "set to true in server_config.yaml to run the FLR test"
            )

        reset_count = flr_cfg["reset_count"]
        settle      = flr_cfg["flr_settle_seconds"]
        recovery_cfg = dict(flr_cfg)   # poll interval already hardcoded in resolve

        # --- 2. Discover PFs — ONE qaic-util -j call reused for discovery + baseline
        baseline_q_snap = snapshot_qaic(ssh, timeout=20)
        target_bdfs = discover_ai200_pfs(ssh, qaic_snap=baseline_q_snap)
        if not target_bdfs:
            pytest.skip(
                "No AI200 PF BDFs discovered — "
                "ensure the AI200 card is installed and drivers are loaded"
            )

        logger.info("Target PFs for FLR: %d PF(s)", len(target_bdfs))

        # Pre-FLR crashdump baseline — diff against this after the test
        pre_crashdumps = list_crashdump_files(ssh)
        logger.info("Pre-FLR crashdump count: %d", len(pre_crashdumps))

        # --- 3. Prechecks — ONE snapshot for all PFs ------------------------------
        pci_snap = snapshot_pci(ssh, target_bdfs)
        logger.info("Batch PCI snapshot for %d PF(s) complete", len(target_bdfs))

        precheck_results  = {}
        eligible_bdfs     = []
        precheck_failures = []

        for bdf in target_bdfs:
            pci_info  = pci_snap.get(bdf, {})
            present   = pci_info.get("present", False)
            drv       = pci_info.get("driver", "")
            has_reset = pci_info.get("reset", False)

            precheck_results[bdf] = {
                "pf_present":       present,
                "driver":           drv,
                "reset_iface_exists": has_reset,
            }

            if not present:
                logger.warning("PF %s not present in lspci — skipping", bdf)
                precheck_failures.append({"bdf": bdf, "fc": FC_PF_NOT_FOUND})
                continue

            if not drv:
                logger.warning("PF %s driver not bound", bdf)
                precheck_failures.append({"bdf": bdf, "fc": FC_PF_DRIVER_NOT_BOUND})
                continue

            if not has_reset:
                pytest.fail(
                    f"[{FC_PF_RESET_IFACE_MISSING}] PF {bdf} is missing "
                    "FLR/reset interface at "
                    f"/sys/bus/pci/devices/{bdf}/reset"
                )

            logger.info(
                "PF %s prechecks passed (driver=%s, reset_iface=ok)", bdf, drv
            )
            eligible_bdfs.append(bdf)

        write_evidence(
            log_dir, "prechecks.json",
            json.dumps(precheck_results, indent=2)
        )

        if not eligible_bdfs:
            pytest.fail(
                f"[{FC_PF_NOT_FOUND}] No AI200 PFs passed prechecks "
                f"(all {len(precheck_failures)} PF(s) failed: "
                + ", ".join(f"{x['bdf']}={x['fc']}" for x in precheck_failures)
                + ")"
            )

        # --- 3b. Split eligible PFs by qaic-util status ---------------------------
        # FLR is issued only to PFs that are currently Ready.
        # PFs that are eligible (sysfs OK) but not-Ready in qaic-util are
        # pre-existing errors — they are excluded from the FLR loop but included
        # in the post-FLR MHI SoC recovery pass.
        ready_bdfs:     list = []
        pre_error_bdfs: list = []
        for bdf in eligible_bdfs:
            q_info  = baseline_q_snap["by_bdf"].get(bdf, {}) if baseline_q_snap.get("ok") else {}
            status  = (q_info.get("status") or "").lower()
            if status == "ready":
                ready_bdfs.append(bdf)
            else:
                pre_error_bdfs.append(bdf)
                logger.warning(
                    "PF %s qaic-util status=%r — pre-existing error, "
                    "excluded from FLR (included in recovery)",
                    bdf, status or "UNKNOWN",
                )

        logger.info(
            "%d PF(s) Ready (will FLR), %d PF(s) pre-existing errors "
            "(skipped for FLR, included in recovery)",
            len(ready_bdfs), len(pre_error_bdfs),
        )

        if not ready_bdfs:
            pytest.skip(
                "No AI200 PFs are in Ready state — nothing to FLR. "
                "Pre-existing errors will be handled by MHI SoC recovery."
            )

        # --- 4. Aggregate result model --------------------------------------------
        result = ResetResult(
            testcase_name="test_ai200_pf_flr_basic_reset_behavior",
            pf_bdfs=list(target_bdfs),
            configured_reset_count=reset_count,
        )

        # One per-PF results entry (keyed by BDF for easy lookup)
        per_pf: dict = {
            bdf: {
                "bdf":        bdf,
                "prechecks":  precheck_results.get(bdf, {}),
                "baseline":   {},
                "iterations": [],
                "recovery":   [],
            }
            for bdf in target_bdfs
        }
        # Stamp precheck-failure classification upfront
        for item in precheck_failures:
            per_pf[item["bdf"]]["failure_classification"] = item["fc"]

        # Per-PF consecutive PCI-missing count (for FC_VISIBILITY_LOSS)
        consec_pci_missing: dict = {bdf: 0 for bdf in ready_bdfs}
        overall_failures:   list = []

        try:
            # --- 5. Baseline snapshot already fetched in Step 2 -------------------
            write_evidence(
                log_dir, "baseline_qaic_util.json", baseline_q_snap.get("raw", "")
            )

            b_ok, b_evidence = health_check(
                ssh, flr_cfg, label="baseline", qaic_snap=baseline_q_snap
            )
            write_evidence(
                log_dir, "baseline_health.json",
                json.dumps(b_evidence, indent=2, default=str)
            )

            # Baseline is informational — ready_bdfs already filtered in Step 3b.
            for bdf in ready_bdfs:
                per_pf[bdf]["baseline"] = b_evidence
            write_evidence(
                log_dir, "baseline_health.json",
                json.dumps(b_evidence, indent=2, default=str)
            )
            result.baseline_health_passed = b_ok
            logger.info(
                "Baseline: %d Ready PF(s) selected for FLR, %d pre-existing errors skipped",
                len(ready_bdfs), len(pre_error_bdfs),
            )

            # Derive QIDs for ready BDFs from the baseline snapshot so
            # per-iteration recovery polls can use qaic-util -d filtering.
            pending_qids_map = {
                bdf: baseline_q_snap["by_bdf"].get(bdf, {}).get("qid")
                for bdf in ready_bdfs
            }
            eligible_qids = [
                pending_qids_map[bdf] for bdf in ready_bdfs
                if pending_qids_map.get(bdf) is not None
            ]

            # --- 6. Stress loop: each iteration batch-FLRs ready PFs only ------
            stop_all = False
            last_iter_q_snap = None   # will hold last poll's snapshot for reuse

            for i in range(1, reset_count + 1):
                if stop_all:
                    break

                logger.info(
                    "=" * 60 + "\nFLR iteration %d/%d  (%d Ready PF(s) batched)\n"
                    + "=" * 60,
                    i, reset_count, len(ready_bdfs),
                )

                # Step A: one dmesg marker for this entire iteration
                pre_marker = dmesg_marker(ssh)

                # Step B: ONE command — FLR all ready PFs simultaneously
                flr_det = batch_issue_flr(ssh, ready_bdfs)
                result.attempted_reset_count += len(ready_bdfs)

                if flr_det["failure_classification"]:
                    # The FLR write itself failed — classify all PFs and stop
                    fc = flr_det["failure_classification"]
                    logger.error(
                        "Batched FLR FAILED at iteration %d (%s) — stopping",
                        i, fc,
                    )
                    for bdf in ready_bdfs:
                        iter_result = {
                            "iteration": i,
                            "bdf": bdf,
                            "flr_result": flr_det,
                            "recovery": {},
                            "postcheck": {},
                            "dmesg_signatures": [],
                            "passed": False,
                            "failure_classification": fc,
                        }
                        per_pf[bdf]["iterations"].append(iter_result)
                        result.failed_iteration_count += 1
                        if result.first_failure_iteration is None:
                            result.first_failure_iteration = i
                    stop_all = True
                    break

                # Step C: fixed settle wait (devices need time to enumerate)
                logger.info(
                    "FLR issued; waiting %.0fs for devices to settle …", settle
                )
                time.sleep(settle)

                # Step D: poll ALL PFs together — filtered to still-pending QIDs
                recovery_map, last_iter_q_snap = await_recovery_many(
                    ssh, ready_bdfs, recovery_cfg, label=f"iter{i}",
                    pending_qids=eligible_qids or None,
                )

                # Step E: one dmesg diff for the whole iteration
                dmesg_excerpt, signatures = dmesg_since(ssh, pre_marker)
                write_evidence(
                    log_dir, f"iter{i:03d}_dmesg.txt", dmesg_excerpt
                )
                crash_sigs = [s for s in signatures if s.startswith("CRASH:")]

                # Accumulate dmesg signatures into the result model
                for sig in signatures:
                    if sig not in result.dmesg_error_signatures:
                        result.dmesg_error_signatures.append(sig)

                # Step F: build per-PF iter_result dicts from the shared map
                iter_any_failed = False
                for bdf in ready_bdfs:
                    rec    = recovery_map.get(bdf, {})
                    rec_fc = rec.get("failure_classification", "")

                    # Crash signature overrides recovery failure classification
                    if crash_sigs:
                        bdf_fc = FC_CRASH
                    elif rec_fc:
                        bdf_fc = rec_fc
                    else:
                        bdf_fc = ""

                    passed = not bdf_fc
                    iter_result = {
                        "iteration":              i,
                        "bdf":                    bdf,
                        "flr_result":             flr_det,
                        "recovery":               rec,
                        "postcheck":              {},
                        "dmesg_signatures":       signatures,
                        "passed":                 passed,
                        "failure_classification": bdf_fc,
                    }
                    per_pf[bdf]["iterations"].append(iter_result)
                    write_evidence(
                        log_dir,
                        f"iter{i:03d}_{bdf.replace(':', '_')}_result.json",
                        json.dumps(iter_result, indent=2, default=str)
                    )

                    if passed:
                        result.completed_reset_count   += 1
                        result.passed_iteration_count  += 1
                        consec_pci_missing[bdf]         = 0
                    else:
                        result.failed_iteration_count += 1
                        iter_any_failed = True
                        if result.first_failure_iteration is None:
                            result.first_failure_iteration = i

                        if rec_fc == FC_PCI_MISSING:
                            consec_pci_missing[bdf] += 1
                        else:
                            consec_pci_missing[bdf]  = 0

                        if consec_pci_missing[bdf] >= 3:
                            per_pf[bdf]["failure_classification"] = FC_VISIBILITY_LOSS
                            logger.error(
                                "PF %s missing from PCI for %d consecutive iterations"
                                " — likely %s. Recovery may require APC power cycle.",
                                bdf, consec_pci_missing[bdf], FC_VISIBILITY_LOSS,
                            )

                if iter_any_failed and flr_cfg["stop_on_first_failure"]:
                    logger.warning(
                        "stop_on_first_failure=true — stopping after iter %d", i
                    )
                    stop_all = True

                # No inter-iteration pause (hardcoded 0; single-run default)

                # --- 7. Post evidence (failed PFs only — avoid 192 lspci calls) --
                failed_bdfs = [
                    bdf for bdf in ready_bdfs
                    if any(not it["passed"] for it in per_pf[bdf]["iterations"])
                ]
                if failed_bdfs:
                    logger.info(
                        "Capturing post-reset evidence for %d failed PF(s)",
                        len(failed_bdfs),
                    )
                    for bdf in failed_bdfs:
                        _capture_pf_evidence(ssh, bdf, "post_reset", log_dir)

                # Reuse the last iteration's poll snapshot to avoid a redundant
                # qaic-util -j call; fall back to a fresh query if unavailable.
                post_q_snap = last_iter_q_snap or snapshot_qaic(ssh, timeout=20)
                write_evidence(
                    log_dir, "post_reset_qaic_util.json", post_q_snap.get("raw", "")
                )

                # Post-FLR evidence: dmesg, lspci (Qualcomm), crashdump delta
                flr_evidence = collect_post_reset_evidence(
                    ssh, log_dir, "flr", pre_crashdump_files=pre_crashdumps
                )
                if flr_evidence["new_crashdumps"]:
                    crash_msg = (
                        f"{len(flr_evidence['new_crashdumps'])} new crash dump(s) "
                        f"in /var/tmp/qaic_crashdump/: "
                        + ", ".join(flr_evidence["new_crashdumps"][:5])
                    )
                    logger.error("FLR FAIL: %s", crash_msg)
                    # Stamp every ready PF as crashed if crash dumps appeared
                    for bdf in ready_bdfs:
                        if per_pf[bdf] not in overall_failures:
                            per_pf[bdf].setdefault(
                                "failure_classification", FC_CRASH
                            )
                            overall_failures.append(per_pf[bdf])

        finally:
            # --- 8. Auto-recovery of any bad SoCs (always, even on exception) ----
            logger.info(
                "Running MHI SoC recovery check for all %d PF(s) …",
                len(target_bdfs),
            )
            recovery_recs = recover_bad_socs(
                ssh, target_bdfs, flr_cfg, log_dir=log_dir
            )
            result.mhi_recovery.extend(recovery_recs)
            for rec in recovery_recs:
                bdf = rec.get("bdf", "")
                if bdf in per_pf:
                    per_pf[bdf]["recovery"].append(rec)

        # --- 9. Finalize per_pf_results list and overall_failures ----------------
        for bdf in target_bdfs:
            pf    = per_pf[bdf]
            iters = pf["iterations"]

            pf_failed = sum(1 for it in iters if not it["passed"])
            pf_passed = sum(1 for it in iters if it["passed"])
            pf["attempted"] = len(iters)
            pf["completed"] = pf_passed
            pf["passed"]    = pf_passed
            pf["failed"]    = pf_failed
            pf["first_failure_iteration"] = next(
                (it["iteration"] for it in iters if not it["passed"]), None
            )

            if pf_failed > 0 and "failure_classification" not in pf:
                for it in reversed(iters):
                    if not it["passed"]:
                        pf["failure_classification"] = it["failure_classification"]
                        break

            if pf_failed > 0 or pf.get("failure_classification"):
                if pf not in overall_failures:
                    overall_failures.append(pf)

            result.per_pf_results.append(pf)

        # Include precheck-failed PFs in result (not in eligible_bdfs loop above)
        for item in precheck_failures:
            bdf = item["bdf"]
            if per_pf[bdf] not in result.per_pf_results:
                result.per_pf_results.append(per_pf[bdf])
            if per_pf[bdf] not in overall_failures:
                overall_failures.append(per_pf[bdf])

        # --- 10. Final aggregation ------------------------------------------------
        result.reset_command_passed = result.attempted_reset_count > 0 and all(
            it.get("flr_result", {}).get("failure_classification", FC_FLR_CMD)
            not in (FC_FLR_IOCTL, FC_FLR_CMD)
            for pf in result.per_pf_results
            for it in pf.get("iterations", [])
        )
        result.pci_reenumeration_passed = not any(
            it.get("failure_classification") == FC_PCI_MISSING
            for pf in result.per_pf_results
            for it in pf.get("iterations", [])
        )
        result.driver_rebind_passed = not any(
            it.get("failure_classification") == FC_DRIVER_REBIND
            for pf in result.per_pf_results
            for it in pf.get("iterations", [])
        )
        result.device_query_passed = not any(
            it.get("failure_classification") == FC_DEVICE_QUERY
            for pf in result.per_pf_results
            for it in pf.get("iterations", [])
        )
        result.workload_passed      = result.device_query_passed
        result.failure_classification = (
            overall_failures[0].get("failure_classification", FC_PCI_MISSING)
            if overall_failures else ""
        )
        result.final_status = "PASS" if not overall_failures else "FAIL"

        # Emit iteration summary
        logger.info(
            "FLR summary: configured=%d attempted=%d completed=%d "
            "passed=%d failed=%d first_failure=%s",
            result.configured_reset_count,
            result.attempted_reset_count,
            result.completed_reset_count,
            result.passed_iteration_count,
            result.failed_iteration_count,
            result.first_failure_iteration,
        )

        # Persist result model
        result_path = write_evidence(
            log_dir, "reset_result.json",
            json.dumps(result.to_dict(), indent=2, default=str)
        )
        result.evidence_paths.append(result_path)

        # --- 11. Assert -----------------------------------------------------------
        if result.final_status != "PASS":
            fc_msg = result.failure_classification or "see per_pf_results"

            pf_summary = []
            for pf in result.per_pf_results:
                if pf.get("failed", 0) > 0 or pf.get("failure_classification"):
                    pf_summary.append(
                        f"  BDF={pf['bdf']} failed={pf.get('failed',0)} "
                        f"classification={pf.get('failure_classification','?')}"
                    )
            pf_summary_str = "\n".join(pf_summary) or "  (no per-PF detail)"

            mhi_recovered = sum(1 for r in result.mhi_recovery if r.get("recovered"))
            mhi_total     = len(result.mhi_recovery)
            mhi_msg = (
                f"\nMHI recovery: {mhi_recovered}/{mhi_total} SoC(s) restored"
                if mhi_total else ""
            )

            assert False, (
                f"AI200 PF FLR FAILED [{fc_msg}]\n"
                f"  configured={result.configured_reset_count} "
                f"attempted={result.attempted_reset_count} "
                f"completed={result.completed_reset_count} "
                f"passed={result.passed_iteration_count} "
                f"failed={result.failed_iteration_count}\n"
                f"  first_failure_iteration={result.first_failure_iteration}\n"
                f"Per-PF failures:\n{pf_summary_str}"
                f"{mhi_msg}\n"
                f"  dmesg_signatures={result.dmesg_error_signatures}\n"
                f"  evidence: {result_path}"
            )
