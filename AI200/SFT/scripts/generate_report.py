#!/usr/bin/env python3
# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""
generate_report.py
==================
Generate an HTML validation report from a benchmark_run_* directory.

Usage:
    python generate_report.py <benchmark_run_dir> [--output report.html]
"""

import argparse
import csv
import json
import os
import re
import sys
import traceback
from datetime import datetime
from glob import glob
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


# ---------------------------------------------------------------------------
# Data parsers
# ---------------------------------------------------------------------------

def parse_inference_csv(csv_path: str) -> Tuple[List[Dict], Optional[str]]:
    if not csv_path or not os.path.exists(csv_path):
        return [], None
    try:
        rows = []
        with open(csv_path, newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                rows.append(row)
        return rows, None
    except Exception as exc:
        return [], f"Failed to parse {csv_path}: {exc}"


def parse_qid_bw_csv(csv_path: str) -> Tuple[List[Dict], Optional[str]]:
    if not csv_path or not os.path.exists(csv_path):
        return [], None
    try:
        rows = []
        with open(csv_path, newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                rows.append(row)
        return rows, None
    except Exception as exc:
        return [], f"Failed to parse {csv_path}: {exc}"


def parse_pcie_json(json_path: str) -> Tuple[Dict, Optional[str]]:
    if not json_path or not os.path.exists(json_path):
        return {}, None
    try:
        with open(json_path, encoding="utf-8") as f:
            return json.load(f), None
    except Exception as exc:
        return {}, f"Failed to parse {json_path}: {exc}"


def parse_dmesg(dmesg_path: str) -> Tuple[List[str], Optional[str]]:
    if not dmesg_path or not os.path.exists(dmesg_path):
        return [], None
    try:
        with open(dmesg_path, encoding="utf-8", errors="replace") as f:
            return [l.rstrip() for l in f if l.strip()], None
    except Exception as exc:
        return [], f"Failed to parse {dmesg_path}: {exc}"


def parse_powerstress_output(output_path: str, workload: Optional[str] = None) -> Tuple[Dict[str, List[Dict]], Optional[str]]:
    if not output_path or not os.path.exists(output_path):
        return {}, None
    try:
        with open(output_path, encoding="utf-8", errors="replace") as f:
            content = f.read()

        results: Dict[str, List[Dict]] = {}
        current_workload = workload.upper() if workload else None
        if current_workload:
            results[current_workload] = []

        if not workload:
            for line in content.splitlines():
                wl_match = re.search(r'\b(PCIE(?:TX|RX)?)\b', line, re.IGNORECASE)
                if wl_match and ("workload" in line.lower() or "running" in line.lower()
                                 or "command" in line.lower()):
                    current_workload = wl_match.group(1).upper()
                    results[current_workload] = []
                    break

        if not current_workload:
            return results, None

        _ROW_RE = re.compile(
            r'^\s*\|\s*\|\s*(\d+)\s*\|'
            r'\s*([^|]+)\|'
            r'\s*([^|]+)\|'
            r'\s*([^|]+)\|'
            r'\s*([^|]+)\|'
            r'\s*([^|]+)\|'
            r'\s*(PASS|FAIL)\s*\|'
            r'\s*([\d.]+)\s*\|'
            r'\s*([\d.]+)\s*\|',
            re.IGNORECASE,
        )

        in_summary = False
        for line in content.splitlines():
            if "Test Summary:" in line:
                in_summary = True
                continue
            if not in_summary:
                continue
            m = _ROW_RE.match(line)
            if m:
                results[current_workload].append({
                    "qid":          int(m.group(1)),
                    "hw_serial":    m.group(2).strip(),
                    "min_power":    m.group(3).strip(),
                    "max_power":    m.group(4).strip(),
                    "min_temp":     m.group(5).strip(),
                    "max_temp":     m.group(6).strip(),
                    "status":       m.group(7).upper(),
                    "bw_gbps":      float(m.group(8)),
                    "peak_bw_gbps": float(m.group(9)),
                })

        return results, None
    except Exception as exc:
        return {}, f"Failed to parse {output_path}: {exc}"


def find_file(base_dir: str, *patterns: str) -> Optional[str]:
    for pattern in patterns:
        path = os.path.join(base_dir, pattern)
        if os.path.exists(path):
            return path
        matches = glob(path)
        if matches:
            return sorted(matches)[0]
    return None


# ---------------------------------------------------------------------------
# Data analysis helpers
# ---------------------------------------------------------------------------

def safe_float(v, default=0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def card_for_qid(qid: int, socs_per_card: int = 24) -> int:
    return qid // socs_per_card


def qid_range_for_card(card: int, socs_per_card: int = 24) -> Tuple[int, int]:
    return card * socs_per_card, (card + 1) * socs_per_card - 1


def classify_pair(src: int, dst: int, socs_per_card: int = 24) -> str:
    if card_for_qid(src, socs_per_card) == card_for_qid(dst, socs_per_card):
        return "Intra-Card"
    return "Inter-Card"


def pcie_path_for_pair(src: int, dst: int,
                       socs_per_card: int = 24,
                       clusters_per_card: int = 4,
                       cards_per_l3: int = 2) -> str:
    cluster_size = max(1, socs_per_card // clusters_per_card)
    src_cluster  = src // cluster_size
    dst_cluster  = dst // cluster_size
    src_card     = src // socs_per_card
    dst_card     = dst // socs_per_card
    src_l3       = src_card // max(1, cards_per_l3)
    dst_l3       = dst_card // max(1, cards_per_l3)

    if src_cluster == dst_cluster:
        return "L1-L1(inside-cluster)"
    if src_card == dst_card:
        return "L1-L2-L1(across-cluster)"
    if src_l3 == dst_l3:
        return "L1-L2-L3-L2-L1(across-card)"
    return "L1-L2-L3-L3-L2-L1(across-isl)"


_PATH_CSS = {
    "L1-L1(inside-cluster)":              "tag-path-l1",
    "L1-L2-L1(across-cluster)":           "tag-path-l2",
    "L1-L2-L3-L2-L1(across-card)":    "tag-path-l3",
    "L1-L2-L3-L3-L2-L1(across-isl)": "tag-path-cross",
}
_PATH_CHART_COLOR = {
    "L1-L1(inside-cluster)":              '"rgba(107,33,168,0.85)"',
    "L1-L2-L1(across-cluster)":           '"rgba(30,64,175,0.85)"',
    "L1-L2-L3-L2-L1(across-card)":    '"rgba(220,38,38,0.85)"',
    "L1-L2-L3-L3-L2-L1(across-isl)": '"rgba(154,52,18,0.85)"',
}


def pcie_path_badge(path: str) -> str:
    css = _PATH_CSS.get(path, "tag-notrun")
    return f'<span class="{css}">{esc(path)}</span>'


def bench_overall_status(rows: List[Dict], status_key: str = "instance_status") -> str:
    if not rows:
        return "NOT RUN"
    statuses = [r.get(status_key, "").upper() for r in rows]
    if all(s == "PASS" for s in statuses):
        return "PASS"
    if all(s == "FAIL" for s in statuses):
        return "FAIL"
    return "PARTIAL"


# ---------------------------------------------------------------------------
# HTML helpers
# ---------------------------------------------------------------------------

def esc(s: str) -> str:
    return (str(s)
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;"))


def status_badge(status: str) -> str:
    status = str(status).upper()
    cls = {
        "PASS":    "tag-pass",
        "FAIL":    "tag-fail",
        "PARTIAL": "tag-partial",
        "NOT RUN": "tag-notrun",
        "N/A":     "tag-notrun",
        "WARN":    "tag-warn",
    }.get(status, "tag-notrun")
    return f'<span class="{cls}">{esc(status)}</span>'


def card_tag(card_num: int) -> str:
    return f'<span class="tag-card">Card {card_num}</span>'


def fmt(v, decimals: int = 3) -> str:
    try:
        return f"{float(v):.{decimals}f}"
    except (TypeError, ValueError):
        return str(v)


def js_array(values: List) -> str:
    return "[" + ", ".join(str(v) for v in values) + "]"


def js_str_array(values: List) -> str:
    return "[" + ", ".join(f'"{esc(str(v))}"' for v in values) + "]"


CARD_COLORS_SOLID = [
    '"#1e40af"', '"#065f46"', '"#9a3412"', '"#6b21a8"',
    '"#0e7490"', '"#854d0e"', '"#166534"', '"#7c3aed"',
]


def _section_error(section_id: str, title: str, error: str) -> str:
    return f"""
<section class="sec" id="{section_id}">
  <div class="stitle">{esc(title)}</div>
  <div class="nodata-note">
    <strong>&#9888; Report section error:</strong> {esc(error)}
  </div>
