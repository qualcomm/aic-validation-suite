#!/usr/bin/env python3
# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""
monitors.py
===========
Shared monitoring utilities used by the benchmark orchestrator.

  AERMonitor        – polls PCIe AER (Advanced Error Reporting) registers
  PCIeLinkMonitor   – monitors PCIe topology, link speed/width, and AER errors
  clear_dmesg()     – clears the kernel ring buffer (dmesg -cT)
  collect_dmesg()   – collects dmesg output and flags error/warning lines

These are intentionally kept separate from the individual benchmark scripts
so that a single orchestrator can run the monitors across all scripts.

PCIe topology discovery notes (confirmed on target system)
----------------------------------------------------------
  lspci -s 0002:f3:00.0 -PPP
  0002:40:01.1/41:00.0/42:03.0/cd:00.0/ce:03.0/ed:00.0/ee:04.0/f3:00.0
  Processing accelerators: Qualcomm Technologies, Inc Device a110 (rev 01)

Key observations:
  - ONLY the first BDF (the RC) carries the domain prefix (e.g. '0002:')
  - All subsequent BDFs in the path are SHORT (bus:dev.fn, no domain)
  - lspci -PPP may return multiple lines; we filter to the line whose
    path ends with the queried device's bus:dev.fn
  - normalize_path() prepends the domain to every short BDF so that
    ALL BDFs stored in the tree are fully domain-qualified
