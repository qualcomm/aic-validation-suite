# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""STOR-002: Sequential Read/Write Performance — per NVMe device."""
import re
import logging
import pytest

from tests.storage._storage_common import assert_write_safe, storage_thresholds_for

logger = logging.getLogger(__name__)


def _parse_fio_bw(output: str) -> float:
    """Parse FIO bandwidth in MB/s from group_reporting output."""
    # Format 1: Summary line — "BW=3125MiB/s" or "bw=13.4GiB/s"
    for pattern in [
        r"BW=(\d+(?:\.\d+)?)MiB/s",
        r"BW=(\d+(?:\.\d+)?)MB/s",
        r"bw=(\d+(?:\.\d+)?)\s*MiB/s",
        r"bw=(\d+(?:\.\d+)?)\s*MB/s",
    ]:
        m = re.search(pattern, output, re.IGNORECASE)
        if m:
            return float(m.group(1))
    # GiB/s (very fast NVMe devices report in GiB/s)
    for pattern in [
        r"BW=(\d+(?:\.\d+)?)GiB/s",
        r"bw=(\d+(?:\.\d+)?)\s*GiB/s",
    ]:
        m = re.search(pattern, output, re.IGNORECASE)
        if m:
            return float(m.group(1)) * 1024
    # GB/s
    for pattern in [
        r"BW=(\d+(?:\.\d+)?)GB/s",
        r"bw=(\d+(?:\.\d+)?)\s*GB/s",
    ]:
        m = re.search(pattern, output, re.IGNORECASE)
        if m:
            return float(m.group(1)) * 1000
    # Format 2: Stats line (--output-format=normal) — "bw (  MiB/s): min=X, max=Y, avg=Z"
    m = re.search(r"bw\s*\(\s*MiB/s\).*?avg=\s*(\d+(?:\.\d+)?)", output)
    if m:
        return float(m.group(1))
    m = re.search(r"bw\s*\(\s*GiB/s\).*?avg=\s*(\d+(?:\.\d+)?)", output)
    if m:
        return float(m.group(1)) * 1024
    m = re.search(r"bw\s*\(\s*KiB/s\).*?avg=\s*(\d+(?:\.\d+)?)", output)
    if m:
        return float(m.group(1)) / 1024
    # kB/s fallback
    m = re.search(r"BW=(\d+(?:\.\d+)?)KiB/s", output, re.IGNORECASE)
    if m:
        return float(m.group(1)) / 1024
    return 0.0