</section>"""


# ---------------------------------------------------------------------------
# Chart builders
# ---------------------------------------------------------------------------

_DEFAULT_BAR_COLOR = '"rgba(37,99,235,0.85)"'


def bar_chart(canvas_id: str, labels: List, datasets: List[Dict],
              y_label: str = "", y_min: Optional[float] = None,
              y_max: Optional[float] = None, legend: bool = False,
              font_size: int = 11, max_rotation: int = 0) -> str:
    ds_js = []
    for ds in datasets:
        bg_color = ds.get("bg", _DEFAULT_BAR_COLOR)
        parts = [f'label: "{esc(ds.get("label",""))}"',
                 f'data: {js_array(ds["data"])}',
                 f'backgroundColor: {bg_color}',
                 'borderWidth: 0', 'borderRadius: 4']
        ds_js.append("{" + ", ".join(parts) + "}")

    y_opts = []
    if y_min is not None:
        y_opts.append(f'"min": {y_min}')
    if y_max is not None:
        y_opts.append(f'"max": {y_max}')
    if y_label:
        y_opts.append(f'"title": {{"display": true, "text": "{esc(y_label)}"}}')

    opts_str = (
        '{"plugins": {"legend": {"display": ' + str(legend).lower() +
        ', "position": "top", "labels": {"font": {"size": 11}}}}, '
        '"scales": {"y": {' + ", ".join(y_opts) + '}, '
        '"x": {"ticks": {"font": {"size": ' + str(font_size) +
        '}, "maxRotation": ' + str(max_rotation) + '}}}}'
    )

    return (
        f'new Chart(document.getElementById("{canvas_id}"),{{'
        f'type:"bar",'
        f'data:{{labels:{js_str_array(labels)},datasets:[{", ".join(ds_js)}]}},'
        f'options:{opts_str}}});'
    )


# ---------------------------------------------------------------------------
# Section builders
# ---------------------------------------------------------------------------

_LEVEL_COLOR_MAP = {"L1": "#6b21a8", "L2": "#1e40af", "L3": "#065f46", "CROSS": "#9a3412"}


def build_summary_section(
    run_dir: str,
    bench_rows: List[Dict],
    qid_bw_rows: List[Dict],
    pcie_data: Dict,
    ps_data: Dict,
    run_date: str,
    num_cards: int,
    socs_per_card: int,
    file_status: Dict[str, Optional[str]],
    parse_errors: List[str],
    dmesg_lines: Optional[List[str]] = None,
) -> str:
    total_socs = num_cards * socs_per_card

    bench_total = len(bench_rows)
    bench_pass  = sum(1 for r in bench_rows if r.get("instance_status", "").upper() == "PASS")
    bench_fail  = bench_total - bench_pass
    bench_status = bench_overall_status(bench_rows)

    qid_with_data = [r for r in qid_bw_rows if safe_float(r.get("count", 0)) > 0]
    qid_no_data   = [r for r in qid_bw_rows if safe_float(r.get("count", 0)) == 0]
    if not qid_bw_rows:
        qid_status = "NOT RUN"
    elif qid_no_data:
        qid_status = "PARTIAL"
    else:
        qid_status = "PASS"

    aer_total = 0
    if pcie_data:
        aer_total = pcie_data.get("summary", {}).get("total_aer_errors", {}).get("total", 0)
    aer_status = "PASS" if aer_total == 0 else "FAIL"

    ps_ran = any(file_status.get(k) for k in ("ps_pcie", "ps_pcietx", "ps_pcierx"))

    if ps_ran and ps_data:
        all_devices = (ps_data.get("PCIETX", []) + ps_data.get("PCIERX", [])
                       + ps_data.get("PCIE", []))
        tc4_pass = sum(1 for d in all_devices if d.get("status", "FAIL").upper() == "PASS")
        tc4_fail = len(all_devices) - tc4_pass
        if all_devices and all(d.get("status", "FAIL").upper() == "PASS" for d in all_devices):
            tc4_status = "PASS"
            tc4_sub    = f"All {len(all_devices)} device measurements PASS"
        else:
            tc4_status = "FAIL"
            tc4_sub    = (f"{tc4_pass}/{len(all_devices)} devices PASS"
                          if all_devices else "Output file found; no device entries parsed")
    else:
        tc4_pass = tc4_fail = 0
        tc4_status = "FAIL"
        tc4_sub    = ("No PowerStress output file found" if not ps_ran
                      else "Output file found; no parseable BW results")

    # ── PCIe health check (zero-tolerance) ───────────────────────────────
    _GEN5_PLUS_S = {"32GT/s", "64GT/s"}
    _TLP_RE_S    = re.compile(r'Bad\s+TLP\s+count\s+(\d+)',  re.IGNORECASE)
    _DLLP_RE_S   = re.compile(r'Bad\s+DLLP\s+count\s+(\d+)', re.IGNORECASE)
    pcie_health_ok = True
    if pcie_data:
        for _n in _topo_flatten(pcie_data.get("topology", [])):
            _s = _n.get("speed", "Unknown")
            _w = _n.get("width", "Unknown")
            if _s not in ("Unknown", "") and _s not in _GEN5_PLUS_S:
                pcie_health_ok = False; break
            if _w not in ("Unknown", "") and _w != "x16":
                pcie_health_ok = False; break
            if (_n.get("aer_correctable", 0) + _n.get("aer_uncorrectable", 0)
                    + _n.get("aer_root_error", 0)) > 0:
                pcie_health_ok = False; break
        if pcie_health_ok:
            for _ln in (dmesg_lines or []):
                _m = _TLP_RE_S.search(_ln)
                if _m and int(_m.group(1)) > 0:
                    pcie_health_ok = False; break
                _m = _DLLP_RE_S.search(_ln)
                if _m and int(_m.group(1)) > 0:
                    pcie_health_ok = False; break

    ran_tests = []
    if bench_total > 0:
        ran_tests.append(bench_status in ("PASS",))
    if qid_bw_rows:
        ran_tests.append(qid_status == "PASS")
    if pcie_data:
        ran_tests.append(aer_status == "PASS")
        ran_tests.append(pcie_health_ok)   # speed ≥ Gen5, width = x16, no TLP/DLLP

    if not ran_tests:
        overall = "N/A"
        badge_color = "#64748b"
        badge_sym = "&#8212;"
    elif all(ran_tests):
        skipped = (bench_total == 0) or (not qid_bw_rows)
        overall = "PARTIAL" if skipped else "PASS"
        badge_color = "#d97706" if skipped else "#16a34a"
        badge_sym = "&#9888;" if skipped else "&#10003;"
    else:
        overall = "FAIL"
        badge_color = "#dc2626"
        badge_sym = "&#10007;"

    def _ovc_cls(st: str) -> str:
        return {"PASS": "pass", "FAIL": "fail", "PARTIAL": "warn",
                "NOT RUN": "notrun", "N/A": "notrun"}.get(st, "notrun")

    # ── PCIe topology stats ───────────────────────────────────────────────
    topology = pcie_data.get("topology", []) if pcie_data else []
    tc = _topo_count(topology) if topology else {
        "n_rc": 0, "n_l3": 0, "n_cards": 0, "n_l2": 0, "n_l1": 0, "n_soc": 0,
        "speed_counts": {}, "below_gen5": [], "width_reduced": [],
    }
    sc = tc["speed_counts"]
    n_gen4 = sc.get("16GT/s", 0)
    n_gen5 = sc.get("32GT/s", 0) + sc.get("64GT/s", 0)
    n_gen6 = sc.get("64GT/s", 0)
    n_speed_reduced = len(tc["below_gen5"])
    n_width_reduced = len(tc["width_reduced"])

    # ── dmesg error count ─────────────────────────────────────────────────
    dmesg_errors = 0
    if dmesg_lines:
        for line in dmesg_lines:
            ll = line.lower()
            if "error" in ll or "fail" in ll or "warn" in ll:
                dmesg_errors += 1

    # ── Helper: small stat box ────────────────────────────────────────────
    def _sb(label: str, value, color: str = "var(--accent)",
            bg: str = "var(--card)", border: str = "var(--border)") -> str:
        return (
            f'<div class="sb" style="background:{bg};border-color:{border}">'
            f'<div class="val" style="color:{color}">{value}</div>'
            f'<div class="lbl">{label}</div>'
            f'</div>'
        )

    # ── ROW 1: Test case status cards ────────────────────────────────────
    inference_cards_html = ""
    if bench_rows:
        level_groups: Dict[str, List[Dict]] = {}
        for r in bench_rows:
            lv = r.get("level", "").strip().upper() or "L2"
            level_groups.setdefault(lv, []).append(r)
        _LV_DISPLAY = {
            "L1": "Cluster-Local", "L2": "Card-Local",
            "L3": "Intra-Switch",  "CROSS": "Cross-Switch",
        }
        # TC1 = single-card levels (L1, L2); TC2 = multi-card levels (L3, CROSS)
        _LV_TC = {"L1": "TC1", "L2": "TC1", "L3": "TC2", "CROSS": "TC2"}
        for lv, lv_rows in level_groups.items():
            lv_pass    = sum(1 for r in lv_rows if r.get("instance_status", "").upper() == "PASS")
            lv_total   = len(lv_rows)
            lv_status  = "PASS" if lv_pass == lv_total else ("FAIL" if lv_pass == 0 else "PARTIAL")
            lv_col     = _LEVEL_COLOR_MAP.get(lv, "#64748b")
            lv_cls     = _ovc_cls(lv_status)
            lv_display = _LV_DISPLAY.get(lv, lv)
            lv_tc      = _LV_TC.get(lv, "TC1")
            inference_cards_html += (
                f'<div class="ovc {lv_cls}" style="border-left-color:{lv_col}">'
                f'<h3>'
                f'<span style="font-size:10px;font-weight:700;background:#e0e7ff;'
                f'color:#3730a3;padding:1px 6px;border-radius:3px;margin-right:4px">{lv_tc}</span>'
                f'{esc(lv_display)} Inference'
                f'</h3>'
                f'<div class="big">{lv_status}</div>'
                f'<div class="sub">{lv_pass}/{lv_total} instances PASS</div>'
                f'</div>'
            )
    else:
        inference_cards_html = (
            f'<div class="ovc {_ovc_cls(bench_status)}">'
            f'<h3>Inference Benchmark</h3>'
            f'<div class="big">{bench_status}</div>'
            f'<div class="sub">{bench_pass}/{bench_total} instances PASS</div>'
            f'</div>'
        )

    # ── Level display name helper ─────────────────────────────────────────
    _LV_NAME = {
        "L1": "Cluster-Local", "L2": "Card-Local",
        "L3": "Intra-Switch",  "CROSS": "Cross-Switch",
    }

    def _sec_hdr(title: str, icon: str = "") -> str:
        """Clean section header — no numbered circles."""
        return (
            f'<div style="font-size:13px;font-weight:700;color:var(--hdr);'
            f'margin-bottom:8px;padding:6px 10px;background:var(--ra);'
            f'border-left:3px solid var(--accent);border-radius:0 4px 4px 0">'
            f'{icon + "&nbsp;" if icon else ""}{title}</div>'
        )

    row1_html = (
        _sec_hdr("Test Case Status", "&#9654;")
        + f'<div class="ovg" style="margin-bottom:16px">'
        + inference_cards_html
        + f'<div class="ovc {_ovc_cls(qid_status)}">'
        f'<h3><span style="font-size:10px;font-weight:700;background:#e0e7ff;color:#3730a3;padding:1px 6px;border-radius:3px;margin-right:4px">TC3</span>SOC-to-SOC Bandwidth</h3>'
        f'<div class="big">{qid_status}</div>'
        f'<div class="sub">{len(qid_with_data)} with data, {len(qid_no_data)} no data</div>'
        f'</div>'
        f'<div class="ovc {_ovc_cls(tc4_status)}">'
        f'<h3><span style="font-size:10px;font-weight:700;background:#e0e7ff;color:#3730a3;padding:1px 6px;border-radius:3px;margin-right:4px">TC4</span>Host-to-SOC PCIe BW</h3>'
        f'<div class="big">{tc4_status}</div>'
        f'<div class="sub">{esc(tc4_sub)}</div>'
        f'</div>'
        f'<div class="ovc {_ovc_cls(aer_status)}">'
        f'<h3>PCIe AER Errors</h3>'
        f'<div class="big">{aer_total}</div>'
        f'<div class="sub">{"No AER errors" if aer_total == 0 else str(aer_total) + " error(s) detected"}</div>'
        f'</div>'
        f'</div>'
    )

    # ── ROW 2: Pass / Fail counts ─────────────────────────────────────────
    bench_p_col = "var(--pass)" if bench_fail == 0 and bench_total > 0 else ("var(--fail)" if bench_pass == 0 and bench_total > 0 else "var(--warn)")
    qid_p_col   = "var(--pass)" if not qid_no_data and qid_bw_rows else ("var(--fail)" if not qid_bw_rows else "var(--warn)")
    tc4_p_col   = "var(--pass)" if tc4_fail == 0 and tc4_pass > 0 else ("var(--fail)" if tc4_pass == 0 and ps_ran else "var(--muted)")
    aer_p_col   = "var(--pass)" if aer_total == 0 else "var(--fail)"

    row2_html = (
        _sec_hdr("Pass / Fail Counts", "&#9654;")
        + f'<div class="sg" style="margin-bottom:16px">'
        + _sb("Total SOCs",          total_socs,                                    "var(--pass)")
        + _sb("TC1 Inference PASS",  f"{bench_pass}/{bench_total}" if bench_total > 0 else "\u2014", bench_p_col)
        + _sb("TC1 Inference FAIL",  bench_fail if bench_total > 0 else "\u2014",   "var(--fail)" if bench_fail > 0 else "var(--pass)")
        + _sb("TC3 Pairs w/ Data",   f"{len(qid_with_data)}/{len(qid_bw_rows)}" if qid_bw_rows else "\u2014", qid_p_col)
        + _sb("TC3 No Data",         len(qid_no_data) if qid_bw_rows else "\u2014", "var(--fail)" if qid_no_data else "var(--pass)")
        + _sb("TC4 Devices PASS",    f"{tc4_pass}/{tc4_pass+tc4_fail}" if ps_ran else "\u2014", tc4_p_col)
        + _sb("AER Errors",          aer_total,                                     aer_p_col)
        + f'</div>'
    )

    # ── ROW 3: PCIe Topology ──────────────────────────────────────────────
    row3_html = (
        _sec_hdr("PCIe Topology", "&#9654;")
        + f'<div class="sg" style="margin-bottom:16px">'
        + _sb("AI200 Cards",         tc["n_cards"],  "#7c3aed")
        + _sb("L3 Switches",         tc["n_l3"],     "#0f766e")
        + _sb("L2 Switches",         tc["n_l2"],     "#7c3aed")
        + _sb("L1 Switches",         tc["n_l1"],     "#0284c7")
        + _sb("SOC Endpoints",       tc["n_soc"],    "#475569")
        + _sb("Gen4 Links (16GT/s)", n_gen4,         "#0284c7")
        + _sb("Gen5 Links (32GT/s)", n_gen5 - n_gen6, "var(--pass)")
        + _sb("Gen6 Links (64GT/s)", n_gen6,         "var(--pass)")
        + f'</div>'
    )

    # ── ROW 4: Health / Errors ────────────────────────────────────────────
    row4_html = (
        _sec_hdr("Health &amp; Errors", "&#9654;")
        + f'<div class="sg" style="margin-bottom:16px">'
        + _sb("AER Errors",          aer_total,         "var(--pass)" if aer_total == 0 else "var(--fail)")
        + _sb("dmesg Errors/Warns",  dmesg_errors,      "var(--pass)" if dmesg_errors == 0 else "var(--warn)")
        + _sb("Speed &lt; Gen5",     n_speed_reduced,   "var(--pass)" if n_speed_reduced == 0 else "var(--warn)")
        + _sb("Width &lt; x16",      n_width_reduced,   "var(--pass)" if n_width_reduced == 0 else "var(--fail)")
        + f'</div>'
    )

    # ── Config + Data Sources ─────────────────────────────────────────────
    config_rows = [
        ("AI200 Cards",  str(num_cards)),
        ("SOCs per Card", str(socs_per_card)),
        ("Total SOCs",   f"{total_socs} (QID 0\u2013{total_socs - 1})"),
    ]
    for c in range(num_cards):
        lo, hi = qid_range_for_card(c, socs_per_card)
        config_rows.append((f"Card {c}", f"QID {lo}\u2013{hi}"))
    config_rows.append(("Run Directory",    os.path.basename(run_dir)))
    config_rows.append(("Report Generated", datetime.now().strftime("%Y-%m-%d %H:%M:%S")))

    config_html = "\n".join(
        f"<tr><td>{esc(k)}</td><td>{esc(v)}</td></tr>"
        for k, v in config_rows
    )

    sources = [
        ("Inference results",      "bench_csv",  "step2_aic_benchmark/results.csv"),
        ("QID-QID BW results",     "qid_bw_csv", "step1_qid_qid_bw/qid_bandwidth_results.csv"),
        ("PCIe AER summary",       "pcie_json",  "pcie_summary.json"),
        ("dmesg log",              "dmesg_log",  "dmesg.log"),
        ("PowerStress PCIE",       "ps_pcie",    "step3_host_to_qid_bw/host_to_qid_pcie_bw.txt"),
        ("PowerStress PCIETX",     "ps_pcietx",  "step3_host_to_qid_bw/host_to_qid_pcietx_bw.txt"),
        ("PowerStress PCIERX",     "ps_pcierx",  "step3_host_to_qid_bw/host_to_qid_pcierx_bw.txt"),
    ]
    src_rows = []
    for label, key, expected in sources:
        found = file_status.get(key)
        if found:
            rel = os.path.relpath(found, run_dir)
            cell = (f'<td style="color:var(--pass);font-weight:600">&#10003; Found</td>'
                    f'<td style="font-size:11px;color:var(--muted)">{esc(rel)}</td>')
        else:
            cell = (f'<td style="color:var(--muted)">&#8212; Not found</td>'
                    f'<td style="font-size:11px;color:var(--muted)">{esc(expected)}</td>')
        src_rows.append(f"<tr><td>{esc(label)}</td>{cell}</tr>")

    err_html = ""
    if parse_errors:
        err_items = "".join(f"<li>{esc(e)}</li>" for e in parse_errors)
        err_html = (f'<div class="nodata-note" style="margin-top:10px">'
                    f'<strong>&#9888; Parse warnings:</strong>'
                    f'<ul style="margin:4px 0 0 16px">{err_items}</ul></div>')

    return f"""
<section class="sec" id="summary">
  <div class="stitle">Executive Summary
    <span class="badge" style="background:{badge_color};font-size:12px;padding:3px 12px;border-radius:12px;margin-left:10px">{badge_sym} {overall}</span>
  </div>
  <div class="sdesc">Benchmark run: <strong>{esc(os.path.basename(run_dir))}</strong> &nbsp;|&nbsp; {esc(run_date)}</div>
  {row1_html}
  {row2_html}
  {row3_html}
  {row4_html}
  <div class="crow">
    <div class="card" style="margin-bottom:0">
      <div class="ctit">Platform Configuration</div>
      <div class="tw"><table><thead><tr><th>Parameter</th><th>Value</th></tr></thead>
      <tbody>{config_html}</tbody></table></div>
    </div>
    <div class="card" style="margin-bottom:0">
      <div class="ctit">Data Sources</div>
      <div class="tw"><table><thead><tr><th>Test</th><th>Status</th><th>Path</th></tr></thead>
      <tbody>{"".join(src_rows)}</tbody></table></div>
      {err_html}
    </div>
  </div>
</section>"""


_LEVEL_COLORS = {
    "L1":    '"rgba(107,33,168,0.85)"',
    "L2":    '"rgba(30,64,175,0.85)"',
    "L3":    '"rgba(6,95,70,0.85)"',
    "CROSS": '"rgba(154,52,18,0.85)"',
}
_LEVEL_COLORS_SOLID = {
    "L1":    '"#6b21a8"',
    "L2":    '"#1e40af"',
    "L3":    '"#065f46"',
    "CROSS": '"#9a3412"',
}


def _pcie_scope(level: str, dev_ids: List[str], socs_per_card: int) -> str:
    lv = level.upper() if level else ""
    if lv == "L2":
        cards = sorted({card_for_qid(int(d), socs_per_card) for d in dev_ids if d.isdigit()})
        return f"L2 switch (Card {cards[0]})" if cards else "L2 (card-local)"
    if lv == "L3":
        cards = sorted({card_for_qid(int(d), socs_per_card) for d in dev_ids if d.isdigit()})
        if cards:
            return f"L3 switch (Cards {cards[0]}\u2013{cards[-1]})"
        return "L3 (intra-switch)"
    if lv == "CROSS":
        cards = sorted({card_for_qid(int(d), socs_per_card) for d in dev_ids if d.isdigit()})
        if len(cards) >= 2:
            return f"L3+L3 cross-switch (Cards {cards[0]}\u2013{cards[-1]})"
        return "CROSS (inter-L3)"
    if lv == "L1":
        return "L1 switch (cluster-local)"
    if dev_ids:
        cards = sorted({card_for_qid(int(d), socs_per_card) for d in dev_ids if d.isdigit()})
        if len(cards) == 1:
            return f"L2 switch (Card {cards[0]})"
        return f"Multi-card (Cards {cards[0]}\u2013{cards[-1]})"
    return "\u2014"


def build_inference_section(bench_rows: List[Dict], socs_per_card: int = 24) -> str:
    if not bench_rows:
        return """<section class="sec" id="inference">
  <div class="stitle">Inference Benchmark</div>
  <div class="nodata-note">&#8212; Inference benchmark was not run (no results.csv found).</div>
