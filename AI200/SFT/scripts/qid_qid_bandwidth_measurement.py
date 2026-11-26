#!/usr/bin/env python3
# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""
QID-to-QID Bandwidth Measurement
==================================
Measures P2P bandwidth between QID pairs grouped by PCIe topology level.

Grouping levels
  L1  cluster-local: pairs within the same L1 switch (same cluster)
      Example QIDs [0,1,2,3,4,5]: pairs 0→1, 1→2, 2→3, 3→4, 4→5, 5→0

  L2  cross-cluster, card-level: pairs spanning clusters on the same card
      Example 4 clusters [0-5],[6-11],[12-17],[18-23]:
        pos 0: 0→6,  6→12, 12→18, 18→0
        pos 1: 1→7,  7→13, 13→19, 19→1
        ...

Execution modes
  parallel    All pairs in a group run simultaneously (default)
  sequential  Pairs run one at a time

Usage:
  sudo python3 qid_qid_bandwidth_measurement.py --level L1
  sudo python3 qid_qid_bandwidth_measurement.py --level L2 --mode sequential
  sudo python3 qid_qid_bandwidth_measurement.py --level L1 --repeat 3 --time 60
"""

import argparse
import csv
import datetime
import logging
import os
import re
import shlex
import struct
import subprocess
import sys
import threading
from collections import namedtuple
from concurrent.futures import ThreadPoolExecutor, as_completed
from io import StringIO
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# ---------------------------------------------------------------------------
# Optional imports
# ---------------------------------------------------------------------------
# mq_stats is inlined below — always available
MQ_STATS_AVAILABLE = True

try:
    from qaic_utils import setup_mq_for_test
    QAIC_UTILS_AVAILABLE = True
except ImportError:
    QAIC_UTILS_AVAILABLE = False

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
DEFAULT_QAIC_RUNNER = "/opt/qti-aic/exec/qaic-runner"
DEFAULT_TEST_DATA   = ("/opt/qti-aic/test-data/aic200/v3/qaic-compute-networks"
                       "/factory-workload-bin/2c-p2p-bw")
DEFAULT_QAIC_UTIL   = "/opt/qti-aic/tools/qaic-util -q"
DEFAULT_CSV         = "qid_bandwidth_results.csv"
TMP_DIR             = "/tmp"

# PCI BDF with domain: XXXX:XX:XX.X
_RE_BDF = re.compile(r'[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9a-fA-F]')
# Root complex label in sysfs symlink: pciXXXX:XX
_RE_RC  = re.compile(r'pci([0-9a-fA-F]{4}:[0-9a-fA-F]{2})')


# ---------------------------------------------------------------------------
# MQ Stats  (inlined from mq_stats.py)
# Extracts bandwidth stats from output binaries of qaic-compute MQ test.
# ---------------------------------------------------------------------------

_MQ_FREQ_MS = 19200  # timer frequency in counts per millisecond

_DeviceInfo = namedtuple('DeviceInfo',
                         'start_time end_time data_len dir port_type partition_id')
_TimingInfo = namedtuple('TimingInfo',
                         'direction start_count end_count data_size')


def _extract_bin_files(bin_paths: tuple, device_info_list: list) -> None:
    """Parse each .bin file and append a _DeviceInfo entry."""
    for file_path in bin_paths:
        with open(os.path.join(TMP_DIR, file_path), "rb") as fh:
            cycle_count_bin  = fh.read(8)
            elapsed_time_bin = fh.read(8)
            size_bin         = fh.read(8)
            dir_bin          = fh.read(1)
            port_bin         = fh.read(1)
            p_id             = fh.read(1)

        time_start = int.from_bytes(cycle_count_bin,  "little")
        time_end   = int.from_bytes(elapsed_time_bin, "little")
        direction  = int.from_bytes(dir_bin,          "little")
        port       = int.from_bytes(port_bin,         "little")
        size       = int.from_bytes(size_bin,         "little")
        total_size = size * 16
        pt_id      = int.from_bytes(p_id,             "little")

        device_info_list.append(
            _DeviceInfo(time_start, time_end, total_size, direction, port, pt_id)
        )


def _calc_start_end_counts(device_info_list: list, timing_info_list: list) -> None:
    """Derive directional timing entries from device info."""
    for di in device_info_list:
        if di.port_type == 0:          # P2P
            direction = '1->0' if di.partition_id == 0 else '0->1'
            timing_info_list.append(
                _TimingInfo(direction, di.start_time, di.end_time, di.data_len)
            )
        elif di.port_type == 1:        # MQTH
            if di.partition_id == 0 and di.start_time != 0:
                timing_info_list.append(
                    _TimingInfo('0->1', di.start_time, di.end_time, di.data_len)
                )
            elif di.partition_id == 1 and di.end_time != 0:
                t = timing_info_list[0]
                timing_info_list[0] = t._replace(end_count=di.end_time)
            elif di.partition_id == 0 and di.end_time != 0:
                timing_info_list.append(
                    _TimingInfo('1->0', di.start_time, di.end_time, di.data_len)
                )
            elif di.partition_id == 1 and di.start_time != 0:
                t = timing_info_list[1]
                timing_info_list[1] = t._replace(start_count=di.start_time)


def _print_bw(timing_info_list: list) -> None:
    """Print bandwidth values to stdout (captured by caller)."""
    print("MQ BW values")
    for ti in timing_info_list:
        cycle_count     = abs(ti.start_count - ti.end_count)
        elapsed_time_ms = cycle_count / _MQ_FREQ_MS
        if elapsed_time_ms > 0:
            bw = ti.data_size / (elapsed_time_ms * 1_000_000)
            print(ti.direction, " BW: ", f"{bw:.2f}", "GB/s")


def mq_stats_wrapper(bin_path: str) -> None:
    """
    Entry point (mirrors mq_stats.mq_stats_wrapper).
    bin_path: space-separated list of .bin filenames (names only; files in /tmp/).
    """
    file_names = tuple(bin_path.split())
    device_info_list: list = []
    timing_info_list: list = []

    _extract_bin_files(file_names, device_info_list)
    _calc_start_end_counts(device_info_list, timing_info_list)
    _print_bw(timing_info_list)

    for fn in file_names:
        try:
            os.remove(os.path.join(TMP_DIR, fn))
        except FileNotFoundError:
            pass


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

def setup_logging(logs_dir: str) -> str:
    os.makedirs(logs_dir, exist_ok=True)
    ts       = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d_%H%M%S")
    log_path = os.path.join(logs_dir, f"qid_bw_{ts}.log")
    logger   = logging.getLogger("qid_bw")
    logger.setLevel(logging.DEBUG)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s",
                            datefmt="%Y-%m-%d %H:%M:%S")
    fh = logging.FileHandler(log_path)
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(fmt)
    ch = logging.StreamHandler()
    ch.setLevel(logging.INFO)
    ch.setFormatter(fmt)
    logger.addHandler(fh)
    logger.addHandler(ch)
    return log_path


def get_logger() -> logging.Logger:
    return logging.getLogger("qid_bw")


# ---------------------------------------------------------------------------
# Device discovery
# ---------------------------------------------------------------------------

def _sysfs_pci_path(bdf: str) -> Tuple[Optional[str], List[str]]:
    """Read /sys/bus/pci/devices/<bdf> symlink → full PCI hierarchy."""
    for candidate in (bdf, bdf.split(":", 1)[-1]):
        try:
            target = os.readlink(f"/sys/bus/pci/devices/{candidate}")
            break
        except OSError:
            continue
    else:
        return None, []
    rc_m = _RE_RC.search(target)
    return (rc_m.group(1) if rc_m else None), _RE_BDF.findall(target)


def _pci_hierarchy(root_complex: Optional[str], path: List[str]) -> Dict[str, Any]:
    """
    Map path components to named PCIe levels (depth-independent).
      path[-3]  L1 upstream  → cluster
      path[-5]  L2 upstream  → card
      path[-7]  L3 upstream
    """
    n = len(path)
    def at(neg_idx: int) -> Optional[str]:
        pos = n + neg_idx
        return path[pos] if 0 <= pos < n else None
    return {
        "l3_up":      at(-7),
        "l2_up":      at(-5),
        "l1_up":      at(-3),
        "device":     at(-1),
        "path_depth": n,
    }


def _parse_qaic_devices(output: str) -> List[Dict[str, Any]]:
    """Parse `qaic-util -q` output → list of {qid, bdf, status}."""
    _re_qid    = re.compile(r'^QID\s+(\d+)\s*$')
    _re_pci    = re.compile(
        r'PCI\s+Address\s*:\s*([0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9a-fA-F])',
        re.IGNORECASE,
    )
    _re_status = re.compile(r'^Status\s*:\s*(\S+)', re.IGNORECASE)

    devices: List[Dict[str, Any]] = []
    current: Optional[Dict[str, Any]] = None

    for line in output.splitlines():
        stripped = line.strip()
        m = _re_qid.match(stripped)
        if m:
            if current is not None:
                devices.append(current)
            current = {"qid": int(m.group(1)), "bdf": None, "status": None}
            continue
        if current is None:
            continue
        m = _re_pci.search(stripped)
        if m:
            current["bdf"] = m.group(1)
            continue
        m = _re_status.match(stripped)
        if m:
            current["status"] = m.group(1).lower()

    if current is not None:
        devices.append(current)
    return devices


def discover_ready_devices(qaic_util_cmd: str) -> List[Dict[str, Any]]:
    """
    Run qaic-util, parse output, enrich each ready device with PCI hierarchy.
    Returns list of dicts: {qid, bdf, status, hier}.
    """
    log = get_logger()
    log.info(f"[Discovery] Running: {qaic_util_cmd}")
    try:
        result = subprocess.run(
            shlex.split(qaic_util_cmd), shell=False, capture_output=True, text=True, timeout=60
        )
        output = result.stdout
    except Exception as exc:
        raise RuntimeError(f"Failed to run '{qaic_util_cmd}': {exc}") from exc

    all_devices = _parse_qaic_devices(output)
    ready = [d for d in all_devices if d["status"] == "ready" and d["bdf"] is not None]

    log.info(f"[Discovery] {len(all_devices)} total device(s), {len(ready)} Ready.")
    if not ready:
        raise RuntimeError(
            f"No Ready devices found from '{qaic_util_cmd}'. "
            "Ensure devices are powered on and the driver is loaded."
        )

    for dev in ready:
        rc, path = _sysfs_pci_path(dev["bdf"])
        dev["hier"] = _pci_hierarchy(rc, path)

    log.info("[Discovery] Ready QIDs:")
    for dev in sorted(ready, key=lambda d: d["qid"]):
        h = dev["hier"]
        log.info(f"  QID {dev['qid']:4d}  BDF={dev['bdf']}  depth={h['path_depth']}"
                 f"  L1={h['l1_up']}  L2={h['l2_up']}  L3={h['l3_up']}")

    return ready


# ---------------------------------------------------------------------------
# QID pair group formation
# ---------------------------------------------------------------------------

def form_l1_groups(
    ready: List[Dict[str, Any]],
    pair_mode: str = "ring",
) -> List[Dict[str, Any]]:
    """
    L1 (cluster-local): form QID pairs within each L1 switch (cluster).

    pair_mode='ring'     circular ring (default):
      QIDs [0,1,2,3,4,5] → (0,1), (1,2), (2,3), (3,4), (4,5), (5,0)

    pair_mode='adjacent' non-overlapping adjacent pairs:
      QIDs [0,1,2,3,4,5] → (0,1), (2,3), (4,5)
      (if odd count, the last QID is unused)

    Returns list of group dicts:
      {level, card_num, card_bdf, cluster_num, switch_bdf, qids, pairs}
    """
    log = get_logger()
    l2_to_l1: Dict[str, Dict[str, List[int]]] = {}
    for dev in ready:
        l1 = dev["hier"].get("l1_up")
        l2 = dev["hier"].get("l2_up")
        if not l1:
            log.warning(f"  QID {dev['qid']} has no L1 switch "
                        f"(depth={dev['hier']['path_depth']}). Skipping.")
            continue
        l2_key = l2 if l2 else "no_l2"
        l2_to_l1.setdefault(l2_key, {}).setdefault(l1, []).append(dev["qid"])

    groups = []
    for card_num, l2_bdf in enumerate(sorted(l2_to_l1.keys())):
        clusters = l2_to_l1[l2_bdf]
        for cluster_num, l1_bdf in enumerate(sorted(clusters.keys())):
            sorted_qids = sorted(clusters[l1_bdf])
            n = len(sorted_qids)
            if n < 2:
                log.warning(f"  Card {card_num} Cluster {cluster_num} "
                            f"(L1={l1_bdf}): only {n} QID — need ≥ 2. Skipping.")
                continue

            if pair_mode == "adjacent":
                # Round 1 — even-start non-overlapping: (0,1),(2,3),(4,5)
                # Each QID appears exactly once → safe to run in parallel.
                round1 = [
                    (sorted_qids[i], sorted_qids[i + 1])
                    for i in range(0, n - 1, 2)
                ]
                # Round 2 — odd-start non-overlapping (missing from ring): (1,2),(3,4),(5,0)
                # Each QID appears exactly once → safe to run in parallel.
                round2 = [
                    (sorted_qids[i], sorted_qids[(i + 1) % n])
                    for i in range(1, n, 2)
                ]
                pairs       = round1 + round2
                pair_rounds = [r for r in [round1, round2] if r]
            else:
                # ring (default): (0,1), (1,2), ..., (N-1,0) — single round
                pairs       = [(sorted_qids[i], sorted_qids[(i + 1) % n]) for i in range(n)]
                pair_rounds = [pairs]

            groups.append({
                "level":       "L1",
                "card_num":    card_num,
                "card_bdf":    l2_bdf,
                "cluster_num": cluster_num,
                "switch_bdf":  l1_bdf,
                "qids":        sorted_qids,
                "pairs":       pairs,
                "pair_rounds": pair_rounds,
            })
            log.info(f"  Card {card_num} (L2={l2_bdf})  "
                     f"Cluster {cluster_num} (L1={l1_bdf})  QIDs={sorted_qids}  "
                     f"pair_mode={pair_mode}")
            log.info(f"    Pairs: {pairs}")

    return groups


def form_l2_groups(
    ready: List[Dict[str, Any]],
    pair_mode: str = "ring",
) -> List[Dict[str, Any]]:
    """
    L2 (cross-cluster, card-level): form QID pairs spanning clusters on the same card.

    pair_mode='ring'     circular ring across clusters (default):
      4 clusters, pos 0: 0→6, 6→12, 12→18, 18→0

    pair_mode='adjacent' non-overlapping adjacent cluster pairs:
      4 clusters, pos 0: 0→6, 12→18  (cluster 0↔1, cluster 2↔3)

    Returns list of group dicts:
      {level, card_num, card_bdf, switch_bdf, n_clusters, n_positions, pairs}
    """
    log = get_logger()
    l2_groups: Dict[str, Dict[str, List[int]]] = {}
    for dev in ready:
        l2 = dev["hier"].get("l2_up")
        l1 = dev["hier"].get("l1_up")
        if not l2 or not l1:
            log.warning(f"  QID {dev['qid']} missing L2/L1 switch. Skipping.")
            continue
        l2_groups.setdefault(l2, {}).setdefault(l1, []).append(dev["qid"])

    groups = []
    for card_num, l2_bdf in enumerate(sorted(l2_groups.keys())):
        clusters      = l2_groups[l2_bdf]
        sorted_l1s    = sorted(clusters.keys())
        sorted_clust  = [sorted(clusters[l1]) for l1 in sorted_l1s]
        n_clusters    = len(sorted_clust)
        if n_clusters < 2:
            log.warning(f"  Card {card_num} (L2={l2_bdf}): "
                        f"only {n_clusters} cluster — need ≥ 2. Skipping.")
            continue

        min_size    = min(len(c) for c in sorted_clust)
        all_pairs:  List[Tuple[int, int]] = []
        all_round1: List[Tuple[int, int]] = []
        all_round2: List[Tuple[int, int]] = []

        log.info(f"  Card {card_num} (L2={l2_bdf})  "
                 f"{n_clusters} clusters  {min_size} QIDs/cluster  pair_mode={pair_mode}")

        for pos in range(min_size):
            pos_qids = [c[pos] for c in sorted_clust]
            if pair_mode == "adjacent":
                # Round 1 — even-start cluster pairs: (C0,C1),(C2,C3),...
                # Each cluster appears exactly once → safe to run in parallel.
                r1 = [(pos_qids[j], pos_qids[j + 1])
                      for j in range(0, n_clusters - 1, 2)]
                # Round 2 — odd-start cluster pairs: (C1,C2),(C3,C4),...,(CN-1,C0)
                # Each cluster appears exactly once → safe to run in parallel.
                r2 = [(pos_qids[j], pos_qids[(j + 1) % n_clusters])
                      for j in range(1, n_clusters, 2)]
                all_round1.extend(r1)
                all_round2.extend(r2)
                log.info(f"    pos={pos}  QIDs={pos_qids}  round1={r1}  round2={r2}")
            else:
                # ring (default): C0→C1, C1→C2, ..., CN-1→C0 — single round
                ring_pairs = [(pos_qids[j], pos_qids[(j + 1) % n_clusters])
                              for j in range(n_clusters)]
                all_round1.extend(ring_pairs)
                log.info(f"    pos={pos}  QIDs={pos_qids}  pairs={ring_pairs}")

        if pair_mode == "adjacent":
            all_pairs   = all_round1 + all_round2
            pair_rounds = [r for r in [all_round1, all_round2] if r]
        else:
            all_pairs   = all_round1
            pair_rounds = [all_pairs]

        groups.append({
            "level":        "L2",
            "card_num":     card_num,
            "card_bdf":     l2_bdf,
            "switch_bdf":   l2_bdf,
            "n_clusters":   n_clusters,
            "n_positions":  min_size,
            "pairs":        all_pairs,
            "pair_rounds":  pair_rounds,
        })

    return groups


# ---------------------------------------------------------------------------
# qaic-runner execution
# ---------------------------------------------------------------------------

def run_pair(
    qid_src: int,
    qid_dst: int,
    run_idx: int,
    output_dir: str,
    qaic_runner: str,
    test_data: str,
    run_time: int = 32,
) -> Dict[str, Any]:
    """Run a single qaic-runner command for one QID pair."""
    os.makedirs(output_dir, exist_ok=True)
    cmd = [
        qaic_runner,
        "-D", f"{qid_src}:{qid_dst}",
        "-t", test_data,
        "--write-output-num-samples", "1",
        "-l",
        "--time", str(run_time),
        "--write-output-dir", output_dir,
    ]
    log = get_logger()
    log.info(f"  [{qid_src}→{qid_dst}] run{run_idx}: {' '.join(cmd)}")
    try:
        result = subprocess.run(cmd, capture_output=True, text=True,
                                timeout=run_time + 1000)
        return {
            "src": qid_src, "dst": qid_dst, "run_idx": run_idx,
            "returncode": result.returncode,
            "stdout": result.stdout, "stderr": result.stderr,
            "output_dir": output_dir,
        }
    except subprocess.TimeoutExpired:
        return {"src": qid_src, "dst": qid_dst, "run_idx": run_idx,
                "returncode": -1, "stdout": "", "stderr": "Timeout",
                "output_dir": output_dir}
    except Exception as exc:
        return {"src": qid_src, "dst": qid_dst, "run_idx": run_idx,
                "returncode": -1, "stdout": "", "stderr": str(exc),
                "output_dir": output_dir}


def run_group(
    group: Dict[str, Any],
    run_idx: int,
    logs_dir: str,
    qaic_runner: str,
    test_data: str,
    run_time: int = 32,
    mode: str = "parallel",
) -> List[Dict[str, Any]]:
    """
    Execute all QID pairs in a group.

    mode='parallel'   — all pairs start simultaneously (ThreadPoolExecutor)
    mode='sequential' — pairs run one at a time, in order
    """
    log     = get_logger()
    pairs   = group["pairs"]
    level   = group["level"]
    sw      = group["switch_bdf"]
    card    = group.get("card_num", "?")
    cluster = group.get("cluster_num", "")

    if level == "L1":
        label = f"Card {card}  Cluster {cluster}  (L1={sw})"
    else:
        label = f"Card {card}  (L2={sw})"

    log.info(f"  [{mode.upper()}] {len(pairs)} pair(s)  "
             f"[{label}  run={run_idx + 1}  time={run_time}s]")

    results: List[Dict[str, Any]] = []

    if mode == "parallel":
        # ── Synchronized start gate ───────────────────────────────────────
        # All worker threads are submitted first; each blocks on start_gate.wait().
        # Once all threads are ready, start_gate.set() releases them all at once
        # so every qaic-runner subprocess starts at the same instant.
        start_gate = threading.Event()
        futures_map: Dict = {}

        def _run_pair_gated(src, dst, run_idx, out_dir, qaic_runner, test_data, run_time, gate):
            gate.wait()   # block until all threads are ready
            return run_pair(src, dst, run_idx, out_dir, qaic_runner, test_data, run_time)

        with ThreadPoolExecutor(max_workers=len(pairs)) as executor:
            for src, dst in pairs:
                out_dir = os.path.join(logs_dir, f"{src}_{dst}", f"run{run_idx + 1}")
                future  = executor.submit(
                    _run_pair_gated, src, dst, run_idx + 1, out_dir,
                    qaic_runner, test_data, run_time, start_gate,
                )
                futures_map[future] = (src, dst)

            # All threads are now waiting at the gate — open it simultaneously
            log.info(f"  [PARALLEL] Releasing {len(pairs)} thread(s) simultaneously ...")
            start_gate.set()

            for future in as_completed(futures_map):
                res      = future.result()
                src, dst = futures_map[future]
                if res["returncode"] == 0:
                    log.info(f"    ✓ {src}→{dst}")
                else:
                    log.error(f"    ✗ {src}→{dst}  rc={res['returncode']}  "
                              f"{res['stderr'][:80]}")
                results.append(res)

    else:  # sequential
        for pair_num, (src, dst) in enumerate(pairs, start=1):
            log.info(f"    [{pair_num}/{len(pairs)}] {src}→{dst}")
            out_dir = os.path.join(logs_dir, f"{src}_{dst}", f"run{run_idx + 1}")
            res     = run_pair(src, dst, run_idx + 1, out_dir,
                               qaic_runner, test_data, run_time)
            if res["returncode"] == 0:
                log.info(f"      ✓ done")
            else:
                log.error(f"      ✗ rc={res['returncode']}  {res['stderr'][:80]}")
            results.append(res)

    return results


# ---------------------------------------------------------------------------
# Result processing
# ---------------------------------------------------------------------------

def find_bin_files(folder: str) -> List[str]:
    try:
        return [f for f in os.listdir(folder) if f.endswith(".bin")]
    except Exception:
        return []


def copy_bins_to_tmp(folder: str, bin_files: List[str]) -> None:
    for bf in bin_files:
        src = os.path.join(folder, bf)
        dst = os.path.join(TMP_DIR, bf)
        try:
            with open(src, "rb") as f_src, open(dst, "wb") as f_dst:
                f_dst.write(f_src.read())
        except Exception as exc:
            get_logger().error(f"Error copying {bf}: {exc}")


def capture_bw_output(bin_files_str: str) -> str:
    """Call the inlined mq_stats_wrapper and capture its stdout."""
    old_stdout = sys.stdout
    sys.stdout = buf = StringIO()
    try:
        mq_stats_wrapper(bin_files_str)
        return buf.getvalue()
    except Exception as exc:
        return f"Error: {exc}"
    finally:
        sys.stdout = old_stdout


def parse_bw_numbers(output: str) -> List[float]:
    nums = []
    for line in output.splitlines():
        if "BW:" in line and "GB/s" in line:
            parts = line.split("BW:")
            if len(parts) > 1:
                token = parts[1].strip().replace("GB/s", "").strip()
                if ":" in token:
                    token = token.split(":")[-1].strip()
                try:
                    nums.append(float(token))
                except ValueError:
                    pass
    return nums


def process_pair_results(src: int, dst: int, logs_dir: str) -> Dict[str, Any]:
    """Collect all bandwidth measurements for a QID pair across all runs."""
    pair_dir = os.path.join(logs_dir, f"{src}_{dst}")
    all_bw: List[float] = []

    if not os.path.isdir(pair_dir):
        return {"src": src, "dst": dst, "count": 0, "bw_values": []}

    run_dirs = sorted(
        [os.path.join(pair_dir, d) for d in os.listdir(pair_dir)
         if d.startswith("run") and os.path.isdir(os.path.join(pair_dir, d))]
    )
    if not run_dirs:
        run_dirs = [pair_dir]

    for run_dir in run_dirs:
        bins = find_bin_files(run_dir)
        if not bins:
            continue
        copy_bins_to_tmp(run_dir, bins)
        output = capture_bw_output(" ".join(bins))
        all_bw.extend(parse_bw_numbers(output))

    return {"src": src, "dst": dst, "count": len(all_bw), "bw_values": all_bw}


def write_csv(rows: List[Dict[str, Any]], csv_path: str) -> None:
    """Write summary CSV."""
    log = get_logger()
    fieldnames = [
        "level",        # L1 or L2
        "card_num",     # sequential card number (0-based)
        "card_bdf",     # L2 switch upstream BDF
        "cluster_num",  # cluster number within card (L1 only; blank for L2)
        "switch_bdf",   # L1 upstream BDF (L1) or L2 upstream BDF (L2)
        "src_qid",
        "dst_qid",
        "count",
        "min_gbps",
        "avg_gbps",
        "max_gbps",
        "notes",
    ]
    with open(csv_path, "w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    log.info(f"CSV written: {csv_path}  ({len(rows)} row(s))")


# ---------------------------------------------------------------------------
# Level argument validator
# ---------------------------------------------------------------------------

def _parse_level_qid(value: str) -> str:
    """
    Validate and normalise the --level argument for qid_qid_bandwidth_measurement.

    Accepts any comma-separated combination of L1/L2 (case-insensitive).
    Examples: L1  l2  L1,L2  l2,l1
    Returns the normalised uppercase string, e.g. "L1,L2".
    """
    _VALID = {"L1", "L2"}
    parts = [p.strip().upper() for p in value.split(",") if p.strip()]
    if not parts:
        raise argparse.ArgumentTypeError("--level cannot be empty")
    invalid = [p for p in parts if p not in _VALID]
    if invalid:
        raise argparse.ArgumentTypeError(
            f"Invalid level(s): {invalid}. "
            f"Valid values: {sorted(_VALID)}. "
            f"Combine with comma, e.g. l1,l2"
        )
    return ",".join(dict.fromkeys(parts))   # deduplicate, preserve order


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description="QID-to-QID Bandwidth Measurement"
    )
    parser.add_argument(
        "--level", default="L1,L2", type=_parse_level_qid,
        metavar="{L1|L2|l1|l2|l1,l2|L1,L2|...}",
        help=(
            "Topology level(s) for QID pair grouping (case-insensitive, "
            "comma-separated for multiple):\n"
            "  L1 switch / l1    cluster-local (all QIDs from the same L1 switch)\n"
            "  L2 switch / l2    cross-cluster (one QID per cluster, same card)\n"
            "  l1,l2 / L1,L2    run BOTH L1 and L2 levels"
        ),
    )
    parser.add_argument(
        "--mode", default="parallel", choices=["parallel", "sequential"],
        help=(
            "Execution mode for QID pairs within a group:\n"
            "  parallel    all pairs run simultaneously (default)\n"
            "  sequential  pairs run one at a time"
        ),
    )
    parser.add_argument(
        "--pair-mode", dest="pair_mode", default="ring",
        choices=["ring", "adjacent"],
        help=(
            "Pair formation mode (default: ring):\n"
            "  ring      circular ring across QIDs/clusters\n"
            "            L1: 0→1, 1→2, ..., N-1→0\n"
            "            L2: C0→C1, C1→C2, ..., CN-1→C0 per position\n"
            "  adjacent  non-overlapping adjacent pairs\n"
            "            L1: 0→1, 2→3, 4→5, ...\n"
            "            L2: C0→C1, C2→C3, ... per position"
        ),
    )
    parser.add_argument(
        "--repeat", type=int, default=1,
        help="Number of times to repeat each group run (default: 1)",
    )
    parser.add_argument(
        "--time", type=int, default=32,
        help="Duration in seconds passed to qaic-runner --time (default: 32)",
    )
    parser.add_argument(
        "--qaic-util", dest="qaic_util", default=DEFAULT_QAIC_UTIL,
        help=f"qaic-util command (default: {DEFAULT_QAIC_UTIL})",
    )
    parser.add_argument(
        "--qids", default=None,
        help=(
            "Comma-separated QIDs or ranges to use, e.g. --qids 0,1,4,5 or "
            "--qids 0-23 or --qids 0-7,16-23. Ranges are inclusive on both ends. "
            "If omitted, all ready QIDs are used."
        ),
    )
    parser.add_argument(
        "--qaic-runner", dest="qaic_runner", default=DEFAULT_QAIC_RUNNER,
        help=f"Path to qaic-runner (default: {DEFAULT_QAIC_RUNNER})",
    )
    parser.add_argument(
        "--test-data", dest="test_data", default=DEFAULT_TEST_DATA,
        help=f"Path to qaic-runner test data (default: {DEFAULT_TEST_DATA})",
    )
    parser.add_argument(
        "--logs",
        default=datetime.datetime.now().strftime("qid_bw_logs_%Y%m%d_%H%M%S"),
        help="Log/output directory (default: qid_bw_logs_YYYYMMDD_HHMMSS)",
    )
    parser.add_argument(
        "--csv", default=DEFAULT_CSV,
        help=f"Output CSV filename (default: {DEFAULT_CSV})",
    )
    parser.add_argument(
        "--fastmode", action="store_true",
        help="Skip MQ setup step",
    )
    parser.add_argument(
        "--process-only", action="store_true",
        help="Skip running qaic-runner; only process existing results",
    )
    parser.add_argument(
        "--debug", action="store_true",
        help="Keep temporary output folders after processing",
    )
    args = parser.parse_args()
    # args.level is already normalised to uppercase by _parse_level_qid
    # e.g. "L1", "L2", or "L1,L2"
    levels = args.level.split(",")   # list of active levels

    log_path = setup_logging(args.logs)
    log = get_logger()
    log.info("QID-to-QID Bandwidth Measurement")
    log.info(f"  level={args.level}  mode={args.mode}  pair_mode={args.pair_mode}  "
             f"repeat={args.repeat}  time={args.time}s  logs={args.logs}")
    log.info(f"  Log file: {log_path}")

    # ── Step 1: Discover ready devices ───────────────────────────────────
    log.info("=" * 70)
    log.info("Step 1: Discovering ready QIDs")
    log.info("=" * 70)
    ready = discover_ready_devices(args.qaic_util)

    if args.qids:
        allowed_qids: set = set()
        for part in args.qids.split(","):
            part = part.strip()
            if not part:
                continue
            if "-" in part:
                start, end = part.split("-", 1)
                allowed_qids.update(range(int(start.strip()), int(end.strip()) + 1))
            else:
                allowed_qids.add(int(part))
        unknown = allowed_qids - {d["qid"] for d in ready}
        if unknown:
            log.warning(f"[Discovery] QID(s) {sorted(unknown)} not found or not ready — skipping.")
        ready = [d for d in ready if d["qid"] in allowed_qids]
        log.info(f"[Discovery] Using user-specified QIDs: {sorted(d['qid'] for d in ready)}")
        if not ready:
            raise RuntimeError(
                f"None of the specified QIDs {sorted(allowed_qids)} are ready. "
                "Check QID numbers and device status."
            )

    # ── Step 2: Form QID pair groups (one pass per requested level) ───────
    log.info("=" * 70)
    log.info(f"Step 2: Forming QID pair groups  (level(s): {args.level})")
    log.info("=" * 70)

    groups: List[Dict[str, Any]] = []
    for level in levels:
        log.info(f"  --- {level} switch ---")
        if level == "L1":
            level_groups = form_l1_groups(ready, pair_mode=args.pair_mode)
        else:
            level_groups = form_l2_groups(ready, pair_mode=args.pair_mode)
        log.info(f"  {level} switch: {len(level_groups)} group(s) formed")
        groups.extend(level_groups)

    if not groups:
        log.error(f"No groups could be formed for level(s) {args.level}. "
                  "Check device topology (sysfs path depth).")
        sys.exit(1)

    all_pairs: List[Tuple[int, int]] = []
    for g in groups:
        all_pairs.extend(g["pairs"])
    unique_qids = sorted({q for pair in all_pairs for q in pair})

    log.info(f"  {len(groups)} group(s) formed, "
             f"{len(all_pairs)} total pair(s), "
             f"{len(unique_qids)} unique QID(s): {unique_qids}")

    # ── Step 3: MQ setup ─────────────────────────────────────────────────
    if not args.fastmode and not args.process_only:
        if QAIC_UTILS_AVAILABLE:
            log.info("=" * 70)
            log.info("Step 3: MQ setup")
            log.info("=" * 70)
            log.info(f"  Setting up MQ for QIDs: {unique_qids}")
            ok = setup_mq_for_test(unique_qids, log)
            if not ok:
                log.warning("MQ setup not fully successful — tests may fail.")
        else:
            log.warning("qaic_utils not available — skipping MQ setup.")

    # ── Step 4: Run QID pairs ─────────────────────────────────────────────
    if not args.process_only:
        log.info("=" * 70)
        log.info(f"Step 4: Running QID pairs ({args.mode})")
        log.info("=" * 70)

        # Log all groups before running
        for g_idx, group in enumerate(groups):
            card    = group.get("card_num", "?")
            cluster = group.get("cluster_num", "")
            if group["level"] == "L1":
                log.info(f"\n  Group {g_idx}  Card {card} (L2={group['card_bdf']})  "
                         f"Cluster {cluster} (L1={group['switch_bdf']})")
                log.info(f"    QIDs : {group['qids']}")
            else:
                log.info(f"\n  Group {g_idx}  Card {card} (L2={group['switch_bdf']})  "
                         f"{group['n_clusters']} clusters × {group['n_positions']} positions")
            log.info(f"    Pairs: {group['pairs']}")

        for run_idx in range(args.repeat):
            if args.mode == "parallel":
                # ── L1 groups run first (all simultaneously), then L2 groups ──
                # Within each level, all pairs across all switches of that level
                # are launched with a single start gate so they start at the
                # same instant.  L1 and L2 are NOT mixed.
                for level_name in ["L1", "L2"]:
                    level_groups = [g for g in groups if g["level"] == level_name]
                    if not level_groups:
                        continue

                    # Determine how many rounds are needed (1 for ring, 2 for adjacent)
                    max_rounds = max(len(g["pair_rounds"]) for g in level_groups)

                    for round_idx in range(max_rounds):
                        # Collect pairs for this round from all groups of this level.
                        # Each QID appears at most once per round → safe to run in parallel.
                        round_pairs_flat = [
                            (src, dst,
                             os.path.join(args.logs, f"{src}_{dst}", f"run{run_idx + 1}"))
                            for group in level_groups
                            if round_idx < len(group["pair_rounds"])
                            for src, dst in group["pair_rounds"][round_idx]
                        ]
                        if not round_pairs_flat:
                            continue

                        total = len(round_pairs_flat)
                        log.info(
                            f"\n  [PARALLEL-{level_name} round {round_idx + 1}/{max_rounds}]"
                            f"  run={run_idx + 1}  {len(level_groups)} group(s)"
                            f"  {total} pair(s)  time={args.time}s"
                        )

                        start_gate = threading.Event()
                        futures_map: Dict = {}

                        def _gated_pair(src, dst, ridx, out_dir, gate):
                            gate.wait()
                            return run_pair(src, dst, ridx, out_dir,
                                            args.qaic_runner, args.test_data, args.time)

                        with ThreadPoolExecutor(max_workers=total) as executor:
                            for src, dst, out_dir in round_pairs_flat:
                                future = executor.submit(
                                    _gated_pair, src, dst, run_idx + 1, out_dir, start_gate
                                )
                                futures_map[future] = (src, dst)

                            log.info(
                                f"  [PARALLEL-{level_name} round {round_idx + 1}]"
                                f" Releasing {total} thread(s) simultaneously ..."
                            )
                            start_gate.set()

                            for future in as_completed(futures_map):
                                res      = future.result()
                                src, dst = futures_map[future]
                                if res["returncode"] == 0:
                                    log.info(f"    ✓ {src}→{dst}")
                                else:
                                    log.error(f"    ✗ {src}→{dst}  rc={res['returncode']}  "
                                              f"{res['stderr'][:80]}")
            else:
                # Sequential: run each group one at a time
                for group in groups:
                    run_group(
                        group, run_idx, args.logs,
                        args.qaic_runner, args.test_data,
                        args.time, args.mode,
                    )

        log.info("\nAll groups completed.")

    # ── Step 5: Process results ───────────────────────────────────────────
    log.info("=" * 70)
    log.info("Step 5: Processing bandwidth results")
    log.info("=" * 70)

    csv_rows: List[Dict[str, Any]] = []

    for group in groups:
        card    = group.get("card_num", "")
        cluster = group.get("cluster_num", "")
        for src, dst in group["pairs"]:
            res = process_pair_results(src, dst, args.logs)
            bw  = res["bw_values"]
            base = {
                "level":       group["level"],
                "card_num":    card,
                "card_bdf":    group.get("card_bdf", group["switch_bdf"]),
                "cluster_num": cluster,
                "switch_bdf":  group["switch_bdf"],
                "src_qid":     src,
                "dst_qid":     dst,
            }
            if bw:
                row = {**base,
                       "count":    len(bw),
                       "min_gbps": f"{min(bw):.2f}",
                       "avg_gbps": f"{sum(bw)/len(bw):.2f}",
                       "max_gbps": f"{max(bw):.2f}",
                       "notes":    ""}
                log.info(f"  Card {card} Cluster {cluster}  {src}→{dst}"
                         f"  min={min(bw):.2f}  avg={sum(bw)/len(bw):.2f}"
                         f"  max={max(bw):.2f}  GB/s")
            else:
                row = {**base,
                       "count":    0,
                       "min_gbps": "",
                       "avg_gbps": "",
                       "max_gbps": "",
                       "notes":    "No bandwidth data"}
                log.warning(f"  Card {card} Cluster {cluster}  {src}→{dst}  No bandwidth data")
            csv_rows.append(row)

    csv_path = os.path.join(args.logs, args.csv)
    write_csv(csv_rows, csv_path)

    # ── Summary ───────────────────────────────────────────────────────────
    log.info("=" * 70)
    log.info("Summary")
    log.info("=" * 70)
    log.info(f"  Level          : {args.level}")
    log.info(f"  Mode           : {args.mode}")
    log.info(f"  Pair mode      : {args.pair_mode}")
    log.info(f"  Groups formed  : {len(groups)}")
    log.info(f"  Total pairs    : {len(all_pairs)}")
    log.info(f"  Repeat count   : {args.repeat}")
    log.info(f"  Run time (s)   : {args.time}")
    log.info(f"  CSV output     : {csv_path}")
    log.info(f"  Log file       : {log_path}")

    for g_idx, group in enumerate(groups):
        card    = group.get("card_num", "?")
        cluster = group.get("cluster_num", "")
        if group["level"] == "L1":
            log.info(f"\n  Group {g_idx}  Card {card} (L2={group['card_bdf']})  "
                     f"Cluster {cluster} (L1={group['switch_bdf']})")
            log.info(f"    QIDs : {group['qids']}")
        else:
            log.info(f"\n  Group {g_idx}  Card {card} (L2={group['switch_bdf']})  "
                     f"{group['n_clusters']} clusters × {group['n_positions']} positions")
        log.info(f"    Pairs: {group['pairs']}")

    log.info("=" * 70)


if __name__ == "__main__":
    main()