@pytest.mark.storage
@pytest.mark.slow
class TestStorageSequential:
    """STOR-002: Sequential read/write performance via FIO."""

    def _fio_seq(self, ssh, rw: str, dev: str, log_dir, timeout=180) -> float:
        """Run FIO sequential test and return bandwidth in MB/s.

        Uses the device path (dev) directly for block-device targets (e.g.
        /dev/nvme0n1 with --direct=1) or a temp file for filesystem targets.

        ``--offset=8G`` skips the first 8 GiB of the namespace.  Some NVMe FTLs
        return zero-fill from cache for unwritten LBAs, so reads at LBA 0 can
        report a slower (mapped) region than the steady-state plateau further
        into the namespace.  Starting past that transition gives a stable
        state-independent measurement that matches how the ``min_seq_read_mbps``
        / ``min_seq_write_mbps`` thresholds in ``common_config.yaml`` were
        calibrated (the pre-create step is also offset so the read benchmark
        exercises the same LBA range that was just written).
        """
        is_block_dev = dev.startswith("/dev/")
        if is_block_dev:
            target = dev
            direct_flag = "--direct=1"
            # Block devices do not need a pre-created file; fio writes to the raw device
            pre_create = False
        else:
            # Filesystem/tmp path: create a temp file
            target = dev if "/" in dev and not dev.startswith("/dev/") else "/tmp/fio_seq_test"
            direct_flag = ""
            pre_create = rw == "read"

        # Remove any leftover file from previous runs (may be owned by root)
        if not is_block_dev:
            ssh.run_command(f"rm -f {target}", sudo=True, timeout=10)
        # Pre-create file for read tests on filesystem paths
        if pre_create:
            ssh.run_command(
                f"fio --name=precreate --filename={target} "
                f"--offset=8G --size=2G --rw=write --bs=1M {direct_flag} --ioengine=libaio "
                f"--iodepth=16 --numjobs=1 2>&1",
                sudo=True, timeout=120
            )
        cmd = (
            f"fio --name=seq-{rw} --filename={target} "
            f"{direct_flag} --rw={rw} --bs=128k --ioengine=libaio "
            f"--iodepth=32 --numjobs=4 --offset=8G --size=2G --runtime=30 "
            f"--time_based --group_reporting 2>&1"
        )
        logger.info("FIO sequential target: %s (%s)", target,
                    "block device" if is_block_dev else "filesystem")
        try:
            rc, out, _ = ssh.run_command(cmd, sudo=True, timeout=timeout)
            logger.info("fio seq-%s rc=%d, output length=%d", rw, rc, len(out))
            if rc != 0 and not out.strip():
                logger.error("fio failed with no output (rc=%d) — is fio installed?", rc)
            elif rc != 0:
                logger.error("fio failed (rc=%d):\n%s", rc, out[-500:])
            bw = _parse_fio_bw(out)
            if bw == 0.0 and out:
                logger.warning("Parser returned 0 — raw output (last 1000 chars):\n%s", out[-1000:])
            return bw
        finally:
            if not is_block_dev:
                ssh.run_command(f"rm -f {target}", sudo=True, timeout=10)

    @pytest.mark.tc_id("STORAGE-020")
    @pytest.mark.server_sanity
    def test_sequential_write_performance(self, ssh, config, log_dir, criteria, nvme_device):
        """Sequential write bandwidth meets minimum threshold — one instance per NVMe device.

        Validation: Calls the write-safety guard (``assert_write_safe``) to confirm
        the device has no partitions, mounted filesystems, or LVM/md holders before
        touching it — this prevents overwriting an OS drive if PCIe enumeration
        order differs from the config list.  Only bare, unpartitioned block devices
        are exercised.  Runs a 30-second FIO sequential-write benchmark with 128KB
        blocks, 4 parallel jobs, and a queue depth of 32, then asserts the reported
        bandwidth meets or exceeds the ``min_seq_write_mbps`` floor selected by
        ``storage_thresholds_for()`` (per-model regex map under
        ``storage.model_thresholds``, falling back to the top-level key).
        """
        criteria(
            "PASS if: sequential write bandwidth >= per-model min_seq_write_mbps for this device",
            "FAIL if: measured bandwidth is below the threshold",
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
        min_mbps = thr.get("min_seq_write_mbps")
        if not min_mbps:
            pytest.skip(
                f"min_seq_write_mbps not configured for {nvme_device} "
                f"(model={thr.get('_model') or '<unknown>'})"
            )
        logger.info(
            "Sequential write [%s] model=%r matched=%r threshold=%d MB/s",
            nvme_device, thr.get("_model"), thr.get("_matched"), min_mbps,
        )
        bw = self._fio_seq(ssh, "write", nvme_device, log_dir)
        logger.info("Sequential write [%s]: %.0f MB/s (threshold: %d MB/s)",
                    nvme_device, bw, min_mbps)
        assert bw > 0, f"FIO sequential write on {nvme_device} returned 0 MB/s — check fio output log"
        assert bw >= min_mbps, \
            f"Sequential write {nvme_device}: {bw:.0f} MB/s < threshold {min_mbps} MB/s"

    @pytest.mark.tc_id("STORAGE-021")
    @pytest.mark.server_sanity
    def test_sequential_read_performance(self, ssh, config, log_dir, criteria, nvme_device):
        """Sequential read bandwidth meets minimum threshold — one instance per NVMe device.

        Validation: Runs a 30-second FIO sequential-read benchmark with 128KB
        blocks, 4 parallel jobs, and a queue depth of 32 against the parametrized
        NVMe block device with ``--direct=1`` (O_DIRECT, bypassing the OS page
        cache).  For raw block devices no pre-created file is needed — fio reads
        directly from the device.  Parses the reported bandwidth in MB/s and
        asserts it meets or exceeds the ``min_seq_read_mbps`` floor selected by
        ``storage_thresholds_for()`` (per-model regex map under
        ``storage.model_thresholds``, falling back to the top-level key).
        Read tests are non-destructive and do not require a write-safety guard.
        """
        criteria(
            "PASS if: sequential read bandwidth >= per-model min_seq_read_mbps for this device",
            "FAIL if: measured bandwidth is below the threshold",
            "SKIP if: no NVMe devices configured, or threshold not configured "
            "for this device model",
        )
        if nvme_device is None:
            pytest.skip("No NVMe devices configured in storage.nvme_devices")
        thr = storage_thresholds_for(config, ssh, nvme_device)
        min_mbps = thr.get("min_seq_read_mbps")
        if not min_mbps:
            pytest.skip(
                f"min_seq_read_mbps not configured for {nvme_device} "
                f"(model={thr.get('_model') or '<unknown>'})"
            )
        logger.info(
            "Sequential read [%s] model=%r matched=%r threshold=%d MB/s",
            nvme_device, thr.get("_model"), thr.get("_matched"), min_mbps,
        )
        bw = self._fio_seq(ssh, "read", nvme_device, log_dir)
        logger.info("Sequential read [%s]: %.0f MB/s (threshold: %d MB/s)",
                    nvme_device, bw, min_mbps)
        assert bw > 0, f"FIO sequential read on {nvme_device} returned 0 MB/s — check fio output log"
        assert bw >= min_mbps, \
            f"Sequential read {nvme_device}: {bw:.0f} MB/s < threshold {min_mbps} MB/s"