</section>"""

    valid = [r for r in bench_rows if safe_float(r.get("ttft_ms", 0)) > 0]
    pass_count = sum(1 for r in bench_rows if r.get("instance_status", "").upper() == "PASS")
    total = len(bench_rows)

    avg_ttft = sum(safe_float(r["ttft_ms"]) for r in valid) / len(valid) if valid else 0
    avg_tpot = sum(safe_float(r["tpot_ms"]) for r in valid) / len(valid) if valid else 0
    avg_dtps = sum(safe_float(r["decode_tps"]) for r in valid) / len(valid) if valid else 0
    avg_ttps = sum(safe_float(r["total_tps"]) for r in valid) / len(valid) if valid else 0

    levels_present = []
    for r in bench_rows:
        lv = r.get("level", "").strip().upper() or "L2"
        if lv not in levels_present:
            levels_present.append(lv)

    # ── Level display names ───────────────────────────────────────────────
    _INF_LV_NAME = {
        "L1": "Cluster-Local", "L2": "Card-Local",
        "L3": "Intra-Switch",  "CROSS": "Cross-Switch",
    }

    # ── Per-level status cards ────────────────────────────────────────────
    level_status_cards = []
    for lv in levels_present:
        lv_rows_all = [r for r in bench_rows if (r.get("level", "").strip().upper() or "L2") == lv]
        lv_pass  = sum(1 for r in lv_rows_all if r.get("instance_status", "").upper() == "PASS")
        lv_total = len(lv_rows_all)
        lv_valid = [r for r in lv_rows_all if safe_float(r.get("ttft_ms", 0)) > 0]
        lv_avg_ttft = sum(safe_float(r["ttft_ms"]) for r in lv_valid) / len(lv_valid) if lv_valid else 0
        lv_avg_dtps = sum(safe_float(r["decode_tps"]) for r in lv_valid) / len(lv_valid) if lv_valid else 0
        lv_status  = "PASS" if lv_pass == lv_total else ("FAIL" if lv_pass == 0 else "PARTIAL")
        lv_col     = _LEVEL_COLOR_MAP.get(lv, "#64748b")
        lv_cls     = {"PASS": "pass", "FAIL": "fail", "PARTIAL": "warn"}.get(lv_status, "")
        lv_display = _INF_LV_NAME.get(lv, lv)
        level_status_cards.append(
            f'<div class="sb {lv_cls}" style="border-top:3px solid {lv_col};min-width:160px">'
            f'<div style="margin-bottom:4px">'
            f'<span style="background:#e0e7ff;color:#3730a3;font-size:10px;padding:1px 5px;'
            f'border-radius:3px;font-weight:700;margin-right:4px">TC1</span>'
            f'<span style="background:{lv_col};color:#fff;font-size:11px;padding:2px 8px;'
            f'border-radius:4px;font-weight:700">{esc(lv_display)}</span>'
            f'</div>'
            f'<div class="val" style="font-size:18px">{lv_status}</div>'
            f'<div class="lbl">{lv_pass}/{lv_total} PASS</div>'
            f'<div style="font-size:10px;color:var(--muted);margin-top:3px">'
            f'TTFT: {fmt(lv_avg_ttft)}ms &nbsp;|&nbsp; TPS: {fmt(lv_avg_dtps, 1)}'
            f'</div>'
            f'</div>'
        )
    level_status_html = (
        '<div class="sg" style="margin-bottom:16px">' + "".join(level_status_cards) + '</div>'
        if level_status_cards else ""
    )

    inst_labels = []
    inst_ttft   = []
    inst_dtps   = []
    inst_colors_ttft = []
    inst_colors_dtps = []

    for i, r in enumerate(bench_rows):
        lv = r.get("level", "").strip().upper() or "L2"
        inst_labels.append(f"{lv}#{i}")
        inst_ttft.append(round(safe_float(r.get("ttft_ms", 0)), 2))
        inst_dtps.append(round(safe_float(r.get("decode_tps", 0)), 3))
        col = _LEVEL_COLORS_SOLID.get(lv, '"#64748b"')
        inst_colors_ttft.append(col)
        inst_colors_dtps.append(col)

    ttft_vals = [v for v in inst_ttft if v > 0]
    dtps_vals = [v for v in inst_dtps if v > 0]
    ttft_min = round(max(0, min(ttft_vals) * 0.99), 1) if ttft_vals else 0
    ttft_max = round(max(ttft_vals) * 1.01, 1) if ttft_vals else 1
    dtps_min = round(max(0, min(dtps_vals) * 0.99), 3) if dtps_vals else 0
    dtps_max = round(max(dtps_vals) * 1.01, 3) if dtps_vals else 1

    bg_ttft = "[" + ", ".join(inst_colors_ttft) + "]"
    bg_dtps = "[" + ", ".join(inst_colors_dtps) + "]"

    level_avg_ttft = {}
    level_avg_dtps = {}
    for lv in levels_present:
        lv_rows = [r for r in valid if (r.get("level", "").strip().upper() or "L2") == lv]
        if lv_rows:
            level_avg_ttft[lv] = round(sum(safe_float(r["ttft_ms"]) for r in lv_rows) / len(lv_rows), 2)
            level_avg_dtps[lv] = round(sum(safe_float(r["decode_tps"]) for r in lv_rows) / len(lv_rows), 3)

    chart_ttft = bar_chart(
        "inf_ttft", inst_labels,
        [{"label": "TTFT (ms)", "data": inst_ttft, "bg": bg_ttft}],
        y_label="ms", y_min=ttft_min, y_max=ttft_max,
        font_size=9, max_rotation=45
    )
    chart_dtps = bar_chart(
        "inf_dtps", inst_labels,
        [{"label": "Decode TPS", "data": inst_dtps, "bg": bg_dtps}],
        y_label="TPS", y_min=dtps_min, y_max=dtps_max,
        font_size=9, max_rotation=45
    )

    level_labels_cmp = list(level_avg_ttft.keys())
    level_ttft_vals  = [level_avg_ttft[lv] for lv in level_labels_cmp]
    level_dtps_vals  = [level_avg_dtps.get(lv, 0) for lv in level_labels_cmp]
    level_colors     = "[" + ", ".join(_LEVEL_COLORS_SOLID.get(lv, '"#64748b"') for lv in level_labels_cmp) + "]"

    chart_cmp_ttft = bar_chart(
        "inf_cmp_ttft", level_labels_cmp,
        [{"label": "Avg TTFT (ms)", "data": level_ttft_vals, "bg": level_colors}],
        y_label="ms"
    )
    chart_cmp_dtps = bar_chart(
        "inf_cmp_dtps", level_labels_cmp,
        [{"label": "Avg Decode TPS", "data": level_dtps_vals, "bg": level_colors}],
        y_label="TPS"
    )

    legend_items = []
    _INF_LV_DESC = {
        "L1": "Cluster-Local — QIDs within the same L1 cluster switch",
        "L2": "Card-Local — QIDs within the same AI200 card (L2 switch)",
        "L3": "Intra-Switch — QIDs across cards under the same L3 switch",
        "CROSS": "Cross-Switch — QIDs spanning multiple L3 switches",
    }
    for lv in levels_present:
        col  = _LEVEL_COLOR_MAP.get(lv, "#64748b")
        name = _INF_LV_NAME.get(lv, lv)
        desc = _INF_LV_DESC.get(lv, lv)
        legend_items.append(
            f'<span style="display:inline-flex;align-items:center;gap:5px;margin-right:14px">'
            f'<span style="width:14px;height:14px;border-radius:3px;background:{col};display:inline-block"></span>'
            f'<strong>{esc(name)}</strong> \u2013 <span style="color:var(--muted)">{esc(desc)}</span></span>'
        )
    legend_html = '<div style="margin-bottom:12px;font-size:12px">' + "".join(legend_items) + '</div>'

    table_rows = []
    for i, r in enumerate(bench_rows):
        dev     = r.get("device_id", str(i))
        lv      = r.get("level", "").strip().upper() or "L2"
        dev_ids = [d.strip() for d in str(dev).split(",") if d.strip().isdigit()]
        scope   = _pcie_scope(lv, dev_ids, socs_per_card)
        status  = r.get("instance_status", "").upper() or "N/A"
        lv_col  = _LEVEL_COLOR_MAP.get(lv, "#64748b")
        table_rows.append(
            f'<tr><td class="num">{i}</td>'
            f'<td><span style="background:{lv_col};color:#fff;font-size:11px;padding:2px 7px;border-radius:4px;font-weight:600">{esc(lv)}</span></td>'
            f'<td class="num">{esc(dev)}</td>'
            f'<td style="font-size:11px;color:#475569">{esc(scope)}</td>'
            f'<td class="num">{fmt(safe_float(r.get("load_time_s", 0)))}</td>'
            f'<td class="num">{fmt(safe_float(r.get("ttft_ms", 0)))}</td>'
            f'<td class="num">{fmt(safe_float(r.get("tpot_ms", 0)))}</td>'
            f'<td class="num hl">{fmt(safe_float(r.get("decode_tps", 0)))}</td>'
            f'<td class="num">{fmt(safe_float(r.get("total_tps", 0)))}</td>'
            f'<td>{status_badge(status)}</td></tr>'
        )
    table_rows.append(
        f'<tr class="avg-row"><td colspan="4"><strong>Average ({len(valid)} valid instances)</strong></td>'
        f'<td class="num">\u2014</td>'
        f'<td class="num">{fmt(avg_ttft)}</td><td class="num">{fmt(avg_tpot)}</td>'
        f'<td class="num hl">{fmt(avg_dtps)}</td><td class="num">{fmt(avg_ttps)}</td>'
        f'<td></td></tr>'
    )

    qpc = bench_rows[0].get("qpc", "N/A") if bench_rows else "N/A"
    inst_status_cls = "pass" if pass_count == total else ("warn" if pass_count > 0 else "fail")
    levels_str = " + ".join(_INF_LV_NAME.get(lv, lv) for lv in levels_present) if levels_present else "\u2014"

    return f"""
<section class="sec" id="inference">
  <div class="stitle"><span class="btc">TC1</span> LLM Inference Benchmark</div>
  <div class="sdesc">QPC: {esc(qpc)} &nbsp;|&nbsp; {total} instances &nbsp;|&nbsp; Levels: {esc(levels_str)}</div>
  {legend_html}
  {level_status_html}
  <div class="sg">
    <div class="sb {inst_status_cls}">
      <div class="val">{pass_count}/{total}</div><div class="lbl">Instances PASS</div>
    </div>
    <div class="sb"><div class="val">{fmt(avg_ttft)}</div><div class="lbl">Avg TTFT (ms)</div></div>
    <div class="sb"><div class="val">{fmt(avg_tpot)}</div><div class="lbl">Avg TPOT (ms)</div></div>
    <div class="sb pass"><div class="val">{fmt(avg_dtps)}</div><div class="lbl">Avg Decode TPS</div></div>
    <div class="sb pass"><div class="val">{fmt(avg_ttps)}</div><div class="lbl">Avg Total TPS</div></div>
  </div>
  <div class="card">
    <div class="ctit">TTFT (ms) \u2013 All {total} Instances by Level</div>
    <canvas id="inf_ttft" style="max-height:220px"></canvas>
  </div>
  <div class="card">
    <div class="ctit">Decode TPS \u2013 All {total} Instances by Level</div>
    <canvas id="inf_dtps" style="max-height:220px"></canvas>
  </div>
  <div class="crow">
    <div class="cbox"><div class="ctitle">Avg TTFT by Level (ms)</div><canvas id="inf_cmp_ttft"></canvas></div>
    <div class="cbox"><div class="ctitle">Avg Decode TPS by Level</div><canvas id="inf_cmp_dtps"></canvas></div>
  </div>
  <button class="cbb" onclick="tog('inf_tbl',this)">&#9660; Show All {total} Instance Results</button>
  <div class="cbc" id="inf_tbl">
    <div class="tw"><table>
      <thead><tr>
        <th>Inst</th><th>Level</th><th>Device(s)</th><th>PCIe Scope</th><th>Load(s)</th>
        <th>TTFT(ms)</th><th>TPOT(ms)</th><th>Decode TPS</th><th>Total TPS</th><th>Status</th>
      </tr></thead>
      <tbody>{"".join(table_rows)}</tbody>
    </table></div>
  </div>
  <script>{chart_ttft}\n{chart_dtps}\n{chart_cmp_ttft}\n{chart_cmp_dtps}</script>
</section>"""


def build_qid_bw_section(qid_bw_rows: List[Dict], socs_per_card: int = 24) -> str:
    if not qid_bw_rows:
        return """<section class="sec" id="tc3">
  <div class="stitle"><span class="btc">TC3</span> SOC-to-SOC Bandwidth</div>
  <div class="nodata-note">&#8212; QID-QID bandwidth test was not run (no qid_bandwidth_results.csv found).</div>
</section>"""

    with_data = [r for r in qid_bw_rows if safe_float(r.get("count", 0)) > 0]
    no_data   = [r for r in qid_bw_rows if safe_float(r.get("count", 0)) == 0]

    _ALL_PATHS = ["L1-L1(inside-cluster)", "L1-L2-L1(across-cluster)", "L1-L2-L3-L2-L1(across-card)", "L1-L2-L3-L3-L2-L1(across-isl)"]
    path_rows: Dict[str, List] = {p: [] for p in _ALL_PATHS}
    for r in with_data:
        src = int(r.get("src_qid", 0))
        dst = int(r.get("dst_qid", 0))
        p   = pcie_path_for_pair(src, dst, socs_per_card)
        path_rows.setdefault(p, []).append(r)

    def _avg_bw(rows_list):
        return (sum(safe_float(r.get("avg_gbps", 0)) for r in rows_list) / len(rows_list)
                if rows_list else 0)

    avg_by_path = {p: _avg_bw(path_rows[p]) for p in _ALL_PATHS}

    chart_labels = [f"{r.get('src_qid','?')}\u2194{r.get('dst_qid','?')}" for r in with_data]
    chart_bw     = [safe_float(r.get("avg_gbps", 0)) for r in with_data]
    chart_bg     = [
        _PATH_CHART_COLOR.get(
            pcie_path_for_pair(int(r.get("src_qid", 0)), int(r.get("dst_qid", 0)), socs_per_card),
            '"rgba(100,116,139,0.85)"'
        )
        for r in with_data
    ]

    nodata_html = ""
    if no_data:
        pairs_str = ", ".join(
            f"QID {r.get('src_qid','?')} \u2194 QID {r.get('dst_qid','?')}" for r in no_data
        )
        nodata_html = (f'<div class="nodata-note"><strong>&#9888; No Bandwidth Data</strong> '
                       f'for {len(no_data)} pair(s) (Count=0): {esc(pairs_str)}</div>')

    _OUTLIER_PCT = 5.0

    table_rows = []
    for i, r in enumerate(qid_bw_rows):
        src   = int(r.get("src_qid", 0))
        dst   = int(r.get("dst_qid", 0))
        count = safe_float(r.get("count", 0))
        pcie_path = pcie_path_for_pair(src, dst, socs_per_card)
        if count > 0:
            pair_bw   = safe_float(r.get("avg_gbps", 0))
            path_avg  = avg_by_path.get(pcie_path, 0)
            is_outlier = (path_avg > 0 and
                          abs(pair_bw - path_avg) / path_avg * 100 > _OUTLIER_PCT)
            if is_outlier:
                deviation = (pair_bw - path_avg) / path_avg * 100
                dev_str   = f"+{deviation:.1f}%" if deviation > 0 else f"{deviation:.1f}%"
                row_style = (' style="background:#fecaca;" title="BW outlier: ' + dev_str +
                             ' from path avg ' + fmt(path_avg, 2) + ' GB/s"')
                bw_cell   = (f'<td class="num" style="color:#b91c1c;font-weight:700">'
                             f'{fmt(pair_bw)} &#9888;</td>')
            else:
                row_style = ""
                bw_cell   = f'<td class="hl">{fmt(pair_bw)}</td>'
            path_cell = f'<td>{pcie_path_badge(pcie_path)}</td>'
            min_cell  = f'<td class="num">{fmt(safe_float(r.get("min_gbps", 0)))}</td>'
            max_cell  = f'<td class="num">{fmt(safe_float(r.get("max_gbps", 0)))}</td>'
        else:
            row_style = ' style="background:#fee2e2;"'
            path_cell = f'<td>{status_badge("FAIL")}</td>'
            bw_cell   = f'<td>{status_badge("FAIL")}</td>'
            min_cell  = '<td class="num">\u2014</td>'
            max_cell  = '<td class="num">\u2014</td>'
        table_rows.append(
            f'<tr{row_style}>'
            f'<td class="num">{i + 1}</td>'
            f'<td class="num">{src}</td>'
            f'<td class="num">{dst}</td>'
            f'{path_cell}'
            f'<td class="num">{int(count)}</td>'
            f'{min_cell}{bw_cell}{max_cell}'
            f'</tr>'
        )

    chart_bw_js = bar_chart(
        "mq_bw", chart_labels,
        [{"label": "BW (GB/s)", "data": chart_bw,
          "bg": "[" + ", ".join(chart_bg) + "]"}],
        y_label="GB/s", y_min=0, font_size=10, max_rotation=45,
    )

    cat_labels  = [p for p in _ALL_PATHS if path_rows[p]]
    cat_vals    = [round(avg_by_path[p], 2) for p in cat_labels]
    cat_colors  = "[" + ", ".join(
        _PATH_CHART_COLOR.get(p, '"rgba(100,116,139,0.85)"') for p in cat_labels
    ) + "]"
    chart_cat_js = bar_chart(
        "mq_cat", cat_labels,
        [{"label": "Avg BW (GB/s)", "data": cat_vals, "bg": cat_colors}],
        y_label="GB/s", y_min=0,
    )

    _PATH_COLOR_HEX = {
        "L1-L1(inside-cluster)":              "#6b21a8",
        "L1-L2-L1(across-cluster)":           "#1e40af",
        "L1-L2-L3-L2-L1(across-card)":    "#991b1b",
        "L1-L2-L3-L3-L2-L1(across-isl)": "#9a3412",
    }
    _PATH_DESC = {
        "L1-L1(inside-cluster)":              "Cluster-local (same L1 switch)",
        "L1-L2-L1":           "Cross-cluster, same card (through L2 switch)",
        "L1-L2-L3-L2-L1(across-card)":    "Cross-card, same L3 switch",
        "L1-L2-L3-L3-L2-L1(across-isl)": "Cross-card, different L3 switches (CROSS)",
    }
    legend_items = []
    for p in _ALL_PATHS:
        if not path_rows[p]:
            continue
        col  = _PATH_COLOR_HEX.get(p, "#64748b")
        desc = _PATH_DESC.get(p, p)
        legend_items.append(
            f'<span style="display:inline-flex;align-items:center;gap:5px;margin-right:16px">'
            f'<span style="width:14px;height:14px;border-radius:3px;background:{col};'
            f'display:inline-block"></span>'
            f'<code style="font-size:12px;font-weight:700">{esc(p)}</code>'
            f'<span style="font-size:12px;color:#475569"> \u2013 {esc(desc)}</span></span>'
        )
    legend_html = (
        '<div style="margin-bottom:14px;display:flex;flex-wrap:wrap;gap:6px">'
        + "".join(legend_items) + '</div>'
    ) if legend_items else ""

    pairs_cls  = "pass" if not no_data else "fail"
    nodata_cls = "fail" if no_data else "pass"
    overall_bw_status = "PASS" if not no_data and with_data else "FAIL"

    stats_items = [
        f'<div class="sb"><div class="val">{len(qid_bw_rows)}</div><div class="lbl">Total Pairs</div></div>',
        f'<div class="sb {pairs_cls}"><div class="val">{len(with_data)}/{len(qid_bw_rows)}</div><div class="lbl">Pairs with Data</div></div>',
        f'<div class="sb {nodata_cls}"><div class="val">{len(no_data)}</div><div class="lbl">No BW Data</div></div>',
    ]
    for p in _ALL_PATHS:
        if not path_rows[p]:
            continue
        avg_v = avg_by_path[p]
        stats_items.append(
            f'<div class="sb pass"><div class="val">{fmt(avg_v, 2)}</div>'
            f'<div class="lbl">{esc(p)} Avg (GB/s)</div></div>'
        )
    stats_html = '<div class="sg">' + "".join(stats_items) + '</div>'

    return f"""