"""

import json
import logging
import os
import re
import shlex
import subprocess
import threading
import time
from collections import defaultdict
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

# ---------------------------------------------------------------------------
# BDF helper functions
# ---------------------------------------------------------------------------

def bdf_has_domain(bdf: str) -> bool:
    """Return True if the BDF string includes a domain prefix (DDDD:BB:DD.F)."""
    return bdf.count(":") == 2


def bdf_suffix(bdf: str) -> str:
    """
    Return the bus:device.function part, stripping the domain if present.

    '0002:f3:00.0' → 'f3:00.0'
    'f3:00.0'      → 'f3:00.0'
    """
    if bdf_has_domain(bdf):
        return bdf.split(":", 1)[1]
    return bdf


def normalize_path(raw_components: list) -> list:
    """
    Given the raw BDF list from lspci -PPP output, return a fully
    domain-qualified list.

    lspci -PPP puts the domain ONLY on the first BDF (the RC).
    All subsequent BDFs are short (bus:dev.fn).

    Example input : ['0002:40:01.1', '41:00.0', '42:03.0', 'f3:00.0']
    Example output: ['0002:40:01.1', '0002:41:00.0', '0002:42:03.0', '0002:f3:00.0']
    """
    if not raw_components:
        return raw_components

    first = raw_components[0]
    if not bdf_has_domain(first):
        return raw_components

    domain = first.split(":")[0]   # e.g. '0002'

    result = [first]
    for bdf in raw_components[1:]:
        if bdf_has_domain(bdf):
            result.append(bdf)
        else:
            result.append(f"{domain}:{bdf}")
    return result


def get_pcie_path_for_bdf(bdf: str, logger: logging.Logger) -> Tuple[Optional[list], Optional[str]]:
    """
    Run:  lspci -s <bdf> -PPP

    Filters to the line whose path ends with the queried device's bus:dev.fn,
    then calls normalize_path() to prepend the domain to every short BDF.

    Returns (path_components, description) or (None, None) on failure.
    """
    try:
        result = subprocess.run(
            ["lspci", "-s", bdf, "-PPP"],
            shell=False, capture_output=True, text=True, timeout=10,
        )
        stdout = result.stdout.strip()
    except Exception as exc:
        logger.error(f"[PCIe Monitor] Error running lspci -s {bdf} -PPP: {exc}")
        return None, None

    if not stdout:
        logger.warning(f"[PCIe Monitor] No output from: lspci -s {bdf} -PPP")
        return None, None

    target_suffix = bdf_suffix(bdf)

    target_line = None
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        path_token = line.split(None, 1)[0]
        last_hop   = path_token.rstrip("/").split("/")[-1]
        if bdf_suffix(last_hop) == target_suffix:
            target_line = line
            break

    if target_line is None:
        for line in stdout.splitlines():
            if line.strip():
                target_line = line.strip()
                break

    if not target_line:
        return None, None

    parts       = target_line.split(None, 1)
    path_token  = parts[0]
    description = parts[1] if len(parts) > 1 else ""

    raw_components = [p.strip() for p in path_token.strip("/").split("/") if p.strip()]
    path_components = normalize_path(raw_components)

    return path_components, description


def get_lspci_description(bdf: str) -> str:
    """
    Run:  lspci -s <bdf>

    Returns the human-readable description, e.g.:
        'PCI bridge: Advanced Micro Devices, Inc. [AMD] Device 153e'
    or empty string on failure.
    """
    try:
        result = subprocess.run(
            ["lspci", "-s", bdf],
            shell=False, capture_output=True, text=True, timeout=5,
        )
        stdout = result.stdout.strip()
    except Exception:
        return ""
    if not stdout:
        return ""
    line  = stdout.splitlines()[0].strip()
    parts = line.split(None, 1)
    return parts[1] if len(parts) > 1 else ""


# ---------------------------------------------------------------------------
# Depth statistics helper
# ---------------------------------------------------------------------------

def count_nodes_by_depth(nodes: List[Dict[str, Any]]) -> Dict[int, int]:
    """
    Walk the topology tree and return {depth: node_count}.
    Root nodes are at depth 0.
    """
    depth_counts: Dict[int, int] = defaultdict(int)

    def _walk(node: Dict[str, Any], depth: int):
        depth_counts[depth] += 1
        for child in node.get("children", []):
            _walk(child, depth + 1)

    for root_node in nodes:
        _walk(root_node, 0)

    return dict(sorted(depth_counts.items()))


# ---------------------------------------------------------------------------
# AER Monitor
# ---------------------------------------------------------------------------

class AERMonitor:
    """Monitor PCIe AER (Advanced Error Reporting) registers for one BDF.

    Always uses the full domain-qualified BDF address (e.g. '0002:f3:00.0').
    """

    def __init__(self, pci_addr: str):
        self.pci_addr = pci_addr
        self.correctable_count = 0
        self.uncorrectable_count = 0
        self.root_error_count = 0

    def _run_setpci(self, command: str) -> Tuple[int, str]:
        try:
            result = subprocess.run(
                shlex.split(command), shell=False, capture_output=True, text=True, timeout=5
            )
            return (result.returncode, result.stdout.strip())
        except Exception:
            return (1, "")

    def clear_registers(self):
        self._run_setpci(f"setpci -s {self.pci_addr} ECAP_AER+0x10.l=0xffffffff")
        self._run_setpci(f"setpci -s {self.pci_addr} ECAP_AER+0x04.l=0xffffffff")
        self._run_setpci(f"setpci -s {self.pci_addr} ECAP_AER+0x30.l=0xffffffff")

    def check_registers(self) -> Tuple[int, int, int]:
        _, corr   = self._run_setpci(f"setpci -s {self.pci_addr} ECAP_AER+0x10.l")
        _, uncorr = self._run_setpci(f"setpci -s {self.pci_addr} ECAP_AER+0x04.l")
        _, root   = self._run_setpci(f"setpci -s {self.pci_addr} ECAP_AER+0x30.l")
        try:
            corr_val   = int(corr.strip(),   16) if corr.strip()   else 0
            uncorr_val = int(uncorr.strip(), 16) if uncorr.strip() else 0
            root_val   = int(root.strip(),   16) if root.strip()   else 0
        except ValueError:
            return self.correctable_count, self.uncorrectable_count, self.root_error_count
        if corr_val or uncorr_val or root_val:
            if corr_val:
                self.correctable_count   += bin(corr_val).count('1')
            if uncorr_val:
                self.uncorrectable_count += bin(uncorr_val).count('1')
            if root_val:
                self.root_error_count    += bin(root_val).count('1')
            self.clear_registers()
        return self.correctable_count, self.uncorrectable_count, self.root_error_count


# ---------------------------------------------------------------------------
# PCIe Link Monitor
# ---------------------------------------------------------------------------

class PCIeLinkMonitor:
    """
    Monitor PCIe topology for Qualcomm devices.

    Builds a JSON tree of the PCIe topology and continuously checks link
    speed/width and AER error registers.

    All BDF addresses stored in the tree are FULLY DOMAIN-QUALIFIED
    (e.g. '0002:f3:00.0'), including intermediate bridge/switch nodes.

    Usage:
        monitor = PCIeLinkMonitor(monitor_interval=1.0)
        monitor.start_background(logs_folder="/path/to/logs")
        # ... run workloads ...
        monitor.stop()
    """

    def __init__(self, monitor_interval: float = 1.0):
        self.monitor_interval = monitor_interval
        self.initial_speeds: Dict[str, str] = {}
        self.logs_folder = "."
        self.aer_monitors: Dict[str, AERMonitor] = {}

        self.aer_thread: Optional[threading.Thread] = None
        self.aer_stop_event = threading.Event()

        self._link_thread: Optional[threading.Thread] = None
        self._link_stop_event = threading.Event()

        self._logger = logging.getLogger("benchmark_orchestrator")

        self._serial_cache: Dict[str, str] = {}

        self.pcie_topology_json = self._build_pcie_topology_json()
        self._build_serial_map()
        self._create_aer_monitors()
        self._start_aer_monitoring()
        self._populate_tree_speeds_dfs()

    # ------------------------------------------------------------------
    # Topology discovery
    # ------------------------------------------------------------------

    def _build_pcie_topology_json(self) -> List[Dict[str, Any]]:
        """
        Discover Qualcomm PCIe devices and build a topology tree.

        1. lspci -PPP output is filtered to the line ending with the
           queried device's bus:dev.fn (handles multi-line output).
        2. normalize_path() prepends the domain to every short BDF so
           ALL nodes use full domain-qualified addresses.
        3. lspci -s <full_bdf> is called for every unique BDF to populate
           a 'description' field (vendor / device name).
        """
        try:
            result = subprocess.run(
                ["lspci"],
                shell=False, capture_output=True, text=True, timeout=10,
            )
            lspci_output = "\n".join(
                line for line in result.stdout.splitlines()
                if re.search(r'Qualcomm Technologies', line, re.IGNORECASE)
            ).strip()
        except Exception as e:
            self._logger.error(f"[PCIe Monitor] Error running lspci: {e}")
            return []

        if not lspci_output:
            return []

        qualcomm_bdfs = []
        for line in lspci_output.split('\n'):
            if 'Processing accelerators: Qualcomm Technologies' in line:
                qualcomm_bdfs.append(line.split(' ', 1)[0])

        # Step 1: get fully domain-qualified paths for each Qualcomm BDF
        all_paths: List[List[str]] = []
        for bdf in qualcomm_bdfs:
            path_components, description = get_pcie_path_for_bdf(bdf, self._logger)
            if path_components:
                all_paths.append(path_components)
            else:
                self._logger.warning(
                    f"[PCIe Monitor] Could not get path for {bdf} – skipping."
                )

        if not all_paths:
            return []

        # Step 2: collect all unique BDFs and fetch descriptions
        all_unique_bdfs: Dict[str, bool] = {}
        for path in all_paths:
            for bdf in path:
                all_unique_bdfs[bdf] = True

        bdf_descriptions: Dict[str, str] = {}
        for bdf in all_unique_bdfs:
            bdf_descriptions[bdf] = get_lspci_description(bdf)

        # Step 3: build the tree
        tree_dict: Dict[str, Any] = {}
        for path in all_paths:
            for i, bdf in enumerate(path):
                if bdf not in tree_dict:
                    tree_dict[bdf] = {
                        "name":          bdf,
                        "description":   bdf_descriptions.get(bdf, ""),
                        "speed":         0,
                        "children_dict": {},
                    }
                if i < len(path) - 1:
                    tree_dict[bdf]["children_dict"][path[i + 1]] = True

        qualcomm_leaf_bdfs = {path[-1] for path in all_paths}
        for bdf in tree_dict:
            children_bdfs = sorted(tree_dict[bdf]["children_dict"].keys())
            tree_dict[bdf]["children"] = [
                tree_dict[c] for c in children_bdfs if c in tree_dict
            ]
            del tree_dict[bdf]["children_dict"]
            tree_dict[bdf]["is_qualcomm_soc"] = (bdf in qualcomm_leaf_bdfs)

        all_children: set = set()
        for bdf in tree_dict:
            for child in tree_dict[bdf].get("children", []):
                all_children.add(child["name"])

        root_nodes = [tree_dict[bdf] for bdf in tree_dict if bdf not in all_children]
        return root_nodes

    # ------------------------------------------------------------------
    # Link speed / width
    # ------------------------------------------------------------------

    def _get_link_speed_width(self, bdf: str) -> Tuple[str, str]:
        """Query LnkSta for *bdf* (must be fully domain-qualified)."""
        try:
            result = subprocess.run(
                ["lspci", "-s", bdf, "-vvv"],
                shell=False, capture_output=True, text=True, timeout=10,
            )
            output = "\n".join(
                line for line in result.stdout.splitlines()
                if re.search(r'lnksta', line, re.IGNORECASE)
            ).strip()
            if not output:
                return ("Unknown", "Unknown")
            for line in output.split('\n'):
                if 'LnkSta:' in line and 'LnkSta2:' not in line:
                    speed_m = re.search(r'Speed\s+([0-9.]+GT/s)', line)
                    width_m = re.search(r'Width\s+(x\d+)', line)
                    return (
                        speed_m.group(1) if speed_m else "Unknown",
                        width_m.group(1) if width_m else "Unknown",
                    )
            return ("Unknown", "Unknown")
        except Exception as e:
            self._logger.error(f"[PCIe Monitor] Error getting speed/width for {bdf}: {e}")
            return ("Unknown", "Unknown")

    # ------------------------------------------------------------------
    # HW serial number  (sourced from qaic-util -q)
    # ------------------------------------------------------------------

    def _build_serial_map(self) -> None:
        """
        Run qaic-util -q once and populate self._serial_cache with
        BDF → HW serial number mappings.
        """
        qaic_util_cmd = "/opt/qti-aic/tools/qaic-util -q"
        try:
            result = subprocess.run(
                shlex.split(qaic_util_cmd), shell=False, capture_output=True, text=True, timeout=60
            )
            output = result.stdout
        except Exception as exc:
            self._logger.warning(
                f"[PCIe Monitor] Could not run qaic-util for serial numbers: {exc}"
            )
            return

        _re_pci    = re.compile(
            r'PCI\s+Address\s*:\s*([0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9a-fA-F])',
            re.IGNORECASE,
        )
        _re_serial = re.compile(r'HW\s+Serial\s*:\s*(\S+)', re.IGNORECASE)

        current_bdf: Optional[str] = None
        for line in output.splitlines():
            stripped = line.strip()
            m = _re_pci.search(stripped)
            if m:
                current_bdf = m.group(1)
                continue
            if current_bdf:
                m = _re_serial.search(stripped)
                if m:
                    sn = m.group(1).strip()
                    self._serial_cache[current_bdf] = sn
                    self._serial_cache[bdf_suffix(current_bdf)] = sn

    def _get_serial_number(self, bdf: str) -> str:
        """Return the HW serial number for *bdf*, or empty string if not found."""
        if bdf in self._serial_cache:
            return self._serial_cache[bdf]
        return self._serial_cache.get(bdf_suffix(bdf), "")

    # ------------------------------------------------------------------
    # AER monitoring thread
    # ------------------------------------------------------------------

    def _create_aer_monitors(self):
        """Create one AERMonitor per BDF in the topology tree."""
        def collect_bdfs(nodes):
            result = []
            for node in nodes:
                result.append(node["name"])
                result.extend(collect_bdfs(node.get("children", [])))
            return result

        for bdf in collect_bdfs(self.pcie_topology_json):
            self.aer_monitors[bdf] = AERMonitor(bdf)

    def _aer_monitoring_thread(self):
        while not self.aer_stop_event.is_set():
            try:
                for aer_monitor in self.aer_monitors.values():
                    aer_monitor.check_registers()
                time.sleep(0.01)
            except Exception as e:
                self._logger.error(f"[PCIe Monitor] AER thread error: {e}")
                time.sleep(1)

    def _start_aer_monitoring(self):
        if self.aer_thread is None or not self.aer_thread.is_alive():
            self.aer_stop_event.clear()
            self.aer_thread = threading.Thread(
                target=self._aer_monitoring_thread, daemon=True, name="aer-monitor"
            )
            self.aer_thread.start()

    def _stop_aer_monitoring(self):
        if self.aer_thread and self.aer_thread.is_alive():
            self.aer_stop_event.set()
            self.aer_thread.join(timeout=5)

    # ------------------------------------------------------------------
    # Tree population (DFS)
    # ------------------------------------------------------------------

    def _populate_tree_speeds_dfs(self, update_status: bool = False):
        """
        DFS walk of the topology tree.
        For each node: query link speed/width, read AER counters,
        stamp serial number on SOC leaf nodes, set/update link status.
        """
        def dfs(node: Dict[str, Any]):
            bdf = node.get("name")
            if bdf:
                speed, width = self._get_link_speed_width(bdf)
                aer    = self.aer_monitors.get(bdf)
                corr   = aer.correctable_count   if aer else 0
                uncorr = aer.uncorrectable_count if aer else 0
                root   = aer.root_error_count    if aer else 0
                node["speed"]             = speed
                node["width"]             = width
                node["aer_correctable"]   = corr
                node["aer_uncorrectable"] = uncorr
                node["aer_root_error"]    = root
                if node.get("is_qualcomm_soc") and not node.get("children"):
                    node["serial_number"] = self._get_serial_number(bdf)
                if not update_status:
                    node["status"] = "link stable"
                    if bdf not in self.initial_speeds:
                        self.initial_speeds[bdf] = speed
                else:
                    initial_speed = self.initial_speeds.get(bdf, speed)
                    if speed != initial_speed:
                        node["status"] = "link downgraded"
                        self._logger.warning(
                            f"[PCIe Monitor] Link downgraded: {bdf} "
                            f"Initial: {initial_speed}, Current: {speed}"
                        )
                    else:
                        node["status"] = "link stable"
            for child in node.get("children", []):
                dfs(child)

        for root_node in self.pcie_topology_json:
            dfs(root_node)

    # ------------------------------------------------------------------
    # JSON dump
    # ------------------------------------------------------------------

    def _dump_json_tree(self):
        json_filename = os.path.abspath(f"{self.logs_folder}/pcie_summary.json")
        try:
            os.makedirs(os.path.dirname(json_filename) or ".", exist_ok=True)
            total_corr   = sum(m.correctable_count   for m in self.aer_monitors.values())
            total_uncorr = sum(m.uncorrectable_count for m in self.aer_monitors.values())
            total_root   = sum(m.root_error_count    for m in self.aer_monitors.values())

            def count_bdfs(nodes):
                return sum(1 + count_bdfs(n.get("children", [])) for n in nodes)

            depth_counts = count_nodes_by_depth(self.pcie_topology_json)
            total_nodes  = sum(depth_counts.values())
            max_depth    = max(depth_counts.keys()) + 1 if depth_counts else 0

            complete_json = {
                "summary": {
                    "timestamp":    datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                    "total_bdfs":   count_bdfs(self.pcie_topology_json),
                    "root_ports":   len(self.pcie_topology_json),
                    "tree_depth":   max_depth,
                    "depth_counts": depth_counts,
                    "total_aer_errors": {
                        "correctable":   total_corr,
                        "uncorrectable": total_uncorr,
                        "root_error":    total_root,
                        "total":         total_corr + total_uncorr + total_root,
                    },
                },
                "topology": self.pcie_topology_json,
            }
            with open(json_filename, 'w') as f:
                json.dump(complete_json, f, indent=2)
        except Exception as e:
            self._logger.error(f"[PCIe Monitor] Error writing JSON: {e}")

    # ------------------------------------------------------------------
    # Background monitoring API
    # ------------------------------------------------------------------

    def start_background(self, logs_folder: str = "."):
        """Start link-speed monitoring in a background daemon thread."""
        self._link_stop_event.clear()
        self.logs_folder = logs_folder
        os.makedirs(logs_folder, exist_ok=True)
        for m in self.aer_monitors.values():
            m.correctable_count   = 0
            m.uncorrectable_count = 0
            m.root_error_count    = 0
        self._link_thread = threading.Thread(
            target=self._link_monitor_loop,
            daemon=True,
            name="pcie-link-monitor",
        )
        self._link_thread.start()

    def _link_monitor_loop(self):
        while not self._link_stop_event.is_set():
            self._populate_tree_speeds_dfs(update_status=True)
            self._dump_json_tree()
            self._link_stop_event.wait(self.monitor_interval)

    def stop(self):
        """Stop all monitoring threads and write a final PCIe summary."""
        self._link_stop_event.set()
        if self._link_thread and self._link_thread.is_alive():
            self._link_thread.join(timeout=10)
        self._populate_tree_speeds_dfs(update_status=True)
        self._dump_json_tree()
        self._stop_aer_monitoring()


# ---------------------------------------------------------------------------
# dmesg helpers
# ---------------------------------------------------------------------------

_DMESG_WARN_PATTERNS = re.compile(
    r'\b(error|fail|fatal|panic|oops|warn|aer|pcie|link down|link failure|'
    r'uncorrect|hardware error|machine check|mce|bug|corrupt|timeout)\b',
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Crash dump helpers
# ---------------------------------------------------------------------------

CRASHDUMP_DIR = "/var/tmp/qaic_crashdump"

_CRASHDUMP_BDF_RE = re.compile(
    r'^([0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9a-fA-F])_'
)


def clear_crashdumps(logger: logging.Logger) -> int:
    """
    Delete all existing entries in CRASHDUMP_DIR before a run.
    Returns the number of entries removed.
    """
    if not os.path.isdir(CRASHDUMP_DIR):
        return 0

    entries = os.listdir(CRASHDUMP_DIR)
    if not entries:
        return 0

    removed = 0
    for entry in entries:
        full_path = os.path.join(CRASHDUMP_DIR, entry)
        try:
            if os.path.isdir(full_path):
                import shutil as _shutil
                _shutil.rmtree(full_path)
            else:
                os.remove(full_path)
            removed += 1
        except Exception as e:
            logger.warning(f"[CrashDump] Could not remove {full_path}: {e}")

    return removed


def collect_crashdumps(logger: logging.Logger, log_dir: str) -> List[str]:
    """
    Scan CRASHDUMP_DIR for crash dump entries after a run.
    Archives them to <log_dir>/crashdumps/ and returns a list of crashed BDFs.
    """
    if not os.path.isdir(CRASHDUMP_DIR):
        return []

    entries = sorted(os.listdir(CRASHDUMP_DIR))
    if not entries:
        return []

    crashed_bdfs: List[str] = []
    for entry in entries:
        m = _CRASHDUMP_BDF_RE.match(entry)
        if m:
            bdf = m.group(1)
            if bdf not in crashed_bdfs:
                crashed_bdfs.append(bdf)

    archive_dir = os.path.join(log_dir, "crashdumps")
    try:
        import shutil as _shutil
        os.makedirs(archive_dir, exist_ok=True)
        for entry in entries:
            src = os.path.join(CRASHDUMP_DIR, entry)
            dst = os.path.join(archive_dir, entry)
            try:
                if os.path.isdir(src):
                    _shutil.copytree(src, dst, dirs_exist_ok=True)
                else:
                    _shutil.copy2(src, dst)
            except Exception as e:
                logger.warning(f"[CrashDump] Could not archive {entry}: {e}")
    except Exception as e:
        logger.error(f"[CrashDump] Failed to archive crash dumps: {e}")

    if crashed_bdfs:
        logger.warning(
            f"[CrashDump] *** {len(crashed_bdfs)} device(s) CRASHED during the run! ***"
        )
        for bdf in crashed_bdfs:
            bdf_entries = [e for e in entries if e.startswith(bdf)]
            logger.warning(f"[CrashDump]   BDF {bdf}  ({len(bdf_entries)} dump file(s))")
            for e in bdf_entries:
                logger.warning(f"[CrashDump]     {e}")

    return crashed_bdfs


# ---------------------------------------------------------------------------
# dmesg collection
# ---------------------------------------------------------------------------

_DMESG_TS_RE = re.compile(r'^\[(\w{3}\s+\w{3}\s+\d+\s+\d+:\d+:\d+\s+\d{4})\]')


def _parse_dmesg_ts(line: str) -> Optional[datetime]:
    """Parse the leading timestamp from a dmesg -T line."""
    m = _DMESG_TS_RE.match(line)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1), "%a %b %d %H:%M:%S %Y")
    except ValueError:
        return None


def collect_dmesg(
    logger: logging.Logger,
    log_dir: str,
    since: Optional[datetime] = None,
) -> List[str]:
    """
    Collect dmesg output via dmesg -T and save to <log_dir>/dmesg.log.

    If *since* is provided, only lines whose timestamp is >= *since* are kept.
    Returns the subset of kept lines that match warning/error patterns.
    """
    try:
        result = subprocess.run(
            ["dmesg", "-T"], shell=False, capture_output=True, text=True, timeout=10
        )
        all_lines = result.stdout.splitlines()
    except Exception as e:
        logger.error(f"[dmesg] Failed to collect dmesg output: {e}")
        return []

    if since is not None:
        kept_lines = []
        for line in all_lines:
            ts = _parse_dmesg_ts(line)
            if ts is None or ts >= since:
                kept_lines.append(line)
    else:
        kept_lines = all_lines

    dmesg_path = os.path.join(log_dir, "dmesg.log")
    try:
        with open(dmesg_path, 'w') as f:
            f.write("\n".join(kept_lines) + ("\n" if kept_lines else ""))
    except Exception as e:
        logger.error(f"[dmesg] Could not write dmesg log: {e}")

    flagged = [line for line in kept_lines if _DMESG_WARN_PATTERNS.search(line)]
    if flagged:
        logger.warning(f"[dmesg] {len(flagged)} error/warning message(s) found:")
        for line in flagged:
            logger.warning(f"[dmesg]   {line}")

    return flagged
