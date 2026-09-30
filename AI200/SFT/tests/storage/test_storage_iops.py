# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""STOR-003: Random Read/Write IOPS Performance — per NVMe device."""
import re
import logging
import pytest

from tests.storage._storage_common import assert_write_safe, storage_thresholds_for

logger = logging.getLogger(__name__)


def _parse_fio_iops(output: str) -> float:
    """Parse FIO IOPS from group_reporting output."""
    # Matches: IOPS=400k or IOPS=400000
    m = re.search(r"IOPS=(\d+(?:\.\d+)?)k", output, re.IGNORECASE)
    if m:
        return float(m.group(1)) * 1000
    m = re.search(r"IOPS=(\d+(?:\.\d+)?)\b", output, re.IGNORECASE)
    if m:
        return float(m.group(1))
    return 0.0


def _fio_target_fallback(server_config: dict) -> str:
    """Return the fio benchmark target for tests that still use a single device.

    Used only by test_random_mixed_iops and test_queue_depth_scaling which have
    not been parametrized.  Prefers the first configured NVMe device; falls back
    to /tmp/fio_test_file when no devices are configured.
    """
    nvme_devices = server_config.get("storage", {}).get("nvme_devices", [])
    if nvme_devices:
        return nvme_devices[0]
    return "/tmp/fio_test_file"