<section class="sec" id="tc3">
  <div class="stitle"><span class="btc">TC3</span> SOC-to-SOC Bandwidth &nbsp;{status_badge(overall_bw_status)}</div>
  <div class="sdesc">All QID-QID bandwidth test pairs. PCIe switch path is derived from QID topology.
    Pairs with no bandwidth data are marked <strong>FAIL</strong>.
    Rows highlighted in <span style="background:#fecaca;padding:1px 5px;border-radius:3px;font-size:11px;font-weight:600;color:#b91c1c">red &#9888;</span>
    deviate more than &plusmn;{_OUTLIER_PCT:.0f}% from their path-type average.</div>
  {legend_html}
  {nodata_html}
  {stats_html}
  <div class="crow" style="grid-template-columns:1.4fr 1fr">
    <div class="cbox">
      <div class="ctitle">SOC-to-SOC BW per Pair (GB/s) \u2013 coloured by PCIe path</div>
      <canvas id="mq_bw"></canvas>
    </div>
    <div class="cbox">
      <div class="ctitle">Avg BW by PCIe Switch Path (GB/s)</div>
      <canvas id="mq_cat"></canvas>
    </div>
  </div>
  <button class="cbb" onclick="tog('tc3_tbl',this)">&#9660; Show All {len(qid_bw_rows)} Pair Results</button>
  <div class="cbc" id="tc3_tbl">
    <div class="tw"><table>
      <thead><tr>
        <th>#</th><th>QID Src</th><th>QID Dst</th>
        <th>PCIe Switch Path</th>
        <th>Count</th><th>Min (GB/s)</th><th>Avg (GB/s)</th><th>Max (GB/s)</th>
      </tr></thead>
      <tbody>{"".join(table_rows)}</tbody>
    </table></div>
  </div>
  <script>{chart_bw_js}\n{chart_cat_js}</script>
</section>"""


def build_pcie_bw_section(ps_data: Dict[str, List[Dict]],
                           ps_files: Dict[str, Optional[str]],
                           qid_bdf_map: Dict[int, str],
                           socs_per_card: int = 24) -> str:
    any_file_found = any(p and os.path.exists(p) for p in ps_files.values())
    workloads = list(ps_data.keys()) if ps_data else []

    if not workloads and not any_file_found:
        return """<section class="sec" id="tc4">
  <div class="stitle"><span class="btc">TC4</span> HOST-SOC PCIe Bandwidth</div>
  <div class="nodata-note">&#8212; HOST-SOC PCIe bandwidth test was not run (no PowerStress output found).</div>
