# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""Shared helpers for storage tests."""
import logging
import re

import pytest

logger = logging.getLogger(__name__)


def _lsblk_is_bare(ssh, dev: str) -> bool:
    """Return True if ``dev`` is a bare block device — no partitions, no
    mountpoints, no filesystem, no LVM/md holders.

    Uses the same ``lsblk -nro NAME,TYPE,MOUNTPOINT,FSTYPE`` signal as
    ``assert_write_safe``, so any device that returns True here will also
    pass the write-safety guard.
    """
    rc, out, _ = ssh.run_command(
        f"lsblk -nro NAME,TYPE,MOUNTPOINT,FSTYPE {dev} 2>/dev/null",
        sudo=True,
    )
    lines = [line for line in out.splitlines() if line.strip()]
    if rc != 0 or not lines:
        return False
    if len(lines) > 1:
        return False
    if len(lines[0].split()) > 2:
        return False
    return True


def _nvme_model(ssh, dev: str) -> str:
    """Return the vendor/model string for ``dev`` (e.g. ``PASCARI DP20AH...``),
    or empty string if it can't be determined.  Uses ``lsblk -dno MODEL``
    which is authoritative for NVMe namespace nodes on Linux.
    """
    rc, out, _ = ssh.run_command(
        f"lsblk -dno MODEL {dev} 2>/dev/null", sudo=True,
    )
    if rc != 0:
        return ""
    return out.strip()


_STORAGE_THRESHOLD_KEYS = (
    "min_rand_read_iops",
    "min_rand_write_iops",
    "min_seq_read_mbps",
    "min_seq_write_mbps",
)


def storage_thresholds_for(config, ssh, dev: str) -> dict:
    """Return the four storage performance thresholds for ``dev``.

    Different NVMe families ship with very different steady-state ceilings —
    a datacenter U.2 drive and an M.2 boot drive both light up as "NVMe" but
    differ by a factor of 4x on random IOPS.  A single set of top-level
    ``storage.min_*`` values therefore over- or under-shoots one family or
    the other on any DUT that mixes them.

    Resolution order:

      1. Walk ``config['storage']['model_thresholds']`` in insertion order.
         The first regex whose ``re.search`` matches the device's MODEL
         string (from ``_nvme_model``) wins; case-insensitive.  Any of the
         four threshold keys missing from the winning row falls through to
         the top-level ``storage.min_*`` value.

      2. If no regex matches (or ``model_thresholds`` is absent), all four
         values come from the top-level ``storage.min_*`` keys.

      3. A key missing from both the winning row AND the top-level fallback
         is returned as ``None`` — the caller then ``pytest.skip``s,
         matching today's "threshold not configured" behavior.

    The returned dict always has the four keys in ``_STORAGE_THRESHOLD_KEYS``.
    Also stashes ``_model`` (the raw MODEL string, empty if lookup failed)
    and ``_matched`` (the regex that won, or ``None`` for the fallback path)
    for logging by the caller.
    """
    storage = config.get("storage", {}) or {}
    model = _nvme_model(ssh, dev)
    fallback = {k: storage.get(k) for k in _STORAGE_THRESHOLD_KEYS}

    matched_regex = None
    winning = {}
    for regex, values in (storage.get("model_thresholds") or {}).items():
        try:
            if re.search(regex, model, re.IGNORECASE):
                matched_regex = regex
                winning = values or {}
                break
        except re.error as exc:
            logger.warning(
                "storage_thresholds_for: invalid model regex %r: %s", regex, exc,
            )

    result = {}
    for key in _STORAGE_THRESHOLD_KEYS:
        result[key] = winning.get(key, fallback.get(key)) if winning else fallback.get(key)
    result["_model"] = model
    result["_matched"] = matched_regex
    return result