@pytest.mark.storage
@pytest.mark.slow
class TestStorageIOPS:
    """STOR-003: Random IOPS performance via FIO — one test row per NVMe device."""

    def _fio_rand(self, ssh, rw: str, dev: str, timeout: int = 120) -> float:
        """Run a FIO random benchmark against raw block device *dev* and return IOPS.

        Always uses ``--direct=1`` (bypass OS page-cache) so the result reflects
        true NVMe command-queue depth, not filesystem caching.  The caller is
        responsible for ensuring the device is safe to write to (see
        ``assert_write_safe`` in ``_storage_common``).

        ``--offset=8G`` skips the first 8 GiB of the namespace.  Some NVMe FTLs
        return zero-fill from cache for unwritten LBAs, so reads at LBA 0 can
        report a slower (mapped) region than the steady-state plateau further
        into the namespace.  Starting past that transition gives a stable
        state-independent measurement that matches how the ``min_rand_*_iops``
        thresholds in ``common_config.yaml`` were calibrated.
        """
        cmd = (
            f"fio --name=rand-{rw} --filename={dev} "
            f"--direct=1 --rw={rw} --bs=4k --ioengine=libaio "
            f"--iodepth=256 --numjobs=4 --offset=8G --size=2G --runtime=30 "
            f"--time_based --group_reporting --output-format=normal 2>&1"
        )
        rc, out, _ = ssh.run_command(cmd, sudo=True, timeout=timeout)
        logger.info("FIO %s %s: rc=%d", rw, dev, rc)
        if rc != 0 and not out.strip():
            logger.error("fio failed with no output (rc=%d) — is fio installed?", rc)
        elif rc != 0:
            logger.error("fio failed (rc=%d):\n%s", rc, out[-500:])
        return _parse_fio_iops(out)

    @pytest.mark.tc_id("STORAGE-015")
    @pytest.mark.server_sanity
    def test_random_read_iops(self, ssh, config, log_dir, criteria, nvme_device):
        """Random read IOPS meets minimum threshold — one instance per NVMe device.

        Validation: Runs a 30-second FIO random-read benchmark with 4KB blocks,
        4 parallel jobs, queue depth 256, and ``--direct=1`` (O_DIRECT, bypassing
        the OS page cache) against the parametrized NVMe block device.  Parses the
        reported IOPS and asserts it meets or exceeds the ``min_rand_read_iops``
        floor selected by ``storage_thresholds_for()`` — a per-model regex map
        under ``storage.model_thresholds`` that lets PASCARI data drives and
        Samsung M.2 drives use different floors, falling back to the top-level
        ``storage.min_rand_read_iops`` when the model isn't listed.  The test is
        skipped when no NVMe devices are configured.  Read tests are non-
        destructive and do not require a write-safety guard.
        """
        criteria(
            "PASS if: random read IOPS >= per-model min_rand_read_iops for this device",
            "FAIL if: measured IOPS is below the threshold",
            "SKIP if: no NVMe devices configured (nvme_device is None), or "
            "threshold not configured for this device model",
        )
        if nvme_device is None:
            pytest.skip("No NVMe devices configured in storage.nvme_devices")
        thr = storage_thresholds_for(config, ssh, nvme_device)
        min_iops = thr.get("min_rand_read_iops")
        if not min_iops:
            pytest.skip(
                f"min_rand_read_iops not configured for {nvme_device} "
                f"(model={thr.get('_model') or '<unknown>'})"
            )
        logger.info(
            "Random read [%s] model=%r matched=%r threshold=%d IOPS",
            nvme_device, thr.get("_model"), thr.get("_matched"), min_iops,
        )
        iops = self._fio_rand(ssh, "randread", nvme_device)
        logger.info("Random read [%s]: %.0f IOPS (threshold: %d IOPS)",
                    nvme_device, iops, min_iops)
        assert iops > 0, f"FIO random read on {nvme_device} returned 0 IOPS — check fio output log"
        assert iops >= min_iops, (
            f"Random read {nvme_device}: {iops:.0f} IOPS < threshold {min_iops} IOPS"
        )

    @pytest.mark.tc_id("STORAGE-016")
    @pytest.mark.server_sanity
    def test_random_write_iops(self, ssh, config, log_dir, criteria, nvme_device):
        """Random write IOPS meets minimum threshold — one instance per NVMe device.

        Validation: Calls the write-safety guard (``assert_write_safe``) to confirm
        the device has no partitions, mounted filesystems, or LVM/md holders before
        touching it — this prevents overwriting an OS drive if PCIe enumeration
        order differs from the config list.  Only bare, unpartitioned block devices
        are exercised.  Runs a 30-second FIO random-write benchmark with 4KB blocks,
        4 parallel jobs, queue depth 256, ``--direct=1``, and asserts IOPS meets or
        exceeds the ``min_rand_write_iops`` floor selected by
        ``storage_thresholds_for()`` (per-model regex map under
        ``storage.model_thresholds``, falling back to the top-level key).
        """
        criteria(
            "PASS if: random write IOPS >= per-model min_rand_write_iops for this device",
            "FAIL if: measured IOPS is below the threshold",
            "SKIP if: no NVMe devices configured, or device has partitions/mountpoints "
                      "(WRITE-UNSAFE guard triggered), or threshold not configured "
                      "for this device model",
        )
        if nvme_device is None:
            pytest.skip("No NVMe devices configured in storage.nvme_devices")
        # Safety guard: skip devices that are mounted, partitioned, or have LVM/md holders.
        # This prevents FIO from overwriting an OS disk when enumeration order drifts.
        assert_write_safe(ssh, nvme_device)
        thr = storage_thresholds_for(config, ssh, nvme_device)
        min_iops = thr.get("min_rand_write_iops")
        if not min_iops:
            pytest.skip(
                f"min_rand_write_iops not configured for {nvme_device} "
                f"(model={thr.get('_model') or '<unknown>'})"
            )
        logger.info(
            "Random write [%s] model=%r matched=%r threshold=%d IOPS",
            nvme_device, thr.get("_model"), thr.get("_matched"), min_iops,
        )
        iops = self._fio_rand(ssh, "randwrite", nvme_device)
        logger.info("Random write [%s]: %.0f IOPS (threshold: %d IOPS)",
                    nvme_device, iops, min_iops)
        assert iops > 0, f"FIO random write on {nvme_device} returned 0 IOPS — check fio output log"
        assert iops >= min_iops, (
            f"Random write {nvme_device}: {iops:.0f} IOPS < threshold {min_iops} IOPS"
        )