</section>"""

    workload_sections = []
    for wl in ["PCIE", "PCIETX", "PCIERX"]:
        devices = ps_data.get(wl, [])
        if not devices:
            continue
        total    = len(devices)
        pass_cnt = sum(1 for d in devices if d.get("status", "").upper() == "PASS")
        rows_html = []
        for d in devices:
            qid     = d.get("qid", "?")
            bdf     = qid_bdf_map.get(int(qid), "\u2014") if str(qid).isdigit() else "\u2014"
            status  = d.get("status", "FAIL")
            avg_bw  = d.get("bw_gbps", 0)
            peak_bw = d.get("peak_bw_gbps", 0)
            min_pwr = d.get("min_power", "\u2014")
            max_pwr = d.get("max_power", "\u2014")
            min_tmp = d.get("min_temp",  "\u2014")
            max_tmp = d.get("max_temp",  "\u2014")
            rows_html.append(
                f'<tr>'
                f'<td class="num">{qid}</td>'
                f'<td style="font-family:monospace;font-size:11px">{esc(bdf)}</td>'
                f'<td class="num hl">{fmt(avg_bw)}</td>'
                f'<td class="num">{fmt(peak_bw)}</td>'
                f'<td class="num">{esc(min_pwr)} / {esc(max_pwr)}</td>'
                f'<td class="num">{esc(min_tmp)} / {esc(max_tmp)}</td>'
                f'<td>{status_badge(status)}</td>'
                f'</tr>'
            )
        wl_id = wl.lower() + "_tbl"
        workload_sections.append(
            f'<button class="cbb" onclick="tog(\'{wl_id}\',this)">&#9660; Show {wl} \u2013 {pass_cnt}/{total} PASS</button>'
            f'<div class="cbc" id="{wl_id}"><div class="tw"><table>'
            f'<thead><tr>'
            f'<th style="text-align:right">QID</th><th>BDF Address</th>'
            f'<th style="text-align:right">Avg BW (GB/s)</th>'
            f'<th style="text-align:right">Peak BW (GB/s)</th>'
            f'<th style="text-align:right">Power (Min/Max)</th>'
            f'<th style="text-align:right">Temp (Min/Max)</th>'
            f'<th>Status</th></tr></thead>'
            f'<tbody>{"".join(rows_html)}</tbody>'
            f'</table></div></div>'
        )

    all_pcie = ps_data.get("PCIE",   [])
    all_tx   = ps_data.get("PCIETX", [])
    all_rx   = ps_data.get("PCIERX", [])
    pcie_pass = sum(1 for d in all_pcie if d.get("status", "").upper() == "PASS")
    tx_pass   = sum(1 for d in all_tx   if d.get("status", "").upper() == "PASS")
    rx_pass   = sum(1 for d in all_rx   if d.get("status", "").upper() == "PASS")
    peak_pcie = max((d.get("bw_gbps", 0) for d in all_pcie), default=0)
    peak_tx   = max((d.get("bw_gbps", 0) for d in all_tx),   default=0)
    peak_rx   = max((d.get("bw_gbps", 0) for d in all_rx),   default=0)

    pcie_cls = "pass" if pcie_pass == len(all_pcie) and all_pcie else ("warn" if all_pcie else "")
    tx_cls   = "pass" if tx_pass   == len(all_tx)   and all_tx   else ("warn" if all_tx   else "")
    rx_cls   = "pass" if rx_pass   == len(all_rx)   and all_rx   else ("warn" if all_rx   else "")

    return (
        f'<section class="sec" id="tc4">'
        f'<div class="stitle"><span class="btc">TC4</span> HOST-SOC PCIe Bandwidth</div>'
        f'<div class="sdesc">PowerStress workloads: PCIE (bidirectional), PCIETX, PCIERX.</div>'
        f'<div class="sg">'
        f'<div class="sb {pcie_cls}"><div class="val">{pcie_pass}/{len(all_pcie)}</div><div class="lbl">PCIE (Bidir) Pass</div></div>'
        f'<div class="sb {tx_cls}"><div class="val">{tx_pass}/{len(all_tx)}</div><div class="lbl">PCIETX Pass</div></div>'
        f'<div class="sb {rx_cls}"><div class="val">{rx_pass}/{len(all_rx)}</div><div class="lbl">PCIERX Pass</div></div>'
        f'<div class="sb"><div class="val">{fmt(peak_pcie, 2)}</div><div class="lbl">Peak PCIE (GB/s)</div></div>'
        f'<div class="sb"><div class="val">{fmt(peak_tx, 2)}</div><div class="lbl">Peak TX (GB/s)</div></div>'
        f'<div class="sb"><div class="val">{fmt(peak_rx, 2)}</div><div class="lbl">Peak RX (GB/s)</div></div>'
        f'</div>'
        f'{"".join(workload_sections)}'
        f'</section>'
    )


def build_dmesg_section(dmesg_lines: List[str], pcie_data: Dict) -> str:
    _TLP_RE  = re.compile(r'Bad\s+TLP\s+count\s+(\d+)',  re.IGNORECASE)
    _DLLP_RE = re.compile(r'Bad\s+DLLP\s+count\s+(\d+)', re.IGNORECASE)
    max_bad_tlp  = 0
    max_bad_dllp = 0
    for line in (dmesg_lines or []):
        m = _TLP_RE.search(line)
        if m:
            max_bad_tlp  = max(max_bad_tlp,  int(m.group(1)))
        m = _DLLP_RE.search(line)
        if m:
            max_bad_dllp = max(max_bad_dllp, int(m.group(1)))

    aer_html = ""
    if pcie_data:
        summary    = pcie_data.get("summary", {})
        aer        = summary.get("total_aer_errors", {})
        ts         = summary.get("timestamp", "N/A")
        total_bdfs = summary.get("total_bdfs", 0)
        corr       = aer.get("correctable", 0)
        uncorr     = aer.get("uncorrectable", 0)
        root       = aer.get("root_error", 0)
        total_aer  = aer.get("total", 0)
        tlp_cls  = "fail" if max_bad_tlp  > 0 else "pass"
        dllp_cls = "fail" if max_bad_dllp > 0 else "pass"
        aer_html = (
            f'<div class="card">'
            f'<div class="ctit">PCIe AER Error Summary</div>'
            f'<div class="sg" style="margin-bottom:10px">'
            f'<div class="sb {tlp_cls}"><div class="val">{max_bad_tlp}</div><div class="lbl">Max Bad TLP</div></div>'
            f'<div class="sb {dllp_cls}"><div class="val">{max_bad_dllp}</div><div class="lbl">Max Bad DLLP</div></div>'
            f'</div>'
            f'<div class="tw"><table>'
            f'<thead><tr><th>Timestamp</th><th>Total BDFs</th><th>Corr</th><th>Uncorr</th><th>Root</th><th>Total AER</th><th>Result</th></tr></thead>'
            f'<tbody><tr>'
            f'<td>{esc(ts)}</td>'
            f'<td class="num">{total_bdfs}</td>'
            f'<td class="num">{corr}</td>'
            f'<td class="num">{uncorr}</td>'
            f'<td class="num">{root}</td>'
            f'<td class="num">{total_aer}</td>'
            f'<td>{status_badge("PASS" if total_aer == 0 else "FAIL")}</td>'
            f'</tr></tbody></table></div></div>'
        )

    dmesg_rows = []
    dmesg_warn_count = 0
    dmesg_dma_count  = 0
    dmesg_info_count = 0
    for line in (dmesg_lines or [])[:200]:
        line_lower = line.lower()
        if "error" in line_lower or "fail" in line_lower or "warn" in line_lower:
            row_style = ' style="background:#fff7ed"'
            type_cell = '<td style="font-weight:600;color:#92400e">Warning/Error</td>'
            row_type  = "warn"
            dmesg_warn_count += 1
        elif "dma" in line_lower and "init" in line_lower:
            row_style = ' style="background:#f0fdf4"'
            type_cell = '<td style="font-weight:600;color:#166534">DMA Init</td>'
            row_type  = "dma"
            dmesg_dma_count += 1
        else:
            row_style = ""
            type_cell = "<td>Info</td>"
            row_type  = "info"
            dmesg_info_count += 1
        ts_match = re.match(r'^\[([^\]]+)\]', line)
        ts_str = ts_match.group(1) if ts_match else ""
        msg    = line[len(ts_match.group(0)):].strip() if ts_match else line
        dmesg_rows.append(
            f'<tr{row_style} data-type="{row_type}">'
            f'<td class="num">{esc(ts_str)}</td>'
            f'{type_cell}'
            f'<td>{esc(msg[:200])}</td></tr>'
        )

    if dmesg_rows:
        n = len(dmesg_lines or [])
        shown = len(dmesg_rows)
        filter_js = (
            "function dmesgFilter(){"
            "var t=document.getElementById('dmsg_type').value;"
            "var q=document.getElementById('dmsg_q').value.toLowerCase();"
            "var rows=document.querySelectorAll('#dmesg_tbl tbody tr');"
            "var c=0;"
            "rows.forEach(function(r){"
            "var rt=r.getAttribute('data-type')||'info';"
            "var rm=r.textContent.toLowerCase();"
            "var ok=(t==='all'||rt===t)&&(q===''||rm.includes(q));"
            "r.style.display=ok?'':'none';"
            "if(ok)c++;"
            "});"
            "document.getElementById('dmsg_cnt').textContent=c;"
            "}"
        )
        filter_ui = (
            f'<div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;'
            f'margin-bottom:8px;padding:8px;background:#f8fafc;border:1px solid var(--border);'
            f'border-radius:6px">'
            f'<span style="font-size:12px;font-weight:600;color:var(--hdr)">Filter:</span>'
            f'<select id="dmsg_type" onchange="dmesgFilter()" '
            f'style="font-size:12px;padding:4px 8px;border:1px solid var(--border);'
            f'border-radius:4px;background:#fff;cursor:pointer">'
            f'<option value="all">All ({shown})</option>'
            f'<option value="warn">Warning/Error ({dmesg_warn_count})</option>'
            f'<option value="dma">DMA Init ({dmesg_dma_count})</option>'
            f'<option value="info">Info ({dmesg_info_count})</option>'
            f'</select>'
            f'<input id="dmsg_q" type="text" placeholder="&#128269; Search messages..." '
            f'oninput="dmesgFilter()" '
            f'style="font-size:12px;padding:4px 10px;border:1px solid var(--border);'
            f'border-radius:4px;flex:1;min-width:180px;max-width:360px">'
            f'<span style="font-size:11px;color:var(--muted)">'
            f'Showing <strong id="dmsg_cnt">{shown}</strong> of {n} line(s)'
            f'</span>'
            f'</div>'
        )
        dmesg_html = (
            f'<button class="cbb" onclick="tog(\'dmesg_tbl\',this)">&#9660; Show dmesg Log ({n} lines, showing first {min(200, n)})</button>'
            f'<div class="cbc" id="dmesg_tbl">'
            f'{filter_ui}'
            f'<div class="tw"><table>'
            f'<thead><tr><th>Timestamp</th><th>Type</th><th>Message</th></tr></thead>'
            f'<tbody>{"".join(dmesg_rows)}</tbody>'
            f'</table></div>'
            f'<script>{filter_js}</script>'
            f'</div>'
        )
    elif dmesg_lines is not None and len(dmesg_lines) == 0 and not pcie_data:
        dmesg_html = '<div class="nodata-note">&#8212; dmesg log was not collected.</div>'
    else:
        dmesg_html = '<div class="nodata-note">No dmesg entries found.</div>'

    aer_total = pcie_data.get("summary", {}).get("total_aer_errors", {}).get("total", 0) if pcie_data else 0
    aer_sb_cls = "pass" if aer_total == 0 and pcie_data else ("fail" if aer_total > 0 else "")
    dmesg_count = len(dmesg_lines) if dmesg_lines else 0

    return (
        f'<section class="sec" id="dmesg">'
        f'<div class="stitle">System Events \u2013 dmesg and PCIe AER</div>'
        f'<div class="sdesc">Kernel events, AER error counts, and Bad TLP / DLLP statistics.</div>'
        f'<div class="sg">'
        f'<div class="sb {aer_sb_cls}"><div class="val">{"&mdash;" if not pcie_data else aer_total}</div><div class="lbl">AER Errors</div></div>'
        f'<div class="sb"><div class="val">{"&mdash;" if not dmesg_lines else dmesg_count}</div><div class="lbl">dmesg Lines</div></div>'
        f'</div>'
        f'{aer_html}'
        f'{dmesg_html}'
        f'</section>'
    )


# ---------------------------------------------------------------------------
# PCIe Topology Visualization — horizontal RC → L3 → AI200 Card → L2 → L1 → SoC
# ---------------------------------------------------------------------------

# Depth mapping in pcie_summary.json topology:
#   depth 0 : RC
#   depth 1 : L3 upstream port  → "L3 Switch"
#   depth 2 : L3 downstream port → AI200 card boundary (not a BDF)
#   depth 3 : L2 upstream port   → "L2 Switch"  [inside AI200 card]
#   depth 4 : L2 downstream port → connector to L1
#   depth 5 : L1 upstream port   → "L1 Switch"  [inside AI200 card]
#   depth 6 : L1 downstream port → connector to SOC
#   depth 7 : SOC endpoint       → "SoC"        [inside AI200 card]

_TOPO_GEN_ORDER = ["2.5GT/s", "5GT/s", "8GT/s", "16GT/s", "32GT/s", "64GT/s"]
_TOPO_GEN_LABEL = {
    "2.5GT/s": "Gen1 (2.5GT/s)", "5GT/s": "Gen2 (5GT/s)",
    "8GT/s":   "Gen3 (8GT/s)",   "16GT/s": "Gen4 (16GT/s)",
    "32GT/s":  "Gen5 (32GT/s)",  "64GT/s": "Gen6 (64GT/s)",
}
_TOPO_GEN5_PLUS = {"32GT/s", "64GT/s"}


def _topo_speed_to_gen(speed: str) -> str:
    return {"2.5GT/s": "Gen1", "5GT/s": "Gen2", "8GT/s": "Gen3",
            "16GT/s": "Gen4", "32GT/s": "Gen5", "64GT/s": "Gen6"}.get(speed, "?")


def _topo_bw_gbps(speed: str, width: str) -> float:
    gt    = {"2.5GT/s": 2.5, "5GT/s": 5.0, "8GT/s": 8.0,
             "16GT/s": 16.0, "32GT/s": 32.0, "64GT/s": 64.0}.get(speed, 0)
    lanes = {"x1": 1, "x2": 2, "x4": 4, "x8": 8, "x16": 16}.get(width, 0)
    if gt == 0 or lanes == 0:
        return 0.0
    return round(gt * lanes * (0.985 if gt >= 8.0 else 0.8) / 8, 1)


def _topo_health(node: Dict) -> str:
    """Health based on link-downgraded status, AER errors, and link width."""
    speed  = node.get("speed", "Unknown")
    width  = node.get("width", "Unknown")
    aer    = (node.get("aer_correctable", 0) + node.get("aer_uncorrectable", 0)
              + node.get("aer_root_error", 0))
    status = node.get("status", "")
    if speed in ("Unknown", "") or width in ("Unknown", ""):
        return "topo-unknown"
    if status == "link downgraded":
        return "topo-speed-fail"
    if aer > 0:
        return "topo-aer-warn"
    if width != "x16":
        return "topo-width-warn"
    return "topo-ok"


def _topo_worst_health(nodes: List[Dict]) -> str:
    """Return the worst health status across a list of nodes."""
    _priority = {"topo-speed-fail": 0, "topo-aer-warn": 1,
                 "topo-width-warn": 2, "topo-unknown": 3, "topo-ok": 4}
    worst = "topo-ok"
    for n in nodes:
        h = _topo_health(n)
        if _priority.get(h, 4) < _priority.get(worst, 4):
            worst = h
    return worst


def _topo_flatten(nodes: List[Dict]) -> List[Dict]:
    result = []
    for n in nodes:
        result.append(n)
        result.extend(_topo_flatten(n.get("children", [])))
    return result


def _topo2_node(node: Dict, role: str, role_cls: str) -> str:
    """Render one PCIe node box (BDF, speed, width, AER, click-to-expand)."""
    bdf   = node.get("name", "?")
    speed = node.get("speed", "Unknown")
    width = node.get("width", "Unknown")
    aer_c = node.get("aer_correctable", 0)
    aer_u = node.get("aer_uncorrectable", 0)
    aer_r = node.get("aer_root_error", 0)
    stat  = node.get("status", "link stable")
    # New fields from updated monitors.py (domain-qualified BDF + description)
    desc  = node.get("description", "")
    hlth  = _topo_health(node)
    bw    = _topo_bw_gbps(speed, width)
    gen   = _topo_speed_to_gen(speed)
    aer_t = aer_c + aer_u + aer_r
    aer_ic = "\u26a0" if aer_t > 0 else "\u2713"
    aer_cl = "#fca5a5" if aer_t > 0 else "rgba(255,255,255,0.75)"
    bw_s   = f"{bw} GB/s" if bw > 0 else ""
    nid    = bdf.replace(":", "_").replace(".", "_")
    did    = f"tn_{nid}"
    spd_s  = f"{esc(gen)} {esc(speed)}" if speed not in ("Unknown", "") else "Unknown"
    wid_s  = esc(width) if width not in ("Unknown", "") else ""
    bw_div = f'<div class="topo2-bw">{bw_s}</div>' if bw_s else ""
    serial = node.get("serial_number", "")
    serial_div = (
        '<div class="topo2-serial" title="HW Serial: ' + esc(serial) + '">'
        + 'S/N:&nbsp;' + esc(serial) + '</div>'
        if serial else ""
    )
    sn_detail = (
        '<div>HW Serial: ' + esc(serial) + '</div>'
        if serial else '<div>HW Serial: N/A</div>'
    )
    # Short vendor label for the node box (first token before ':')
    vendor_short = desc.split(":")[0].strip() if ":" in desc else desc[:30]
    vendor_div = (
        f'<div style="font-size:7px;opacity:0.7;margin-top:1px;overflow:hidden;'
        f'text-overflow:ellipsis;white-space:nowrap;max-width:106px">{esc(vendor_short)}</div>'
        if vendor_short else ""
    )
    _title = esc(bdf) + " | " + esc(speed) + " " + esc(width) + " | " + esc(stat)
    if desc:
        _title += " | " + esc(desc)
    if serial:
        _title += " | HW Serial: " + esc(serial)
    return (
        f'<div class="topo2-node {role_cls} {hlth}" onclick="tog(\'{did}\',null)" '
        f'title="{_title}">'
        f'<div class="topo2-role">{esc(role)}</div>'
        f'<div class="topo2-bdf">{esc(bdf)}</div>'
        f'<div class="topo2-info">{spd_s}{(" | " + wid_s) if wid_s else ""}</div>'
        f'{bw_div}'
        f'{vendor_div}'
        f'{serial_div}'
        f'<div class="topo2-aer" style="color:{aer_cl}">{aer_ic} CE:{aer_c} UE:{aer_u}</div>'
        f'<div class="cbc" id="{did}" style="background:rgba(0,0,0,0.3);border-radius:4px;'
        f'padding:4px;margin-top:4px;text-align:left;font-size:9px;color:rgba(255,255,255,0.9)">'
        f'<div>BDF: {esc(bdf)}</div>'
        f'<div>Vendor: {esc(desc) if desc else "N/A"}</div>'
        f'<div>Speed: {esc(speed)} ({esc(gen)})</div>'
        f'<div>Width: {esc(width)}</div><div>BW: {bw_s or "N/A"}</div>'
        f'<div>Status: {esc(stat)}</div>'
        f'<div>AER: Corr={aer_c} Uncorr={aer_u} Root={aer_r}</div>'
        f'{sn_detail}'
        f'</div></div>'
    )


def _topo2_switch_box(up_node: Dict, down_nodes: List[Dict],
                      role: str, role_cls: str) -> str:
    """
    Compact Broadcom switch box.
    - Shows role + upstream BDF only in the box
    - Hover tooltip: upstream + all downstream port BDF/speed/width/status
    - Color = worst health across upstream AND all downstream ports
    - Click to expand full detail panel
    """
    bdf   = up_node.get("name", "?")
    speed = up_node.get("speed", "Unknown")
    width = up_node.get("width", "Unknown")
    aer_c = up_node.get("aer_correctable", 0)
    aer_u = up_node.get("aer_uncorrectable", 0)
    aer_r = up_node.get("aer_root_error", 0)
    stat  = up_node.get("status", "link stable")
    # New field from updated monitors.py
    desc  = up_node.get("description", "")
    bw    = _topo_bw_gbps(speed, width)
    gen   = _topo_speed_to_gen(speed)
    aer_t = aer_c + aer_u + aer_r
    bw_s  = f"{bw} GB/s" if bw > 0 else ""
    nid   = bdf.replace(":", "_").replace(".", "_")
    did   = f"tn_{nid}"
    hlth  = _topo_worst_health([up_node] + list(down_nodes))
    up_tip = f"UP: {bdf} | {speed} {width} | {stat}"
    if desc:
        up_tip += f" | {desc}"
    ds_tips = " | ".join(
        f"DS: {n.get('name','?')} {n.get('speed','?')} {n.get('width','?')} [{n.get('status','?')}]"
        for n in down_nodes
    )
    tooltip = f"{role} \u2014 {up_tip} | {ds_tips}" if ds_tips else f"{role} \u2014 {up_tip}"
    _warn = "\u26a0"
    ds_rows = "".join(
        '<div>DS: ' + esc(n.get("name","?")) + ' &nbsp;'
        + esc(n.get("speed","?")) + ' ' + esc(n.get("width","?")) + ' &nbsp;'
        + '[' + esc(n.get("status","?")) + ']'
        + ('&nbsp;' + _warn if n.get("status","") == "link downgraded" else "")
        + '</div>'
        for n in down_nodes
    )
    aer_ic = "\u26a0" if aer_t > 0 else "\u2713"
    aer_cl = "#fca5a5" if aer_t > 0 else "rgba(255,255,255,0.75)"
    # Short vendor label for the box
    vendor_short = desc.split(":")[0].strip() if ":" in desc else desc[:30]
    vendor_div = (
        f'<div style="font-size:7px;opacity:0.7;margin-top:1px;overflow:hidden;'
        f'text-overflow:ellipsis;white-space:nowrap;max-width:106px">{esc(vendor_short)}</div>'
        if vendor_short else ""
    )
    return (
        f'<div class="topo2-node {role_cls} {hlth}" onclick="tog(\'{did}\',null)" '
        f'title="{esc(tooltip)}">'
        f'<div class="topo2-role">{esc(role)}</div>'
        f'<div class="topo2-bdf">{esc(bdf)}</div>'
        f'<div class="topo2-info">{esc(gen)} {esc(speed)}'
        f'{(" | " + esc(width)) if width not in ("Unknown", "") else ""}</div>'
        f'{vendor_div}'
        f'<div class="topo2-aer" style="color:{aer_cl}">{aer_ic} CE:{aer_c} UE:{aer_u}</div>'
        f'<div class="cbc" id="{did}" style="background:rgba(0,0,0,0.3);border-radius:4px;'
        f'padding:4px;margin-top:4px;text-align:left;font-size:9px;color:rgba(255,255,255,0.9)">'
        f'<div><strong>\u2191 Upstream:</strong> {esc(bdf)} | {esc(speed)} {esc(width)} | {esc(stat)}</div>'
        f'<div>Vendor: {esc(desc) if desc else "N/A"}</div>'
        f'<div>BW: {bw_s or "N/A"} &nbsp; AER: Corr={aer_c} Uncorr={aer_u} Root={aer_r}</div>'
        f'<div style="margin-top:4px"><strong>\u2193 Downstream ports:</strong></div>'
        f'{ds_rows}'
        f'</div></div>'
    )


def _topo2_render(nodes: List[Dict], depth: int = 0, max_d: int = 0) -> str:
    """
    Render the PCIe topology horizontally (left to right).
    Uses absolute depth from root for role assignment.
    """
    if not nodes:
        return ""

    # depth 0 : RC
    if depth == 0:
        parts = []
        for rc in nodes:
            rc_box  = _topo2_node(rc, "Root Complex", "topo2-rc")
            l3_html = _topo2_render(rc.get("children", []), depth=1)
            parts.append(
                f'<div class="topo-lr-row" style="margin-bottom:24px">'
                f'<div class="topo-lr-node-wrap">{rc_box}</div>'
                f'<div class="topo-lr-hline"></div>'
                f'{l3_html}'
                f'</div>'
            )
        return "".join(parts)

    # depth 1 : L3 upstream port → "L3 Switch"
    if depth == 1:
        parts = []
        for l3_up in nodes:
            l3_dn = l3_up.get("children", [])
            l3_box = _topo2_switch_box(l3_up, l3_dn, "L3 Switch", "topo2-l3")
            cards_html = _topo2_render(l3_dn, depth=2)
            parts.append(
                f'<div class="topo-lr-row">'
                f'<div class="topo-lr-node-wrap">{l3_box}</div>'
                f'<div class="topo-lr-hline"></div>'
                f'{cards_html}'
                f'</div>'
            )
        return "".join(parts)

    # depth 2 : L3 downstream port → AI200 card boundary
    if depth == 2:
        card_parts = []
        n_total_cards = len(nodes)
        for card_idx, l3_down in enumerate(nodes):
            l2_ups = l3_down.get("children", [])
            if not l2_ups:
                continue
            l2_up    = l2_ups[0]
            l2_downs = l2_up.get("children", [])
            # L2 switch box shows card number in role label
            l2_box   = _topo2_switch_box(l2_up, l2_downs,
                                          "L2 Sw (Card " + str(card_idx) + ")", "topo2-l2")
            n_l1 = len(l2_downs)
            n_soc = sum(
                len(l1_up.get("children", []))
                for l2_down in l2_downs
                for l1_up in l2_down.get("children", [])
            )
            l1_html = _topo2_render(l2_downs, depth=4)
            # Cross-card: other cards connected to the same L3 switch
            other_cards = [i for i in range(n_total_cards) if i != card_idx]
            cross_str = ("Cross: Card " + ", ".join(str(i) for i in other_cards)
                         if other_cards else "")
            cross_span = (
                '<span style="font-weight:400;font-size:9px;display:block;color:#7c3aed">'
                + esc(cross_str) + '</span>'
            ) if cross_str else ""
            card_parts.append(
                f'<div class="topo-lr-card-box">'
                f'<div class="topo-lr-card-label">Card {card_idx}'
                f'<span style="font-weight:400;font-size:10px;display:block">'
                f'{n_l1} L1 sw &middot; {n_soc} SoC</span>'
                + cross_span
                + f'</div>'
                f'<div class="topo-lr-row">'
                f'<div class="topo-lr-node-wrap">{l2_box}</div>'
                f'<div class="topo-lr-hline"></div>'
                f'{l1_html}'
                f'</div>'
                f'</div>'
            )
        return f'<div class="topo-lr-col">{"".join(card_parts)}</div>'

    # depth 4 : L2 downstream ports → L1 switches
    if depth == 4:
        l1_parts = []
        for l2_down in nodes:
            for l1_up in l2_down.get("children", []):
                l1_dn  = l1_up.get("children", [])
                l1_box = _topo2_switch_box(l1_up, l1_dn, "L1 Switch", "topo2-l1")
                soc_html = _topo2_render(l1_dn, depth=6)
                l1_parts.append(
                    f'<div class="topo-lr-row" style="margin-bottom:4px">'
                    f'<div class="topo-lr-node-wrap">{l1_box}</div>'
                    f'<div class="topo-lr-hline"></div>'
                    f'{soc_html}'
                    f'</div>'
                )
        return f'<div class="topo-lr-col">{"".join(l1_parts)}</div>'

    # depth 6 : L1 downstream ports → SOC endpoints (horizontal row)
    if depth == 6:
        soc_parts = []
        for l1_down in nodes:
            for soc in l1_down.get("children", []):
                soc_parts.append(_topo2_node(soc, "SoC", "topo2-soc"))
        return f'<div class="topo-lr-soc-row">{"".join(soc_parts)}</div>'

    return ""


def _topo_count(topology: List[Dict]) -> Dict:
    """Count topology elements and collect degraded link BDFs."""
    n_rc = len(topology)
    n_l3 = n_cards = n_l2 = n_l1 = n_soc = 0
    speed_counts: Dict = {}
    below_gen5: List = []
    width_reduced: List = []

    def tally(node, role=""):
        spd  = node.get("speed", "")
        wid  = node.get("width", "")
        bdf  = node.get("name", "?")
        stat = node.get("status", "")
        if spd:
            speed_counts[spd] = speed_counts.get(spd, 0) + 1
            if spd not in _TOPO_GEN5_PLUS and wid not in ("Unknown", ""):
                below_gen5.append((bdf, spd, wid, stat, role))
        if wid and wid not in ("Unknown", "", "x16"):
            width_reduced.append((bdf, spd, wid, stat, role))

    for rc in topology:
        tally(rc, "RC")
        for l3_up in rc.get("children", []):
            n_l3 += 1; tally(l3_up, "L3 Switch UP")
            for l3_down in l3_up.get("children", []):
                n_cards += 1; tally(l3_down, "L3 Switch DS")
                for l2_up in l3_down.get("children", []):
                    n_l2 += 1; tally(l2_up, "L2 Switch UP")
                    for l2_down in l2_up.get("children", []):
                        tally(l2_down, "L2 Switch DS")
                        for l1_up in l2_down.get("children", []):
                            n_l1 += 1; tally(l1_up, "L1 Switch UP")
                            for l1_down in l1_up.get("children", []):
                                tally(l1_down, "L1 Switch DS")
                                for soc in l1_down.get("children", []):
                                    n_soc += 1; tally(soc, "SoC")
    return {
        "n_rc": n_rc, "n_l3": n_l3, "n_cards": n_cards,
        "n_l2": n_l2, "n_l1": n_l1, "n_soc": n_soc,
        "speed_counts": speed_counts,
        "below_gen5": below_gen5,
        "width_reduced": width_reduced,
    }


def build_pcie_topology_section(pcie_data: Dict, num_cards: int = 4,
                                 socs_per_card: int = 24) -> str:
    topology = pcie_data.get("topology", []) if pcie_data else []
    summary  = pcie_data.get("summary", {}) if pcie_data else {}
    ts       = summary.get("timestamp", "N/A")
    aer_tot  = summary.get("total_aer_errors", {}).get("total", 0)
    # New fields from updated monitors.py
    root_ports   = summary.get("root_ports",   None)
    tree_depth   = summary.get("tree_depth",   None)
    depth_counts = summary.get("depth_counts", {})

    tc = _topo_count(topology)
    sc = tc["speed_counts"]
    n_wr = len(tc["width_reduced"])

    # ── Summary stat cards ────────────────────────────────────────────────
    def _sb(label: str, value, color: str = "#1e293b",
            bg: str = "#fff", border: str = "#e2e8f0") -> str:
        return (
            f'<div style="background:{bg};border:1px solid {border};border-radius:8px;'
            f'padding:8px 12px;text-align:center;min-width:90px">'
            f'<div style="font-size:18px;font-weight:700;color:{color}">{value}</div>'
            f'<div style="font-size:10px;color:#64748b;margin-top:2px;text-transform:uppercase;'
            f'letter-spacing:0.4px">{label}</div>'
            f'</div>'
        )

    aer_color = "#dc2626" if aer_tot > 0 else "#16a34a"
    aer_bg    = "#fee2e2" if aer_tot > 0 else "#dcfce7"
    aer_bdr   = "#fca5a5" if aer_tot > 0 else "#86efac"
    wr_color  = "#dc2626" if n_wr > 0 else "#16a34a"
    wr_bg     = "#fee2e2" if n_wr > 0 else "#dcfce7"
    wr_bdr    = "#fca5a5" if n_wr > 0 else "#86efac"

    gen_cards = ""
    for spd in _TOPO_GEN_ORDER:
        cnt = sc.get(spd, 0)
        if spd in _TOPO_GEN5_PLUS:
            col, bg, bdr = "#16a34a", "#dcfce7", "#86efac"
        else:
            col = "#dc2626" if cnt > 0 else "#16a34a"
            bg  = "#fee2e2" if cnt > 0 else "#dcfce7"
            bdr = "#fca5a5" if cnt > 0 else "#86efac"
        gen_cards += _sb(_TOPO_GEN_LABEL[spd], cnt, col, bg, bdr)

    # Depth statistics block (from new monitors.py summary fields)
    depth_stats_html = ""
    if depth_counts:
        max_dc = max(depth_counts.values()) if depth_counts else 1
        rows_dc = ""
        for d, cnt in sorted(depth_counts.items(), key=lambda x: int(x[0])):
            bar_w = max(4, int(cnt / max_dc * 120))
            rows_dc += (
                f'<tr>'
                f'<td style="padding:2px 8px;font-size:11px;font-family:monospace">Depth {d}</td>'
                f'<td style="padding:2px 8px;font-size:11px;text-align:right">{cnt}</td>'
                f'<td style="padding:2px 8px">'
                f'<div style="background:#3b82f6;height:10px;width:{bar_w}px;border-radius:2px"></div>'
                f'</td>'
                f'</tr>'
            )
        depth_stats_html = (
            f'<div style="margin-bottom:10px">'
            f'<button class="cbb" onclick="tog(\'tbl_depth_stats\',this)">'
            f'\u25bc Node count by depth (tree depth = {tree_depth or "?"})</button>'
            f'<div class="cbc" id="tbl_depth_stats" style="margin-top:4px">'
            f'<table style="border-collapse:collapse;font-size:12px">'
            f'<thead><tr style="background:#f1f5f9">'
            f'<th style="padding:2px 8px;text-align:left">Depth</th>'
            f'<th style="padding:2px 8px;text-align:right">Nodes</th>'
            f'<th style="padding:2px 8px;text-align:left">Bar</th>'
            f'</tr></thead><tbody>{rows_dc}</tbody></table>'
            f'</div></div>'
        )

    stats_html = (
        f'<div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:8px">'
        + _sb("Root Complexes", tc["n_rc"],    "#1e3a8a", "#eff6ff", "#bfdbfe")
        + _sb("L3 Switches",    tc["n_l3"],    "#0f766e", "#f0fdfa", "#99f6e4")
        + _sb("AI200 Cards",    tc["n_cards"], "#7c3aed", "#f5f3ff", "#c4b5fd")
        + _sb("L2 Switches",    tc["n_l2"],    "#7c3aed", "#f5f3ff", "#c4b5fd")
        + _sb("L1 Switches",    tc["n_l1"],    "#0284c7", "#f0f9ff", "#bae6fd")
        + _sb("SOC Endpoints",  tc["n_soc"],   "#475569", "#f8fafc", "#cbd5e1")
        + (f'<div style="background:#eff6ff;border:1px solid #bfdbfe;border-radius:8px;'
           f'padding:8px 12px;text-align:center;min-width:90px">'
           f'<div style="font-size:18px;font-weight:700;color:#1e3a8a">{root_ports}</div>'
           f'<div style="font-size:10px;color:#64748b;margin-top:2px;text-transform:uppercase;'
           f'letter-spacing:0.4px">Root Ports</div></div>'
           if root_ports is not None else "")
        + (f'<div style="background:#eff6ff;border:1px solid #bfdbfe;border-radius:8px;'
           f'padding:8px 12px;text-align:center;min-width:90px">'
           f'<div style="font-size:18px;font-weight:700;color:#1e3a8a">{tree_depth}</div>'
           f'<div style="font-size:10px;color:#64748b;margin-top:2px;text-transform:uppercase;'
           f'letter-spacing:0.4px">Tree Depth</div></div>'
           if tree_depth is not None else "")
        + gen_cards
        + _sb("Width &lt; x16", n_wr,          wr_color,  wr_bg,    wr_bdr)
        + _sb("AER Errors",     aer_tot,       aer_color, aer_bg,   aer_bdr)
        + f'</div>'
    )

    # ── Expandable degraded-link tables ───────────────────────────────────
    def _link_table(rows: List, title: str, btn_id: str) -> str:
        if not rows:
            return (f'<div style="margin-bottom:6px;font-size:12px;color:#16a34a">'
                    f'\u2713 {esc(title)}: none</div>')
        tr_html = "".join(
            f'<tr><td style="font-family:monospace;font-size:11px;padding:3px 8px">{esc(b)}</td>'
            f'<td style="font-size:11px;padding:3px 8px">{esc(s)}</td>'
            f'<td style="font-size:11px;padding:3px 8px">{esc(w)}</td>'
            f'<td style="font-size:11px;padding:3px 8px">{esc(st)}</td>'
            f'<td style="font-size:11px;padding:3px 8px;color:#64748b">{esc(r)}</td></tr>'
            for b, s, w, st, r in rows
        )
        return (
            f'<div style="margin-bottom:6px">'
            f'<button class="cbb" onclick="tog(\'{btn_id}\',this)">'
            f'\u25bc {esc(title)}: {len(rows)} link(s)</button>'
            f'<div class="cbc" id="{btn_id}" style="margin-top:4px;overflow-x:auto">'
            f'<table style="border-collapse:collapse;font-size:12px">'
            f'<thead><tr style="background:#f1f5f9">'
            f'<th style="padding:3px 8px;text-align:left;border:1px solid #e2e8f0">BDF</th>'
            f'<th style="padding:3px 8px;text-align:left;border:1px solid #e2e8f0">Speed</th>'
            f'<th style="padding:3px 8px;text-align:left;border:1px solid #e2e8f0">Width</th>'
            f'<th style="padding:3px 8px;text-align:left;border:1px solid #e2e8f0">Status</th>'
            f'<th style="padding:3px 8px;text-align:left;border:1px solid #e2e8f0">Role</th>'
            f'</tr></thead><tbody>{tr_html}</tbody></table></div></div>'
        )

    degraded_html = (
        _link_table(tc["below_gen5"],   "Links below Gen5 (32GT/s)", "tbl_below_gen5")
        + _link_table(tc["width_reduced"], "Links with Width &lt; x16",  "tbl_width_red")
    )

    legend_html = (
        '<div style="display:flex;flex-wrap:wrap;gap:10px;margin-bottom:12px;'
        'font-size:12px;align-items:center">'
        '<strong>Legend:</strong>'
        '<span><span style="display:inline-block;width:12px;height:12px;border-radius:2px;'
        'background:#16a34a;margin-right:4px;vertical-align:middle"></span>Healthy</span>'
        '<span><span style="display:inline-block;width:12px;height:12px;border-radius:2px;'
        'background:#dc2626;margin-right:4px;vertical-align:middle"></span>Link Downgraded</span>'
        '<span><span style="display:inline-block;width:12px;height:12px;border-radius:2px;'
        'background:#d97706;margin-right:4px;vertical-align:middle"></span>Width Degraded</span>'
        '<span><span style="display:inline-block;width:12px;height:12px;border-radius:2px;'
        'background:#ea580c;margin-right:4px;vertical-align:middle"></span>AER Errors</span>'
        '<span><span style="display:inline-block;width:12px;height:12px;border-radius:2px;'
        'background:#94a3b8;margin-right:4px;vertical-align:middle"></span>Unknown</span>'
        '<span style="color:var(--muted);font-size:11px">'
        'Hover over switch for port details &nbsp;|&nbsp; Click to expand</span>'
        '</div>'
    )

    diagram = _topo2_render(topology, depth=0) if topology else (
        f'<div class="nodata-note">No topology data available.</div>'
    )

    return (
        f'<section class="sec" id="pcie-topo">'
        f'<div class="stitle"><span class="btc">PCIe</span> Topology Diagram</div>'
        f'<div class="sdesc">RC \u2192 L3 Switch \u2192 AI200 Card '
        f'(L2 Switch \u2192 L1 Switch \u2192 SoC) &mdash; left to right. '
        f'Snapshot: {esc(ts)}. Source: pcie_summary.json. '
        f'BDF format: &lt;domain&gt;:&lt;bus&gt;:&lt;device&gt;.&lt;function&gt;. '
        f'Hover over any node to see vendor/device description.</div>'
        f'{legend_html}'
        f'{stats_html}'
        f'{depth_stats_html}'
        f'{degraded_html}'
        f'<div class="topo2-diagram">{diagram}</div>'
        f'</section>'
    )


# ---------------------------------------------------------------------------
# PCIe Health Check  (zero-tolerance pass/fail)
# ---------------------------------------------------------------------------

def build_pcie_health_section(pcie_data: Dict, dmesg_lines: List[str]) -> str:
    """
    Zero-tolerance PCIe health check.

    FAIL if ANY of the following are detected anywhere in the report:
      1. Any BDF speed < Gen5 (32GT/s)
      2. Any BDF width < x16
      3. Any non-zero bad DLLP count in dmesg
      4. Any non-zero bad TLP count in dmesg
      5. Any AER errors (correctable, uncorrectable, or fatal) on any BDF

    PASS only when ALL BDFs simultaneously satisfy every criterion above.
    """
    _GEN5_PLUS = {"32GT/s", "64GT/s"}

    topology  = pcie_data.get("topology", []) if pcie_data else []
    all_nodes = _topo_flatten(topology)

    speed_fails: List[Dict] = []
    width_fails: List[Dict] = []
    aer_fails:   List[Dict] = []

    for node in all_nodes:
        bdf   = node.get("name", "?")
        speed = node.get("speed", "Unknown")
        width = node.get("width", "Unknown")
        aer_c = node.get("aer_correctable", 0)
        aer_u = node.get("aer_uncorrectable", 0)
        aer_r = node.get("aer_root_error", 0)

        if speed not in ("Unknown", "") and speed not in _GEN5_PLUS:
            speed_fails.append({"bdf": bdf, "speed": speed, "width": width})

        if width not in ("Unknown", "") and width != "x16":
            width_fails.append({"bdf": bdf, "speed": speed, "width": width})

        if aer_c > 0 or aer_u > 0 or aer_r > 0:
            aer_fails.append({
                "bdf": bdf, "corr": aer_c, "uncorr": aer_u, "root": aer_r,
                "total": aer_c + aer_u + aer_r,
            })

    # ── Parse bad TLP / DLLP from dmesg ──────────────────────────────────
    _TLP_RE  = re.compile(r'Bad\s+TLP\s+count\s+(\d+)',  re.IGNORECASE)
    _DLLP_RE = re.compile(r'Bad\s+DLLP\s+count\s+(\d+)', re.IGNORECASE)
    max_bad_tlp  = 0
    max_bad_dllp = 0
    tlp_lines:  List[str] = []
    dllp_lines: List[str] = []
    for line in (dmesg_lines or []):
        m = _TLP_RE.search(line)
        if m:
            val = int(m.group(1))
            if val > max_bad_tlp:
                max_bad_tlp = val
            if val > 0:
                tlp_lines.append(line.strip())
        m = _DLLP_RE.search(line)
        if m:
            val = int(m.group(1))
            if val > max_bad_dllp:
                max_bad_dllp = val
            if val > 0:
                dllp_lines.append(line.strip())

    # ── Overall verdict ───────────────────────────────────────────────────
    overall_pass = (
        not speed_fails and not width_fails and not aer_fails
        and max_bad_tlp == 0 and max_bad_dllp == 0
    )
    overall_status = "PASS" if overall_pass else "FAIL"
    badge_color    = "#16a34a" if overall_pass else "#dc2626"
    badge_sym      = "&#10003;" if overall_pass else "&#10007;"
    n_total_bdfs   = len(all_nodes)

    # ── Per-criterion status cards ────────────────────────────────────────
    def _crit(label: str, ok: bool, detail: str) -> str:
        col = "#16a34a" if ok else "#dc2626"
        bg  = "#dcfce7" if ok else "#fee2e2"
        bdr = "#86efac" if ok else "#fca5a5"
        sym = "&#10003;" if ok else "&#10007;"
        return (
            f'<div style="background:{bg};border:1px solid {bdr};border-radius:8px;'
            f'padding:10px 14px;min-width:190px;flex:1">'
            f'<div style="font-size:14px;font-weight:700;color:{col}">{sym}&nbsp;{esc(label)}</div>'
            f'<div style="font-size:11px;color:#475569;margin-top:4px">{esc(detail)}</div>'
            f'</div>'
        )

    criteria_html = (
        '<div style="display:flex;flex-wrap:wrap;gap:10px;margin-bottom:16px">'
        + _crit(
            "Speed \u2265 Gen5 (32GT/s)",
            not speed_fails,
            f"All {n_total_bdfs} BDF(s) at Gen5 or Gen6"
            if not speed_fails else
            f"{len(speed_fails)} BDF(s) operating below Gen5",
        )
        + _crit(
            "Width = x16",
            not width_fails,
            f"All {n_total_bdfs} BDF(s) at x16"
            if not width_fails else
            f"{len(width_fails)} BDF(s) with width < x16",
        )
        + _crit(
            "Bad TLP = 0",
            max_bad_tlp == 0,
            "No bad TLP errors detected"
            if max_bad_tlp == 0 else
            f"Max bad TLP count: {max_bad_tlp}",
        )
        + _crit(
            "Bad DLLP = 0",
            max_bad_dllp == 0,
            "No bad DLLP errors detected"
            if max_bad_dllp == 0 else
            f"Max bad DLLP count: {max_bad_dllp}",
        )
        + _crit(
            "AER Errors = 0",
            not aer_fails,
            f"No AER errors on any BDF"
            if not aer_fails else
            f"{len(aer_fails)} BDF(s) with AER errors",
        )
        + '</div>'
    )

    # ── Failure detail blocks ─────────────────────────────────────────────
    detail_html = ""

    if speed_fails:
        rows = "".join(
            f'<tr>'
            f'<td style="font-family:monospace;font-size:12px;padding:4px 10px">{esc(r["bdf"])}</td>'
            f'<td style="font-size:12px;padding:4px 10px;color:#dc2626;font-weight:600">{esc(r["speed"])}</td>'
            f'<td style="font-size:12px;padding:4px 10px">{esc(r["width"])}</td>'
            f'</tr>'
            for r in speed_fails
        )
        detail_html += (
            f'<div class="nodata-note" style="border-left-color:#dc2626;background:#fee2e2;margin-bottom:10px">'
            f'<strong>&#10007; Speed below Gen5 &mdash; {len(speed_fails)} BDF(s)</strong>'
            f'<div style="overflow-x:auto;margin-top:8px">'
            f'<table style="border-collapse:collapse;font-size:12px;width:auto">'
            f'<thead><tr style="background:#fecaca">'
            f'<th style="padding:4px 10px;text-align:left">BDF</th>'
            f'<th style="padding:4px 10px;text-align:left">Speed (Actual)</th>'
            f'<th style="padding:4px 10px;text-align:left">Width</th>'
            f'</tr></thead><tbody>{rows}</tbody></table></div></div>'
        )

    if width_fails:
        rows = "".join(
            f'<tr>'
            f'<td style="font-family:monospace;font-size:12px;padding:4px 10px">{esc(r["bdf"])}</td>'
            f'<td style="font-size:12px;padding:4px 10px">{esc(r["speed"])}</td>'
            f'<td style="font-size:12px;padding:4px 10px;color:#dc2626;font-weight:600">{esc(r["width"])}</td>'
            f'</tr>'
            for r in width_fails
        )
        detail_html += (
            f'<div class="nodata-note" style="border-left-color:#dc2626;background:#fee2e2;margin-bottom:10px">'
            f'<strong>&#10007; Width below x16 &mdash; {len(width_fails)} BDF(s)</strong>'
            f'<div style="overflow-x:auto;margin-top:8px">'
            f'<table style="border-collapse:collapse;font-size:12px;width:auto">'
            f'<thead><tr style="background:#fecaca">'
            f'<th style="padding:4px 10px;text-align:left">BDF</th>'
            f'<th style="padding:4px 10px;text-align:left">Speed</th>'
            f'<th style="padding:4px 10px;text-align:left">Width (Actual)</th>'
            f'</tr></thead><tbody>{rows}</tbody></table></div></div>'
        )

    if max_bad_tlp > 0:
        tlp_detail = "".join(
            f'<div style="font-size:11px;font-family:monospace;margin-top:3px;color:#7f1d1d">'
            f'{esc(ln)}</div>'
            for ln in tlp_lines[:10]
        )
        detail_html += (
            f'<div class="nodata-note" style="border-left-color:#dc2626;background:#fee2e2;margin-bottom:10px">'
            f'<strong>&#10007; Bad TLP errors detected &mdash; max count: {max_bad_tlp}</strong>'
            f'{tlp_detail}'
            f'</div>'
        )

    if max_bad_dllp > 0:
        dllp_detail = "".join(
            f'<div style="font-size:11px;font-family:monospace;margin-top:3px;color:#7f1d1d">'
            f'{esc(ln)}</div>'
            for ln in dllp_lines[:10]
        )
        detail_html += (
            f'<div class="nodata-note" style="border-left-color:#dc2626;background:#fee2e2;margin-bottom:10px">'
            f'<strong>&#10007; Bad DLLP errors detected &mdash; max count: {max_bad_dllp}</strong>'
            f'{dllp_detail}'
            f'</div>'
        )

    if aer_fails:
        rows = "".join(
            f'<tr>'
            f'<td style="font-family:monospace;font-size:12px;padding:4px 10px">{esc(r["bdf"])}</td>'
            f'<td style="font-size:12px;padding:4px 10px;text-align:right">{r["corr"]}</td>'
            f'<td style="font-size:12px;padding:4px 10px;text-align:right;'
            f'color:#dc2626;font-weight:600">{r["uncorr"]}</td>'
            f'<td style="font-size:12px;padding:4px 10px;text-align:right;'
            f'color:#dc2626;font-weight:600">{r["root"]}</td>'
            f'<td style="font-size:12px;padding:4px 10px;text-align:right;font-weight:700">'
            f'{r["total"]}</td>'
            f'</tr>'
            for r in aer_fails
        )
        detail_html += (
            f'<div class="nodata-note" style="border-left-color:#dc2626;background:#fee2e2;margin-bottom:10px">'
            f'<strong>&#10007; AER errors detected &mdash; {len(aer_fails)} BDF(s)</strong>'
            f'<div style="overflow-x:auto;margin-top:8px">'
            f'<table style="border-collapse:collapse;font-size:12px;width:auto">'
            f'<thead><tr style="background:#fecaca">'
            f'<th style="padding:4px 10px;text-align:left">BDF</th>'
            f'<th style="padding:4px 10px;text-align:right">Correctable</th>'
            f'<th style="padding:4px 10px;text-align:right">Uncorrectable</th>'
            f'<th style="padding:4px 10px;text-align:right">Fatal/Root</th>'
            f'<th style="padding:4px 10px;text-align:right">Total</th>'
            f'</tr></thead><tbody>{rows}</tbody></table></div></div>'
        )

    if overall_pass:
        detail_html = (
            '<div style="background:#dcfce7;border:1px solid #86efac;border-left:4px solid #16a34a;'
            'border-radius:6px;padding:12px 16px;font-size:13px;color:#166534">'
            '<strong>&#10003; All PCIe health checks passed.</strong> '
            f'All {n_total_bdfs} BDF(s) are operating at Gen5+ speed, x16 width, '
            'with zero bad TLP/DLLP counts and no AER errors of any type.'
            '</div>'
        )

    return (
        f'<section class="sec" id="pcie-health">'
        f'<div class="stitle">PCIe Health Check'
        f'<span class="badge" style="background:{badge_color};font-size:12px;padding:3px 12px;'
        f'border-radius:12px;margin-left:10px">{badge_sym} {overall_status}</span>'
        f'</div>'
        f'<div class="sdesc">'
        f'Zero-tolerance policy: a single failure in any BDF, any error counter, '
        f'or any AER register across the entire report marks the system as <strong>FAIL</strong>. '
        f'Total BDFs evaluated: <strong>{n_total_bdfs}</strong>.'
        f'</div>'
        f'{criteria_html}'
        f'{detail_html}'
        f'</section>'
    )


# ---------------------------------------------------------------------------
# CSS / JS constants
# ---------------------------------------------------------------------------

CHART_JS_CDN = "https://cdn.jsdelivr.net/npm/chart.js@4.4.2/dist/chart.umd.min.js"

CSS = """
:root{--bg:#f4f6fa;--card:#fff;--hdr:#1a2340;--accent:#2563eb;--pass:#16a34a;--fail:#dc2626;--warn:#d97706;--border:#e2e8f0;--text:#1e293b;--muted:#64748b;--ra:#f8fafc;}
*{box-sizing:border-box;margin:0;padding:0}
body{background:var(--bg);color:var(--text);font-family:'Segoe UI',system-ui,sans-serif;font-size:14px}
.hdr{background:var(--hdr);color:#fff;padding:20px 36px;display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:12px}
.hdr h1{font-size:20px;font-weight:700}.hdr .sub{font-size:11px;opacity:.7;margin-top:3px}
.badge{color:#fff;font-size:13px;font-weight:700;padding:6px 18px;border-radius:20px}
nav{background:#fff;border-bottom:1px solid var(--border);display:flex;overflow-x:auto;position:sticky;top:0;z-index:100}
nav a{padding:11px 18px;text-decoration:none;color:var(--muted);font-weight:500;font-size:13px;white-space:nowrap;border-bottom:3px solid transparent}
nav a:hover{color:var(--accent)}nav a.active{color:var(--accent);border-bottom-color:var(--accent)}
main{max-width:1400px;margin:0 auto;padding:28px 20px}
hr{border:none;border-top:1px solid var(--border);margin:26px 0}
.sec{margin-bottom:32px;scroll-margin-top:54px}
.stitle{font-size:17px;font-weight:700;color:var(--hdr);margin-bottom:4px;display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.sdesc{color:var(--muted);font-size:13px;margin-bottom:16px}
.btc{background:var(--accent);color:#fff;font-size:11px;padding:2px 8px;border-radius:4px;font-weight:600}
.card{background:var(--card);border:1px solid var(--border);border-radius:10px;padding:16px 20px;margin-bottom:12px}
.ctit{font-weight:600;font-size:14px;margin-bottom:10px;color:var(--hdr)}
.sg{display:grid;grid-template-columns:repeat(auto-fill,minmax(148px,1fr));gap:10px;margin-bottom:16px}
.sb{background:var(--card);border:1px solid var(--border);border-radius:8px;padding:12px 14px;text-align:center}
.sb .val{font-size:21px;font-weight:700;color:var(--accent)}.sb .lbl{font-size:11px;color:var(--muted);margin-top:3px;text-transform:uppercase;letter-spacing:.4px}
.sb.pass .val{color:var(--pass)}.sb.fail .val{color:var(--fail)}.sb.warn .val{color:var(--warn)}
.ovg{display:grid;grid-template-columns:repeat(auto-fill,minmax(200px,1fr));gap:12px;margin-bottom:20px}
.ovc{background:var(--card);border:1px solid var(--border);border-left:4px solid var(--accent);border-radius:8px;padding:12px 14px}
.ovc.pass{border-left-color:var(--pass)}.ovc.fail{border-left-color:var(--fail)}.ovc.warn{border-left-color:var(--warn)}.ovc.notrun{border-left-color:var(--muted)}
.ovc h3{font-size:12px;color:var(--muted);font-weight:500;margin-bottom:4px}
.ovc .big{font-size:19px;font-weight:700}
.ovc.pass .big{color:var(--pass)}.ovc.fail .big{color:var(--fail)}.ovc.warn .big{color:var(--warn)}.ovc.notrun .big{color:var(--muted)}
.ovc .sub{font-size:11px;color:var(--muted);margin-top:2px}
.tw{overflow-x:auto;border-radius:8px;border:1px solid var(--border)}
table{width:100%;border-collapse:collapse;font-size:13px}
thead th{background:#f1f5f9;color:var(--hdr);font-weight:600;padding:8px 12px;text-align:left;white-space:nowrap;border-bottom:2px solid var(--border)}
tbody tr:nth-child(even){background:var(--ra)}tbody tr:hover{background:#eef2ff}
td{padding:7px 12px;border-bottom:1px solid var(--border);white-space:nowrap}
td.num{text-align:right;font-variant-numeric:tabular-nums}td.mono{font-family:monospace;font-size:11px}
td.hl{color:var(--pass);font-weight:700;text-align:right}
.avg-row{background:#f0f9ff !important;font-weight:600}
.tag-pass{background:#dcfce7;color:var(--pass);font-weight:700;padding:2px 7px;border-radius:4px;font-size:11px}
.tag-fail{background:#fee2e2;color:var(--fail);font-weight:700;padding:2px 7px;border-radius:4px;font-size:11px}
.tag-partial{background:#fef3c7;color:#92400e;font-weight:700;padding:2px 7px;border-radius:4px;font-size:11px}
.tag-notrun{background:#f1f5f9;color:var(--muted);font-weight:700;padding:2px 7px;border-radius:4px;font-size:11px}
.tag-warn{background:#fef3c7;color:#92400e;font-weight:700;padding:2px 7px;border-radius:4px;font-size:11px}
.tag-card{background:#ede9fe;color:#6d28d9;font-size:11px;padding:2px 7px;border-radius:4px;font-weight:600}
.tag-path-l1{background:#ede9fe;color:#6b21a8;font-size:11px;padding:2px 8px;border-radius:4px;font-weight:700;font-family:monospace}
.tag-path-l2{background:#dbeafe;color:#1e40af;font-size:11px;padding:2px 8px;border-radius:4px;font-weight:700;font-family:monospace}
.tag-path-l3{background:#fee2e2;color:#991b1b;font-size:11px;padding:2px 8px;border-radius:4px;font-weight:700;font-family:monospace}
.tag-path-cross{background:#ffedd5;color:#9a3412;font-size:11px;padding:2px 8px;border-radius:4px;font-weight:700;font-family:monospace}
.crow{display:grid;grid-template-columns:1fr 1fr;gap:13px;margin-bottom:13px}
@media(max-width:860px){.crow{grid-template-columns:1fr}}
.cbox{background:var(--card);border:1px solid var(--border);border-radius:10px;padding:14px}
.cbox canvas{max-height:250px}
.ctitle{font-size:12px;font-weight:600;color:var(--hdr);margin-bottom:9px}
.cbb{background:none;border:1px solid var(--accent);color:var(--accent);font-size:12px;font-weight:600;padding:5px 12px;border-radius:6px;cursor:pointer;margin-bottom:10px}
.cbb:hover{background:#eff6ff}.cbc{display:none}.cbc.open{display:block}
.nodata-note{background:#fff7ed;border:1px solid #f59e0b;border-left:4px solid #d97706;border-radius:6px;padding:10px 14px;font-size:12px;color:#78350f;margin-bottom:12px}
footer{background:var(--hdr);color:rgba(255,255,255,.45);text-align:center;padding:12px;font-size:12px;margin-top:32px}
.topo-diagram{overflow-x:auto;padding:4px 0}
.topo-card-row{display:flex;align-items:flex-start;gap:0;margin-bottom:12px;padding:10px 12px;background:var(--card);border:1px solid var(--border);border-radius:10px}
.topo-card-label{writing-mode:vertical-rl;font-size:11px;font-weight:700;color:var(--muted);padding:4px 8px;min-width:30px;text-align:center;border-right:2px solid var(--border);margin-right:10px;align-self:stretch;display:flex;align-items:center;justify-content:center}
.topo-card-content{display:flex;align-items:flex-start;gap:6px;flex:1;overflow-x:auto}
.topo-l2-col{display:flex;flex-direction:column;align-items:center;min-width:100px}
.topo-arrow{font-size:18px;color:var(--muted);padding:16px 4px;align-self:flex-start;margin-top:6px}
.topo-l1-section{display:flex;gap:6px;flex-wrap:nowrap}
.topo-l1-col{display:flex;flex-direction:column;align-items:center;gap:3px}
.topo-l1-group{display:flex;flex-direction:column;align-items:center;gap:3px}
.topo-soc-row{display:flex;gap:2px;flex-wrap:wrap;justify-content:center;max-width:400px}
.topo-connector-v{width:2px;height:10px;background:var(--border)}
.topo-node{border-radius:7px;padding:7px 9px;text-align:center;cursor:pointer;min-width:80px;max-width:105px;color:#fff;transition:opacity 0.15s;user-select:none}
.topo-node:hover{opacity:0.82}
.topo-ok{background:#16a34a}.topo-speed-fail{background:#dc2626}
.topo-width-warn{background:#d97706}.topo-aer-warn{background:#ea580c}
.topo-unknown{background:#94a3b8}
.topo2-diagram{overflow-x:auto;padding:8px 0}
.topo2-rc-wrap,.topo2-l3-wrap{display:flex;flex-direction:column;align-items:center}
.topo2-cards-row{display:flex;gap:8px;flex-wrap:nowrap;align-items:flex-start;overflow-x:auto;padding:4px 0}
.topo2-card-box{border:2px solid var(--border);border-radius:8px;padding:8px;background:var(--ra);display:flex;flex-direction:column;align-items:center;min-width:300px}
.topo2-card-hdr{font-size:11px;font-weight:700;color:var(--muted);margin-bottom:6px;text-transform:uppercase;letter-spacing:0.5px;align-self:flex-start}
.topo2-l1-row{display:flex;gap:5px;flex-wrap:nowrap;align-items:flex-start}
.topo2-l1-col{display:flex;flex-direction:column;align-items:center}
.topo2-soc-row{display:flex;gap:2px;flex-wrap:wrap;justify-content:center;max-width:360px}
.topo2-vline{width:2px;height:14px;background:#94a3b8;margin:0 auto}
.topo2-node{border-radius:6px;padding:6px 8px;text-align:center;cursor:pointer;color:#fff;transition:opacity 0.15s;user-select:none;margin:2px}
.topo2-node:hover{opacity:0.85}
.topo2-rc{min-width:160px;max-width:200px;background:#1e40af}
.topo2-l3{min-width:160px;max-width:200px;background:#065f46}
.topo2-l2{min-width:120px;max-width:150px;background:#6b21a8}
.topo2-l1{min-width:85px;max-width:105px;background:#0e7490}
.topo2-soc{min-width:60px;max-width:75px;background:#475569}
.topo2-role{font-size:9px;opacity:0.8;text-transform:uppercase;letter-spacing:0.5px;margin-bottom:2px}
.topo2-bdf{font-size:10px;font-weight:700;font-family:monospace}
.topo2-info{font-size:9px;opacity:0.85;margin-top:1px}
.topo2-bw{font-size:9px;opacity:0.8}
.topo2-aer{font-size:9px;margin-top:2px}
.topo2-node.topo-speed-fail{background:#dc2626!important}
.topo2-node.topo-width-warn{background:#d97706!important}
.topo2-node.topo-aer-warn{background:#ea580c!important}
.topo2-node.topo-unknown{background:#94a3b8!important}
.topo2-node.topo-ok.topo2-rc{background:#1e3a8a}
.topo2-node.topo-ok.topo2-l3{background:#0f766e}
.topo2-node.topo-ok.topo2-l2{background:#7c3aed}
.topo2-node.topo-ok.topo2-l1{background:#0284c7}
.topo2-node.topo-ok.topo2-soc{background:#64748b}
/* Updated node colours for horizontal layout */
.topo2-rc {min-width:110px;max-width:140px;background:#1e3a8a}
.topo2-l3 {min-width:100px;max-width:130px;background:#0f766e}
.topo2-l2 {min-width:85px; max-width:110px;background:#7c3aed}
.topo2-l1 {min-width:72px; max-width:92px; background:#0284c7}
.topo2-soc{min-width:80px; max-width:110px; background:#64748b}
.topo2-role{font-size:8px;opacity:0.8;text-transform:uppercase;letter-spacing:0.4px;margin-bottom:1px}
.topo2-bdf{font-size:9px;font-weight:700;font-family:monospace}
.topo2-info{font-size:8px;opacity:0.85;margin-top:1px}
.topo2-bw{font-size:8px;opacity:0.8}
.topo2-aer{font-size:8px;margin-top:1px}
.topo2-serial{font-size:7px;opacity:0.75;font-family:monospace;margin-top:2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:106px}
/* Horizontal topology layout */
.topo-lr-row{display:flex;flex-direction:row;align-items:flex-start;flex-wrap:nowrap}
.topo-lr-col{display:flex;flex-direction:column;align-items:flex-start;gap:0}
.topo-lr-hline{width:14px;height:2px;background:#94a3b8;align-self:center;flex-shrink:0;margin:0 2px}
.topo-lr-soc-row{display:flex;flex-direction:row;align-items:center;flex-wrap:nowrap;gap:2px}
.topo-lr-node-wrap{display:flex;flex-direction:column;align-items:center;flex-shrink:0}
.topo-lr-card-box{border:2px solid #c4b5fd;border-radius:8px;padding:8px;background:#f5f3ff;display:flex;flex-direction:row;align-items:flex-start;gap:0;margin-bottom:8px;flex-shrink:0}
.topo-lr-card-label{writing-mode:vertical-rl;font-size:11px;font-weight:700;color:var(--muted);padding:4px 6px;border-right:2px solid var(--border);margin-right:8px;align-self:stretch;display:flex;align-items:center;justify-content:center;text-align:center;min-width:28px}
"""

NAV_JS = """
function tog(id,btn){
  var el=document.getElementById(id);
  if(!el)return;
  el.classList.toggle("open");
  if(btn){btn.textContent=btn.textContent.startsWith("\u25bc")
    ?btn.textContent.replace("\u25bc","\u25b2")
    :btn.textContent.replace("\u25b2","\u25bc");}
}
const _s=document.querySelectorAll(".sec"),_n=document.querySelectorAll("nav a");
window.addEventListener("scroll",()=>{
  let c="";
  _s.forEach(s=>{if(window.scrollY>=s.offsetTop-80)c=s.id;});
  _n.forEach(a=>a.classList.toggle("active",a.getAttribute("href")==="#"+c));
},{passive:true});
"""


# ---------------------------------------------------------------------------
# Main report builder
# ---------------------------------------------------------------------------

def generate_report(run_dir: str, output_path: Optional[str] = None,
                    num_cards: int = 4, socs_per_card: int = 24) -> str:
    run_dir  = os.path.abspath(run_dir)
    run_name = os.path.basename(run_dir)

    date_match = re.search(r'(\d{8}_\d{6})', run_name)
    run_date = "N/A"
    if date_match:
        try:
            run_date = datetime.strptime(date_match.group(1), "%Y%m%d_%H%M%S").strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            run_date = date_match.group(1)

    bench_csv  = find_file(run_dir, "step2_aic_benchmark/results.csv", "step2_*/results.csv")
    qid_bw_csv = find_file(run_dir, "step1_qid_qid_bw/qid_bandwidth_results.csv",
                           "step1_*/qid_bandwidth_results.csv")
    pcie_json    = find_file(run_dir, "pcie_summary.json")
    dmesg_log    = find_file(run_dir, "dmesg.log")
    device_map_f = find_file(run_dir, "device_map.json")
    ps_files = {
        "PCIE":   find_file(run_dir, "step3_host_to_qid_bw/host_to_qid_pcie_bw.txt",
                            "step3_*/host_to_qid_pcie_bw.txt"),
        "PCIETX": find_file(run_dir, "step3_host_to_qid_bw/host_to_qid_pcietx_bw.txt",
                            "step3_*/host_to_qid_pcietx_bw.txt"),
        "PCIERX": find_file(run_dir, "step3_host_to_qid_bw/host_to_qid_pcierx_bw.txt",
                            "step3_*/host_to_qid_pcierx_bw.txt"),
    }

    file_status = {
        "bench_csv":  bench_csv,
        "qid_bw_csv": qid_bw_csv,
        "pcie_json":  pcie_json,
        "dmesg_log":  dmesg_log,
        "ps_pcie":    ps_files.get("PCIE"),
        "ps_pcietx":  ps_files.get("PCIETX"),
        "ps_pcierx":  ps_files.get("PCIERX"),
    }

    parse_errors: List[str] = []

    bench_rows, err = parse_inference_csv(bench_csv)
    if err:
        parse_errors.append(err)

    qid_bw_rows, err = parse_qid_bw_csv(qid_bw_csv)
    if err:
        parse_errors.append(err)

    pcie_data, err = parse_pcie_json(pcie_json)
    if err:
        parse_errors.append(err)

    dmesg_lines, err = parse_dmesg(dmesg_log)
    if err:
        parse_errors.append(err)

    ps_data: Dict[str, List[Dict]] = {}
    for wl, wl_path in ps_files.items():
        if wl_path:
            wl_data, err = parse_powerstress_output(wl_path, workload=wl)
            if err:
                parse_errors.append(err)
            ps_data.update(wl_data)

    qid_bdf_map: Dict[int, str] = {}
    if device_map_f:
        try:
            with open(device_map_f, encoding="utf-8") as _f:
                raw_map = json.load(_f)
            qid_bdf_map = {int(k): v for k, v in raw_map.items()}
        except Exception as exc:
            parse_errors.append(f"Failed to load device_map.json: {exc}")

    if bench_rows:
        max_qid = 0
        for r in bench_rows:
            for d in str(r.get("device_id", "0")).split(","):
                try:
                    max_qid = max(max_qid, int(d.strip()))
                except ValueError:
                    pass
        num_cards = max(num_cards, (max_qid // socs_per_card) + 1)

    try:
        summary_sec = build_summary_section(
            run_dir, bench_rows, qid_bw_rows, pcie_data, ps_data,
            run_date, num_cards, socs_per_card, file_status, parse_errors,
            dmesg_lines=dmesg_lines
        )
    except Exception:
        summary_sec = _section_error("summary", "Executive Summary", traceback.format_exc())

    try:
        inference_sec = build_inference_section(bench_rows, socs_per_card)
    except Exception:
        inference_sec = _section_error("inference", "Inference Benchmark", traceback.format_exc())

    try:
        qid_bw_sec = build_qid_bw_section(qid_bw_rows, socs_per_card)
    except Exception:
        qid_bw_sec = _section_error("tc3", "TC3 \u2013 SOC-to-SOC Bandwidth", traceback.format_exc())

    try:
        pcie_bw_sec = build_pcie_bw_section(ps_data, ps_files, qid_bdf_map, socs_per_card)
    except Exception:
        pcie_bw_sec = _section_error("tc4", "TC4 \u2013 HOST-SOC PCIe Bandwidth", traceback.format_exc())

    try:
        pcie_topo_sec = build_pcie_topology_section(pcie_data, num_cards, socs_per_card)
    except Exception:
        pcie_topo_sec = _section_error("pcie-topo", "PCIe Topology", traceback.format_exc())

    try:
        dmesg_sec = build_dmesg_section(dmesg_lines, pcie_data)
    except Exception:
        dmesg_sec = _section_error("dmesg", "System Events", traceback.format_exc())

    bench_total = len(bench_rows)
    bench_pass  = sum(1 for r in bench_rows if r.get("instance_status", "").upper() == "PASS")
    qid_bw_ok   = all(safe_float(r.get("count", 0)) > 0 for r in qid_bw_rows) if qid_bw_rows else None
    aer_total   = pcie_data.get("summary", {}).get("total_aer_errors", {}).get("total", 0) if pcie_data else 0

    # ── PCIe health check for overall status ─────────────────────────────
    # Zero-tolerance: any BDF below Gen5, width < x16, bad TLP/DLLP, or AER → FAIL
    _GEN5_PLUS_OV = {"32GT/s", "64GT/s"}
    _TLP_RE_OV    = re.compile(r'Bad\s+TLP\s+count\s+(\d+)',  re.IGNORECASE)
    _DLLP_RE_OV   = re.compile(r'Bad\s+DLLP\s+count\s+(\d+)', re.IGNORECASE)
    pcie_health_pass = True
    if pcie_data:
        for _node in _topo_flatten(pcie_data.get("topology", [])):
            _spd = _node.get("speed", "Unknown")
            _wid = _node.get("width", "Unknown")
            if _spd not in ("Unknown", "") and _spd not in _GEN5_PLUS_OV:
                pcie_health_pass = False; break
            if _wid not in ("Unknown", "") and _wid != "x16":
                pcie_health_pass = False; break
            if (_node.get("aer_correctable", 0) + _node.get("aer_uncorrectable", 0)
                    + _node.get("aer_root_error", 0)) > 0:
                pcie_health_pass = False; break
        if pcie_health_pass:
            for _line in (dmesg_lines or []):
                _m = _TLP_RE_OV.search(_line)
                if _m and int(_m.group(1)) > 0:
                    pcie_health_pass = False; break
                _m = _DLLP_RE_OV.search(_line)
                if _m and int(_m.group(1)) > 0:
                    pcie_health_pass = False; break

    ran_tests = []
    if bench_total > 0:
        ran_tests.append(bench_pass == bench_total)
    if qid_bw_rows:
        ran_tests.append(qid_bw_ok is True)
    if pcie_data:
        ran_tests.append(aer_total == 0)
        ran_tests.append(pcie_health_pass)   # speed, width, TLP/DLLP checks

    if not ran_tests:
        overall, badge_color, badge_sym = "N/A", "#64748b", "&#8212;"
    elif all(ran_tests):
        skipped = (bench_total == 0) or (not qid_bw_rows)
        if skipped:
            overall, badge_color, badge_sym = "PARTIAL", "#d97706", "&#9888;"
        else:
            overall, badge_color, badge_sym = "PASS", "#16a34a", "&#10003;"
    else:
        overall, badge_color, badge_sym = "FAIL", "#dc2626", "&#10007;"

    gen_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1.0">
<title>AI200 Validation Report \u2013 {esc(run_name)}</title>
<script src="{CHART_JS_CDN}"></script>
<style>{CSS}</style>
</head>
<body>
<header class="hdr">
  <div>
    <h1>AI200 System Validation Report</h1>
    <div class="sub">Run: {esc(run_name)} &nbsp;|&nbsp; Generated: {gen_time}</div>
  </div>
  <div class="badge" style="background:{badge_color}">{badge_sym} OVERALL: {overall}</div>
</header>
<nav id="tnav">
  <a href="#summary">Summary</a>
  <a href="#inference">Inference</a>
  <a href="#tc3">SOC-SOC BW</a>
  <a href="#tc4">HOST-SOC BW</a>
  <a href="#pcie-topo">PCIe Topology</a>
  <a href="#dmesg">System Events</a>
</nav>
<main>
{summary_sec}<hr>
{inference_sec}<hr>
{qid_bw_sec}<hr>
{pcie_bw_sec}<hr>
{pcie_topo_sec}<hr>
{dmesg_sec}
</main>
<footer>AI200 Validation Report &nbsp;|&nbsp; Generated {gen_time}</footer>
<script>{NAV_JS}</script>
</body>
</html>"""

    if output_path is None:
        output_path = os.path.join(run_dir, "report.html")
    with open(output_path, "w", encoding="utf-8") as f:
        f.write(html)
    print(f"Report written to: {output_path}")
    return output_path


def main():
    parser = argparse.ArgumentParser(
        description="Generate HTML validation report from benchmark_run_* directory."
    )
    parser.add_argument("run_dir", help="Path to benchmark_run_* directory")
    parser.add_argument("--output", "-o", default=None,
                        help="Output HTML path (default: <run_dir>/report.html)")
    parser.add_argument("--cards", type=int, default=4,
                        help="Number of AI200 cards (default: 4)")
    parser.add_argument("--socs-per-card", type=int, default=24,
                        help="SOCs per card (default: 24)")
    args = parser.parse_args()

    if not os.path.isdir(args.run_dir):
        print(f"Error: '{args.run_dir}' is not a directory.", file=sys.stderr)
        sys.exit(1)

    generate_report(
        run_dir=args.run_dir,
        output_path=args.output,
        num_cards=args.cards,
        socs_per_card=args.socs_per_card,
    )


if __name__ == "__main__":
    main()