def discover_data_nvme_devices(ssh, model_allow: str = None) -> list:
    """Return a list of ``/dev/nvmeXnY`` paths that are safe to benchmark.

    A device qualifies when:
      * it is a bare block device (no partitions, no mounts, no LVM/md
        holders — the same rule ``assert_write_safe`` applies), and
      * its vendor/model string matches ``model_allow`` (regex,
        case-insensitive) when that argument is set.

    The model filter guards against a "bare but not-a-data-drive" case
    seen in the field: a spare/unused OS-family drive (e.g. Samsung M.2
    boot pool member) that happens to have no partitions on this DUT
    would otherwise be included and benchmarked.

    Enumerates namespaces with ``lsblk -dnp -o NAME`` and filters to
    ``/dev/nvme*n*`` entries.  Returns ``[]`` on any failure — the caller
    then parametrizes with a single ``None`` id and each test skips
    cleanly, so this never fails collection.
    """
    try:
        rc, out, _ = ssh.run_command(
            "lsblk -dnp -o NAME 2>/dev/null", sudo=True,
        )
    except Exception as exc:  # noqa: BLE001 — best-effort discovery
        logger.warning("discover_data_nvme_devices: lsblk failed: %s", exc)
        return []
    if rc != 0:
        return []

    allow_re = re.compile(model_allow, re.IGNORECASE) if model_allow else None
    eligible = []
    for line in out.splitlines():
        dev = line.strip()
        if not dev.startswith("/dev/nvme"):
            continue
        # Skip controller nodes; want namespace nodes like /dev/nvme0n1
        if "n" not in dev.rsplit("/", 1)[-1][4:]:
            continue
        if not _lsblk_is_bare(ssh, dev):
            continue
        if allow_re is not None:
            model = _nvme_model(ssh, dev)
            if not allow_re.search(model):
                logger.info(
                    "discover_data_nvme_devices: %s (%s) excluded by model_allow=%r",
                    dev, model or "<unknown>", model_allow,
                )
                continue
        eligible.append(dev)
    return eligible


def assert_write_safe(ssh, dev: str) -> None:
    """Skip the calling test unless ``dev`` is a bare, unpartitioned, unmounted
    raw block device safe for destructive fio write benchmarks.

    Why this guard is necessary
    ---------------------------
    FIO raw-device write tests (``--direct=1 --rw=write/randwrite --filename=DEV``)
    overwrite the raw device from the first sector — they will destroy any
    partition table, filesystem, or LVM physical volume on the device without
    warning.  The ``storage.nvme_devices`` config list is per-unit and can drift
    from reality as PCIe enumeration order varies between units.  On at least one
    sample server the config listed ``/dev/nvme0n1`` as a data drive while it was
    actually the OS boot disk (holding ``/boot``, ``/boot/efi``, and the root LVM).

    Detection logic
    ---------------
    ``lsblk -nro NAME,TYPE,MOUNTPOINT,FSTYPE <dev>`` emits one line for the disk
    itself, plus one line per child (partition, LVM PV, md member, …).  Any line
    beyond the first means the device has children; any column past TYPE containing
    a value means a mountpoint or filesystem type is present.  Either condition
    makes the device write-unsafe.

    Examples observed on the live server (10.45.73.142):

    UNSAFE — OS boot disk (5 lines: disk + 3 partitions + LVM LV)::

        nvme0n1  disk
        nvme0n1p1  part  /boot/efi  vfat
        nvme0n1p2  part  /boot  ext4
        nvme0n1p3  part    LVM2_member
        ubuntu--vg-ubuntu--lv  lvm  /

    SAFE — bare PASCARI data drive (1 line, no mountpoint, no fstype)::

        nvme1n1  disk
    """
    rc, out, _ = ssh.run_command(
        f"lsblk -nro NAME,TYPE,MOUNTPOINT,FSTYPE {dev} 2>/dev/null",
        sudo=True,
    )
    lines = [line for line in out.splitlines() if line.strip()]
    if rc != 0 or not lines:
        pytest.skip(f"{dev}: device not present or not a block device — skipping write test")

    # More than one line means partitions or holders exist.
    if len(lines) > 1:
        pytest.skip(
            f"{dev}: WRITE-UNSAFE — device has partitions or LVM/md holders; "
            f"refusing destructive write benchmark"
        )
    # A single line with more than 2 fields means a mountpoint or fstype is present
    # on the bare disk itself (unusual but possible for whole-disk filesystems).
    if len(lines[0].split()) > 2:
        pytest.skip(
            f"{dev}: WRITE-UNSAFE — device appears mounted or has a filesystem; "
            f"refusing destructive write benchmark"
        )
