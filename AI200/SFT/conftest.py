# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""
Shared pytest fixtures for AI200 Server Validation.
Provides SSH session, server config, and BMC config to all tests.
"""
import os
import re
import time
import signal
import inspect
import datetime
import textwrap
import pytest
import yaml
import logging

from framework.ssh_client import SSHClient
from framework.config_loader import load_config as _load_config, _merge

logger = logging.getLogger(__name__)

# Suppress noisy Paramiko transport logs (publickey auth attempts, etc.)
logging.getLogger("paramiko.transport").setLevel(logging.WARNING)

CONFIG_PATH = os.environ.get("SERVER_CONFIG", "config/server_config.yaml")


def pytest_addoption(parser):
    parser.addoption(
        "--env", action="store", default=None,
        help="Named environment from config/server_config.yaml environments: block (e.g. --env lab2)"
    )
    parser.addoption(
        "--email", action="store", default=None,
        metavar="ADDRESS",
        help="Email address(es) to send the HTML report to on completion "
             "(comma-separated). Overrides notifications.email.to_addresses in "
             "server_config.yaml. Example: --email user@corp.com,team@corp.com"
    )
    parser.addoption(
        "--flr-pf", action="store", default=None,
        metavar="BDF",
        help="Target a specific AI200 PF BDF for the FLR test "
             "(e.g. --flr-pf 0000:af:00.0). "
             "Overrides tests.ai200_pf_flr.target_pf_bdf in server_config.yaml. "
             "Default: auto-discover all AI200 PFs."
    )
    parser.addoption(
        "--tc", action="store", default=None, metavar="IDS",
        help="Run only the listed test-case IDs (the CATEGORY-NNN value shown in "
             "the report). Comma-separated; supports ranges with '..'. Examples: "
             "--tc CPU-002 | --tc CPU-002,STORAGE-007 | --tc CPU-001..CPU-010 | "
             "(with a path/category) pytest tests/cpu/ --tc 2,3,10"
    )
    parser.addoption(
        "--tc-category", action="store", default=None, metavar="CAT",
        help="Category prefix for bare numeric --tc values (e.g. --tc-category cpu "
             "with --tc 2,3,10 → CPU-002,CPU-003,CPU-010). If omitted, bare numbers "
             "are inferred from a single testpath like tests/cpu/."
    )
    parser.addoption(
        "--tc-strict", action="store_true", default=False,
        help="Treat any requested --tc ID that matches no collected test as a hard "
             "error (exit non-zero) instead of a warning. Recommended for CI."
    )


def _discover_nvme_devices_via_ssh(cfg: dict) -> list:
    """Open a short-lived SSH session and return bare NVMe data devices.

    Runs at collection time so parametrize ids stay unchanged.  Applies the
    optional ``storage.nvme_model_allow`` regex from the merged config to
    filter out drives that are bare but not of the expected data-drive
    vendor/model (e.g. an unused Samsung M.2 boot spare on this platform).
    Any failure (missing config, unreachable DUT, jump-host error) returns
    ``[]`` — the caller then parametrizes with a single ``None`` id, and
    each test skips cleanly instead of failing collection.
    """
    from tests.storage._storage_common import discover_data_nvme_devices

    model_allow = cfg.get("storage", {}).get("nvme_model_allow") or None

    ssh = None
    try:
        ssh = SSHClient(cfg)
        ssh.connect(retries=1, retry_delay=1.0)
        return discover_data_nvme_devices(ssh, model_allow=model_allow)
    except Exception as exc:  # noqa: BLE001 — best-effort at collection time
        logger.warning("NVMe auto-discovery failed at collection: %s", exc)
        return []
    finally:
        if ssh is not None:
            try:
                ssh.disconnect()
            except Exception:  # noqa: BLE001
                pass


def pytest_generate_tests(metafunc):
    """Parametrize tests that request the ``nvme_device`` fixture.

    Device selection precedence (see plan in ``docs/`` / CLAUDE.md):

    1. ``storage.nvme_devices`` set to a non-empty list in the merged config
       → treat as an explicit allowlist/override; use as-is.  Preserves the
       existing lab behaviour where the per-unit list has been hand-tuned.
    2. ``storage.nvme_devices`` unset, empty, or literally ``"auto"`` →
       auto-discover eligible drives at collection time via
       ``discover_data_nvme_devices`` (lsblk-based; excludes anything with
       partitions, mountpoints, or LVM/md holders, i.e. every OS drive).
    3. Discovery returns nothing (or the DUT is unreachable at collection)
       → parametrize with a single ``None`` id, and each test skips.

    The test id is the bare device node, e.g. ``nvme1n1``, so report rows
    appear as ``test_random_read_iops[nvme1n1]`` in either mode.
    """
    if "nvme_device" not in metafunc.fixturenames:
        return
    env_name = metafunc.config.getoption("--env", default=None) or os.environ.get("ENV")
    try:
        cfg = _load_config(env=env_name, server_path=CONFIG_PATH)
    except Exception:
        cfg = {}

    raw = cfg.get("storage", {}).get("nvme_devices", None)
    if isinstance(raw, str) and raw.strip().lower() == "auto":
        raw = None  # fall through to discovery
    devices = list(raw) if raw else []

    resolution = "config"
    if not devices:
        devices = _discover_nvme_devices_via_ssh(cfg)
        resolution = "auto-discovered"

    if devices:
        logger.info(
            "nvme_device parametrization (%s): %s", resolution, ", ".join(devices),
        )
        metafunc.parametrize(
            "nvme_device",
            devices,
            ids=[d.split("/")[-1] for d in devices],
        )
    else:
        metafunc.parametrize("nvme_device", [None], ids=["no-nvme-configured"])


def _merge(base: dict, override: dict) -> dict:
    """Recursively merge override into base, returning a new dict.

    Re-exported from framework.config_loader — kept here so any call sites
    inside this module continue to work without modification.
    """
    from framework.config_loader import _merge as _cm
    return _cm(base, override)


# ---------------------------------------------------------------------------
# Session-level state for TC numbering and stats collection
# ---------------------------------------------------------------------------

_tc_counters: dict = {}    # module_id -> sequential counter within that module
_category_stats: dict = {} # category -> {passed, failed, skipped, xfailed, xpassed, duration}
_session_start: float = 0.0
_dut_info: dict = {}       # collected DUT details injected into the HTML report
_run_ts: str = ""          # single timestamp shared by report filename and log folder

_KNOWN_CATEGORIES = {
    "cpu", "storage", "network", "bmc", "kvm", "docker",
    "ras", "security", "numa", "pcie", "os", "boot", "dcperf", "bios",
}

# Edit 4 — per-category accent colours used in the breakdown table
CATEGORY_COLORS = {
    "bmc":        "#3253DC",
    "cpu":        "#00B4D8",
    "storage":    "#FFA502",
    "network":    "#00C896",
    "security":   "#FF4757",
    "ras":        "#A29BFE",
    "os":         "#74B9FF",
    "kvm":        "#55EFC4",
    "pcie":       "#FDCB6E",
    "boot":       "#E17055",
    "numa":       "#6C5CE7",
    "bios":       "#00CEC9",
    "dcperf":     "#B2BEC3",
    "compliance": "#DFE6E9",
    "other":      "#BDC3C7",
}

# Human-readable display labels for the HTML report Category column and breakdown table.
# Keeps the underlying pytest marker names (used by -m, --tc, tc_id) unchanged.
# Any category not listed falls back to its marker name via .title().
CATEGORY_DISPLAY_NAMES = {
    "os":          "Operating System",
    "bmc":         "BMC",
    "cpu":         "CPU",
    "pcie":        "PCIe",
    "numa":        "NUMA",
    "ras":         "RAS",
    "kvm":         "KVM",
    "llm":         "LLM",
    "dcperf":      "DCPerf",
    "bios":        "BIOS",
    "boot":        "Boot",
    "storage":     "Storage",
    "network":     "Network",
    "security":    "Security",
    "docker":      "Docker",
    "compliance":  "Compliance",
    "reset":       "Reset",
    "performance": "Performance",
}


# ---------------------------------------------------------------------------
# Selective test-case run by stable TC ID  (--tc)
#
# Each test carries @pytest.mark.tc_id("CATEGORY-NNN") (see tools/assign_tc_ids.py).
# --tc selects tests by that ID: singles, comma-lists, and CATEGORY ranges with
# '..'.  Bare numbers (e.g. --tc 2,3,10) need a category, taken from --tc-category
# or inferred from a single tests/<cat>/ path argument.
# ---------------------------------------------------------------------------

# Canonical TC prefixes = uppercased test-subdirectory names (+ alias), matching
# tools/assign_tc_ids.py.  Keep this list in sync with the tests/ layout.
_TC_PREFIXES = {
    "BIOS", "BMC", "BOOT", "COMPLIANCE", "CPU", "DOCKER", "KVM", "LLM",
    "NETWORK", "NUMA", "OS", "PCIE", "RAS", "RESET", "SECURITY", "STORAGE",
}
_TC_PAD = 3  # zero-pad width for the numeric suffix (CPU-007)

# Map a directory name to its TC prefix (mirrors assign_tc_ids _PREFIX_ALIASES).
_TC_DIR_ALIASES = {"llm_performance": "LLM"}


def _tc_canonical(prefix: str, number: int) -> str:
    """Return the canonical, zero-padded TC ID, e.g. ('cpu', 2) -> 'CPU-002'."""
    return f"{prefix.upper()}-{number:0{_TC_PAD}d}"


def _tc_infer_category(config):
    """Infer a TC prefix from --tc-category or a single tests/<cat>/ path arg.

    Returns an uppercased prefix string, or None if it cannot be determined.
    """
    cat = config.getoption("--tc-category", default=None)
    if cat:
        return _TC_DIR_ALIASES.get(cat.lower(), cat.upper())
    # Infer from testpath args like 'tests/cpu' or 'tests/cpu/test_x.py'
    cats = set()
    for arg in getattr(config, "args", []) or []:
        norm = str(arg).replace("\\", "/")
        parts = [p for p in norm.split("/") if p]
        if "tests" in parts:
            i = parts.index("tests")
            if i + 1 < len(parts):
                d = parts[i + 1]
                if d and not d.endswith(".py"):
                    cats.add(_TC_DIR_ALIASES.get(d.lower(), d.upper()))
    return next(iter(cats)) if len(cats) == 1 else None


def _parse_tc_selectors(raw: str, config):
    """Parse the --tc value into a set of canonical TC IDs.

    Accepts:
      * fully-qualified IDs:      CPU-002
      * comma-separated lists:    CPU-002,STORAGE-007
      * same-category ranges:     CPU-002..CPU-010
      * bare numbers (need cat):  2,3,10   (+ --tc-category / single tests/<cat>/ path)
    Raises pytest.UsageError on any malformed or ambiguous token.
    """
    import pytest as _pytest

    def _split_id(tok):
        """('CPU-002') -> ('CPU', 2); raise on malformed."""
        m = re.match(r'^([A-Za-z]+)-(\d+)$', tok)
        if not m:
            raise _pytest.UsageError(
                f"--tc: malformed test-case ID '{tok}'. "
                f"Expected CATEGORY-NNN (e.g. CPU-002) or a bare number with a category."
            )
        pfx = m.group(1).upper()
        if pfx not in _TC_PREFIXES:
            raise _pytest.UsageError(
                f"--tc: unknown category prefix '{pfx}' in '{tok}'. "
                f"Valid prefixes: {', '.join(sorted(_TC_PREFIXES))}."
            )
        return pfx, int(m.group(2))

    wanted, order = set(), []
    inferred_cat = None  # resolved lazily only if a bare number appears

    for tok in (t.strip() for t in raw.split(",")):
        if not tok:
            continue
        if ".." in tok:  # range
            lo_s, hi_s = (s.strip() for s in tok.split("..", 1))
            lo_pfx, lo_n = _split_id(lo_s)
            hi_pfx, hi_n = _split_id(hi_s)
            if lo_pfx != hi_pfx:
                raise _pytest.UsageError(
                    f"--tc: range '{tok}' spans two categories ({lo_pfx}, {hi_pfx}); "
                    f"ranges must stay within one category."
                )
            if hi_n < lo_n:
                raise _pytest.UsageError(
                    f"--tc: range '{tok}' is reversed (start {lo_n} > end {hi_n})."
                )
            for n in range(lo_n, hi_n + 1):
                cid = _tc_canonical(lo_pfx, n)
                if cid not in wanted:
                    wanted.add(cid); order.append(cid)
        elif re.match(r'^\d+$', tok):  # bare number — needs a category
            if inferred_cat is None:
                inferred_cat = _tc_infer_category(config)
            if not inferred_cat:
                raise _pytest.UsageError(
                    f"--tc: bare number '{tok}' needs a category. Pass --tc-category "
                    f"<cat> or run against a single path like tests/cpu/."
                )
            if inferred_cat not in _TC_PREFIXES:
                raise _pytest.UsageError(
                    f"--tc: inferred category '{inferred_cat}' is not valid. "
                    f"Valid: {', '.join(sorted(_TC_PREFIXES))}."
                )
            cid = _tc_canonical(inferred_cat, int(tok))
            if cid not in wanted:
                wanted.add(cid); order.append(cid)
        else:  # fully-qualified ID
            pfx, n = _split_id(tok)
            cid = _tc_canonical(pfx, n)
            if cid not in wanted:
                wanted.add(cid); order.append(cid)

    if not wanted:
        raise _pytest.UsageError("--tc: no valid test-case IDs parsed from the input.")
    return wanted, order


def pytest_collection_modifyitems(config, items):
    """Apply two ordering rules to the collected test list:

    1. --tc filter: when --tc is supplied, keep only the requested test-case IDs.
    2. Reboot-last ordering: tests marked @pytest.mark.reboot are always moved to
       the end of the run, after all non-reboot tests.  This ensures disruptive
       power-cycle and reboot tests do not interrupt other tests and run last.
       Relative order within the reboot group is preserved.
    """
    raw = config.getoption("--tc", default=None)
    if raw:
        # --tc filter — deselect everything not in the requested set
        wanted, _order = _parse_tc_selectors(raw, config)

        selected, deselected, seen = [], [], set()
        for item in items:
            marker = item.get_closest_marker("tc_id")
            tc = marker.args[0].upper() if (marker and marker.args) else None
            if tc in wanted:
                selected.append(item)
                seen.add(tc)
            else:
                deselected.append(item)

        missing = wanted - seen
        if missing:
            msg = ("--tc: the following requested test-case ID(s) matched no collected "
                   f"test: {', '.join(sorted(missing))}")
            if config.getoption("--tc-strict", default=False):
                import pytest as _pytest
                raise _pytest.UsageError(msg)
            logger.warning(msg)
            reporter = config.pluginmanager.get_plugin("terminalreporter")
            if reporter:
                reporter.write_line(msg, yellow=True)

        if deselected:
            config.hook.pytest_deselected(items=deselected)
        items[:] = selected
        logger.info("--tc selection: running %d test(s) for %d requested ID(s)",
                    len(selected), len(wanted))

    # Reboot/reset-last ordering: move disruptive tests to the end of the run.
    # Within the disruptive group, SBR tests run absolute-last (after FLR and
    # reboot tests) because their fix may still be in progress and they are the
    # most destructive to the PCIe topology.  Order:
    #   non-disruptive → reset/reboot (non-SBR) → SBR
    # Relative order within each sub-group is preserved.
    non_disruptive    = [i for i in items
                         if not (i.get_closest_marker("reboot") or
                                 i.get_closest_marker("reset"))]
    disruptive_non_sbr = [i for i in items
                          if (i.get_closest_marker("reboot") or
                              i.get_closest_marker("reset"))
                          and not i.get_closest_marker("sbr")]
    disruptive_sbr    = [i for i in items if i.get_closest_marker("sbr")]
    disruptive        = disruptive_non_sbr + disruptive_sbr
    if disruptive:
        logger.info(
            "Reboot/reset-last ordering: %d disruptive test(s) moved to end of run "
            "(%d SBR test(s) placed absolute-last)",
            len(disruptive), len(disruptive_sbr),
        )
        items[:] = non_disruptive + disruptive



def pytest_html_report_title(report):
    report.title = "AI200 Server Validation Report"


def pytest_sessionstart(session):
    global _session_start
    _session_start = time.time()


_exit_status: int = 0
_interrupted: bool = False


def pytest_sessionfinish(session, exitstatus):
    global _exit_status
    _exit_status = exitstatus


def pytest_keyboard_interrupt(excinfo):
    """Handle Ctrl+C gracefully — mark as interrupted so cleanup runs properly.

    On the first Ctrl+C, pytest will finish the current test and proceed to
    sessionfinish/unconfigure hooks (report generation + email). This hook
    just logs the event. The second Ctrl+C forces an immediate exit — we
    register a signal handler below to ensure the report is still generated.
    """
    global _interrupted, _exit_status
    _interrupted = True
    _exit_status = 2  # Mark as interrupted
    logger.warning("Test run interrupted by user (Ctrl+C) — "
                   "generating report with results collected so far...")


def pytest_configure(config):
    """Configure dynamic HTML report filename and suppress metadata table.

    Overrides the static --html from pytest.ini with a timestamped filename
    so each run produces a unique report (e.g. reports/SFT_20260522_182610.html).
    The motherboard serial is appended post-run (SFT_<ts>_SN<serial>.html).
    """
    # Dynamic HTML report name (only if user didn't specify a custom --html on CLI)
    html_path = config.getoption("htmlpath", default=None) or \
                config.getini("html") if hasattr(config, "getini") else None
    # Check if it's the default from pytest.ini (not user-overridden on CLI)
    if config.getoption("htmlpath", default=None) == "reports/report.html" or \
       (hasattr(config.option, "htmlpath") and config.option.htmlpath == "reports/report.html"):
        global _run_ts
        _run_ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        os.makedirs("reports", exist_ok=True)
        config.option.htmlpath = f"reports/SFT_{_run_ts}.html"
        config._report_ts = _run_ts  # stash for later rename

    # Suppress the default pytest-metadata environment table from the HTML report.
    # pytest-metadata >= 3.0 stores data in config.stash[metadata_key] (a StashKey).
    # pytest-metadata < 3.0 stored data in config._metadata.
    # We clear both so pytest-html v4's _generate_environment() returns an empty dict.
    # pytest-metadata >= 3.0 (current)
    try:
        from pytest_metadata.plugin import metadata_key
        config.stash[metadata_key] = {}
    except Exception:
        pass
    # pytest-metadata < 3.0 (legacy fallback)
    try:
        if hasattr(config, "_metadata"):
            config._metadata.clear()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _split_docstring(raw_doc: str) -> tuple:
    """Split a test docstring into (objective, validation_details).

    The objective is everything before a 'Validation:' marker (case-insensitive,
    at the start of a line). The validation details are everything after it, with
    internal whitespace/newlines collapsed into a single readable paragraph.
    Tests without a 'Validation:' marker return (full_doc, "").
    """
    raw_doc = (raw_doc or "").strip()
    if not raw_doc:
        return "", ""
    m = re.search(r'(?ims)^\s*Validation:\s*(.+)\Z', raw_doc)
    if not m:
        return raw_doc, ""
    validation = " ".join(m.group(1).split())
    objective = raw_doc[:m.start()].strip()
    return objective, validation


def _extract_reason(report) -> str:
    """Return a short human-readable reason string for any test outcome."""
    wasxfail = getattr(report, "wasxfail", None)
    if wasxfail is not None:
        tag = "xpassed" if report.passed else "xfailed"
        return f"[{tag}] {wasxfail}"[:220]

    if report.skipped:
        longrepr = report.longrepr
        if isinstance(longrepr, tuple) and len(longrepr) >= 3:
            msg = str(longrepr[2]).replace("Skipped: ", "").strip()
        else:
            msg = str(longrepr).strip()
            msg = msg.rsplit("\n", 1)[-1].rsplit(": ", 1)[-1].strip()
        return msg[:220]

    if report.failed and report.longrepr:
        for line in str(report.longrepr).splitlines():
            s = line.strip()
            if s.startswith("E  ") or s.startswith("E AssertionError"):
                return s.lstrip("E").strip()[:220]
        lines = [l.strip() for l in str(report.longrepr).splitlines() if l.strip()]
        return lines[-1][:220] if lines else ""

    return ""


def _collect_dut_info(client, cfg: dict) -> None:
    """Run quick SSH probes to populate the global _dut_info dict."""
    global _dut_info
    srv = cfg.get("server", {})
    _dut_info["hostname"] = srv.get("hostname", "—")
    _dut_info["ip"]       = srv.get("ip", "—")

    # Edit 2 — removed sockets, bios_ver, uptime from probes
    probes = {
        "os":     "grep PRETTY_NAME /etc/os-release 2>/dev/null | cut -d= -f2 | tr -d '\"'",
        "kernel": "uname -r",
        "cpu":    "lscpu 2>/dev/null | grep '^Model name' | cut -d: -f2 | xargs",
        "cores":  "nproc --all 2>/dev/null",
        "memory": "free -h 2>/dev/null | awk '/^Mem:/{print $2}'",
    }
    for key, cmd in probes.items():
        try:
            rc, out, _ = client.run_command(cmd, timeout=10)
            _dut_info[key] = out.strip() if rc == 0 and out.strip() else "N/A"
        except Exception:
            _dut_info[key] = "N/A"

    # Collect FRU identifiers for server traceability.
    # The motherboard Board Serial (FRU ID 0) is the primary unique server identity.
    # All Ultra+ card serials and sub-board serials are also captured so the report
    # can be mapped back to specific hardware components after deployment.
    try:
        bmc = cfg.get("bmc", {})
        from framework.utils import ipmitool_cmd
        fru_cmd = ipmitool_cmd(cfg, "fru print")
        rc_fru, fru_out, _ = client.run_command(fru_cmd, timeout=30)
        if rc_fru == 0 and fru_out.strip():
            _parse_fru_identifiers(fru_out)
    except Exception:
        pass  # FRU collection is best-effort; never block the test session

    # Collect NVMe storage inventory (model, serial, firmware, capacity per drive).
    # Best-effort: never block the session if nvme-cli is missing or the probe fails.
    try:
        _collect_storage_info(client)
    except Exception:
        pass


def _parse_fru_identifiers(fru_output: str) -> None:
    """Parse ipmitool fru print output and populate _dut_info with serial numbers."""
    global _dut_info
    import re as _re

    current_desc = ""
    mb_serial = ""
    card_serials = []
    pcie_sw_serial = ""
    dc_scm_serial = ""

    for line in fru_output.splitlines():
        stripped = line.strip()
        # Section header: "FRU Device Description : Builtin FRU Device (ID 0)"
        m_desc = _re.match(r'FRU Device Description\s*:\s*(.+)', stripped)
        if m_desc:
            current_desc = m_desc.group(1).strip()
            continue
        # Board Serial
        m_serial = _re.match(r'Board Serial\s*:\s*(.+)', stripped)
        if m_serial:
            serial = m_serial.group(1).strip()
            desc_lower = current_desc.lower()
            if "builtin" in desc_lower or "id 0" in desc_lower:
                mb_serial = serial
            elif "ai200uplus" in desc_lower or "ultra plus" in desc_lower:
                card_serials.append(serial)
            elif "pcie_sw" in desc_lower or "kurt_pcie" in desc_lower:
                pcie_sw_serial = serial
            elif "dc_scm" in desc_lower or "dc-scm" in desc_lower:
                dc_scm_serial = serial

    if mb_serial:
        _dut_info["mb_serial"] = mb_serial
    if card_serials:
        _dut_info["card_serials"] = card_serials
    if pcie_sw_serial:
        _dut_info["pcie_sw_serial"] = pcie_sw_serial
    if dc_scm_serial:
        _dut_info["dc_scm_serial"] = dc_scm_serial


def _collect_storage_info(client) -> None:
    """Probe NVMe drives and populate _dut_info['storage_drives'] + a summary.

    Each entry: {node, model, serial, firmware, size}.  Uses `nvme list -o json`
    for model/serial/firmware (the authoritative drive identity) and `lsblk`
    for human-readable capacity, keyed by device node.  Best-effort: any failure
    leaves storage info absent and the report simply omits the section.
    """
    global _dut_info
    from framework.utils import parse_nvme_list_json

    # Human-readable size per node from lsblk (e.g. nvme0n1 -> 1.7T)
    size_by_node = {}
    try:
        rc, out, _ = client.run_command(
            "lsblk -d -n -o NAME,SIZE 2>/dev/null | grep -v loop", timeout=10
        )
        if rc == 0:
            for line in out.splitlines():
                parts = line.split()
                if len(parts) >= 2 and parts[0].startswith("nvme"):
                    size_by_node[parts[0]] = parts[1]
    except Exception:
        pass

    # Drive identity from nvme list -o json
    drives = []
    try:
        rc, out, _ = client.run_command("nvme list -o json 2>/dev/null", sudo=True, timeout=30)
        if rc == 0 and out.strip():
            for d in parse_nvme_list_json(out):
                dev_path = d.get("DevicePath", "")          # e.g. /dev/nvme0n1
                node = dev_path.rsplit("/", 1)[-1] if dev_path else ""
                drives.append({
                    "node":     node or "—",
                    "model":    (d.get("ModelNumber") or "—").strip(),
                    "serial":   (d.get("SerialNumber") or "—").strip(),
                    "firmware": (d.get("Firmware") or "—").strip(),
                    "size":     size_by_node.get(node, "—"),
                })
    except Exception:
        pass

    if not drives:
        return
    drives.sort(key=lambda x: x["node"])
    _dut_info["storage_drives"] = drives

    # Compact summary: "10× NVMe (8× PASCARI…, 2× SAMSUNG…)" grouped by model.
    from collections import Counter
    model_counts = Counter(d["model"] for d in drives)
    parts = [f"{cnt}× {model}" for model, cnt in model_counts.items()]
    _dut_info["storage_summary"] = f"{len(drives)} NVMe drives — " + ", ".join(parts)


# ---------------------------------------------------------------------------
# Edit 6 — Enhanced CSS + JavaScript injected into every HTML report
#
# Fix summary (pytest-html v4 specifics):
#
#   BUG 1 — Wrong data-row selector.
#     Old: tr.results-table-row
#     v4 reality: each result is a <tbody class="results-table-row"> whose first
#     child is <tr class="collapsible">.  There is no <tr> with that class.
#     Fix: select tbody.results-table-row, operate on its .collapsible child.
#
#   BUG 2 — Wrong extras selector.
#     Old: tr.extras
#     v4 reality: the expandable detail row is <tr class="extras-row">.
#     Fix: use tr.extras-row everywhere.
#
#   BUG 3 — DOMContentLoaded fires before rows exist.
#     v4 reads a JSON blob embedded in <footer> and calls renderContent() /
#     redraw() synchronously, which calls table.replaceWith(newTable) to build
#     the tbody list.  Our DOMContentLoaded handler runs at the same tick —
#     before that replacement — so it finds an empty thead and zero result rows.
#     Fix: drop DOMContentLoaded entirely; use a MutationObserver on
#     document.body to detect when #results-table is inserted/replaced.
#
#   BUG 4 — Filter row destroyed on every redraw.
#     renderContent() does table.replaceWith(newTable) on every sort/filter
#     checkbox click, wiping the entire <table> including our injected filter
#     row.  Fix: the MutationObserver re-injects the filter row (with its
#     current input values preserved) after every replacement.
#
#   BUG 5 — CSS selectors reference non-existent tr.results-table-row.
#     Row tinting and zebra-striping targeted tr.results-table-row; the actual
#     coloured/tinted element is tr.collapsible inside tbody.results-table-row.
#     Fix: retarget CSS to the correct selectors.
# ---------------------------------------------------------------------------

_REPORT_JS_CSS = """
<style>
  /* Global font */
  body, table { font-family: 'Segoe UI', system-ui, Arial, sans-serif !important; }

  /* Tighten table rows */
  #results-table td, #results-table th { padding: 5px 8px !important; font-size: 13px; }

  /* Zebra striping — targets the collapsible tr inside every other result tbody */
  #results-table tbody.results-table-row:nth-child(odd) tr.collapsible {
    background: #fafbff;
  }

  /* Clickable result rows */
  tr.collapsible { cursor: pointer; transition: background 0.12s; }
  tr.collapsible:hover { background: #eef2ff !important; }

  /* Passed/Failed/Skipped row tinting via the tbody outcome class */
  tbody.results-table-row.passed  tr.collapsible { border-left: 3px solid #00C896; }
  tbody.results-table-row.failed  tr.collapsible { border-left: 3px solid #FF4757; }
  tbody.results-table-row.skipped tr.collapsible { border-left: 3px solid #FFA502; }
  tbody.results-table-row.xpassed tr.collapsible { border-left: 3px solid #fd7e14; }
  tbody.results-table-row.xfailed tr.collapsible { border-left: 3px solid #856404; }

  /* Filter row */
  #col-filter-row th { padding: 3px 4px !important; background: #f0f4ff; }
  #col-filter-row input {
    width: 100%; box-sizing: border-box;
    font-size: 11px; padding: 3px 6px;
    border: 1px solid #c5cff0; border-radius: 4px;
    background: #fff; outline: none;
    transition: border-color 0.15s;
  }
  #col-filter-row input:focus { border-color: #3253DC; }

  /* Sortable th hover */
  th.sortable:hover { background: #e8edff !important; cursor: pointer; }

  /* Center the report title */
  h1#title { text-align: center; }

  /* Custom-sortable headers (TC ID, Category) — styled like pytest-html sortable but DOM-sorted */
  th.custom-sortable { cursor: pointer; }
  th.custom-sortable:hover { background: #e8edff !important; }
  th.custom-sortable.asc:after {
    content: " "; position: relative; left: 5px; bottom: 12.5px;
    border: 10px solid #4caf50; border-top: 0;
    border-left-color: transparent; border-right-color: transparent;
  }
  th.custom-sortable.desc:after {
    content: " "; position: relative; left: 5px; bottom: -12.5px;
    border: 10px solid #4caf50; border-bottom: 0;
    border-left-color: transparent; border-right-color: transparent;
  }

</style>
<script>
(function () {
  // Persist filter values across table replacements so typing is not interrupted.
  var _filterValues = {};

  // Custom sort state for TC ID / Category columns (DOM-based, independent of
  // pytest-html's data-model sort so they don't share a click handler).
  var _customSort = { col: null, dir: 1 }; // dir: 1=asc, -1=desc

  // ── Column-filter injection ────────────────────────────────────────────────
  function injectFilterRow(table) {
    // Do NOT touch tr.extras-row display here.
    // pytest-html v4 manages expand/collapse via classList.add/remove('hidden') and
    // its own addItemToggleListener which calls redraw() on click.  Any inline
    // style.display we set gets wiped by the next redraw(), breaking the toggle.
    // Default-collapsed state is controlled by render_collapsed = all in pytest.ini.

    var thead = table.querySelector('thead');
    if (!thead) return;

    // Remove any stale filter row left over from a previous injection attempt.
    var old = thead.querySelector('#col-filter-row');
    if (old) old.parentNode.removeChild(old);

    var hdrRow = thead.querySelector('tr');
    if (!hdrRow) return;

    var filterRow = document.createElement('tr');
    filterRow.id = 'col-filter-row';

    Array.from(hdrRow.cells).forEach(function (_, idx) {
      var th = document.createElement('th');
      var inp = document.createElement('input');
      inp.type = 'text';
      inp.placeholder = String.fromCodePoint(0x1F50D);
      inp.dataset.colIdx = idx;
      // Restore any value the user had already typed before the redraw.
      if (_filterValues[idx]) {
        inp.value = _filterValues[idx];
      }
      inp.style.cssText = 'width:100%;box-sizing:border-box;font-size:11px;' +
        'padding:3px 6px;border:1px solid #c5cff0;border-radius:4px;' +
        'background:#fff;outline:none;transition:border-color 0.15s;';
      inp.addEventListener('input', function () {
        _filterValues[idx] = this.value;
        applyFilters(table);
      });
      th.appendChild(inp);
      filterRow.appendChild(th);
    });

    thead.appendChild(filterRow);

    // Wire up custom-sortable headers (TC ID, Category).
    setupCustomSortHeaders(table, hdrRow);

    // Re-apply stored custom sort and active filters after every redraw.
    applyCustomSort(table);
    applyFilters(table);
  }

  // ── Custom DOM sort (TC ID / Category) ────────────────────────────────────
  function setupCustomSortHeaders(table, hdrRow) {
    Array.from(hdrRow.cells).forEach(function (th, idx) {
      if (!th.classList.contains('custom-sortable')) return;
      if (th._customSortBound) return; // already wired — headers survive redraws
      th._customSortBound = true;

      th.addEventListener('click', function () {
        var colKey = th.dataset.sortCol;
        if (_customSort.col === colKey) {
          _customSort.dir = -_customSort.dir;
        } else {
          _customSort.col = colKey;
          _customSort.dir = 1;
        }
        // Update visual arrow (reuse pytest-html's asc/desc classes).
        Array.from(hdrRow.cells).forEach(function (h) {
          if (h.classList.contains('custom-sortable')) {
            h.classList.remove('asc', 'desc');
          }
        });
        th.classList.add(_customSort.dir === 1 ? 'asc' : 'desc');
        // Always look up the current live table — the captured 'table' reference
        // becomes stale after pytest-html does table.replaceWith(newTable).
        var liveTable = document.getElementById('results-table');
        if (liveTable) applyCustomSort(liveTable);
      });
    });
  }

  function applyCustomSort(table) {
    if (!_customSort.col) return;

    // Find the column index by matching data-sort-col on the header.
    var thead = table.querySelector('thead');
    if (!thead) return;
    var hdrRow = thead.querySelector('tr');
    if (!hdrRow) return;

    var colIdx = -1;
    Array.from(hdrRow.cells).forEach(function (th, idx) {
      if (th.dataset.sortCol === _customSort.col) colIdx = idx;
    });
    if (colIdx < 0) return;

    var dir = _customSort.dir;
    var tbodies = Array.from(table.querySelectorAll('tbody.results-table-row'));
    tbodies.sort(function (a, b) {
      var aRow = a.querySelector('tr.collapsible');
      var bRow = b.querySelector('tr.collapsible');
      var aVal = (aRow && aRow.cells[colIdx]) ? aRow.cells[colIdx].textContent.trim() : '';
      var bVal = (bRow && bRow.cells[colIdx]) ? bRow.cells[colIdx].textContent.trim() : '';
      return dir * aVal.localeCompare(bVal, undefined, { numeric: true });
    });

    // Re-append in sorted order (moves them within the table).
    tbodies.forEach(function (tb) { table.appendChild(tb); });

    // Reflect arrow on header (may have been wiped by redraw).
    Array.from(hdrRow.cells).forEach(function (th) {
      if (!th.classList.contains('custom-sortable')) return;
      th.classList.remove('asc', 'desc');
      if (th.dataset.sortCol === _customSort.col) {
        th.classList.add(_customSort.dir === 1 ? 'asc' : 'desc');
      }
    });
  }

  // ── Column text filter ─────────────────────────────────────────────────────
  function applyFilters(table) {
    var filters = [];
    Object.keys(_filterValues).forEach(function (idx) {
      var val = (_filterValues[idx] || '').toLowerCase().trim();
      if (val) filters.push({ idx: parseInt(idx, 10), val: val });
    });

    // In pytest-html v4 each result is a <tbody class="results-table-row">.
    // The data cells live in the first child <tr class="collapsible">.
    // The expandable detail is the sibling <tr class="extras-row">.
    table.querySelectorAll('tbody.results-table-row').forEach(function (tbodyRow) {
      var dataRow = tbodyRow.querySelector('tr.collapsible');
      if (!dataRow) return;

      var visible = filters.every(function (f) {
        var cell = dataRow.cells[f.idx];
        return cell && cell.textContent.toLowerCase().includes(f.val);
      });

      // Show/hide the entire tbody so both the data row and extras row
      // disappear together without disturbing pytest-html's own collapse state.
      tbodyRow.style.display = visible ? '' : 'none';
    });
  }

  // ── MutationObserver — re-inject after every pytest-html redraw ────────────
  var observer = new MutationObserver(function (mutations) {
    mutations.forEach(function (mutation) {
      mutation.addedNodes.forEach(function (node) {
        if (node.nodeType === 1 && node.id === 'results-table') {
          injectFilterRow(node);
        }
      });
    });
  });

  observer.observe(document.body, { childList: true, subtree: true });

  var existingTable = document.getElementById('results-table');
  if (existingTable) {
    injectFilterRow(existingTable);
  }

  // ── Hide default Environment section ──────────────────────────────────────
  function hideEnvironmentSection() {
    var envHeader = document.getElementById('environment-header');
    if (envHeader) envHeader.style.display = 'none';
    var envTable = document.getElementById('environment');
    if (envTable) envTable.style.display = 'none';
  }

  hideEnvironmentSection();
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', hideEnvironmentSection);
  }
})();
</script>
"""


# ---------------------------------------------------------------------------
# pytest-html: table header / row hooks
# ---------------------------------------------------------------------------

def pytest_html_results_table_header(cells):
    """Add TC ID, Category, and Reason columns to the results table header."""
    cells.insert(1, '<th class="custom-sortable" data-sort-col="tc-id">TC ID</th>')
    cells.insert(2, '<th class="custom-sortable" data-sort-col="category">Category</th>')
    cells.insert(3, '<th>Reason</th>')
    # Change 1 — remove the Links column (last header cell)
    del cells[-1]


def pytest_html_results_table_row(report, cells):
    """Populate TC ID, Category, Reason, and Description cells for each result row."""
    tc_id    = getattr(report, "_tc_id", "—")
    category = getattr(report, "_category", "—")
    reason   = getattr(report, "_reason", "")

    outcome = getattr(report, "outcome", "")
    if outcome == "failed":
        reason_color = "#721c24"
    elif outcome == "skipped":
        reason_color = "#856404"
    elif reason.startswith("[xpassed]"):
        reason_color = "#7d3c00"
    elif reason.startswith("[xfailed]"):
        reason_color = "#856404"
    else:
        reason_color = "#383d41"

    reason_html = (
        f'<span style="font-size:11px; color:{reason_color};" title="{reason}">'
        f'{reason[:120]}</span>'
    ) if reason else ""

    cells.insert(1, f'<td style="white-space:nowrap;font-family:monospace;font-size:12px;">{tc_id}</td>')
    cells.insert(2, f'<td style="white-space:nowrap;font-size:12px;">{CATEGORY_DISPLAY_NAMES.get(category, category.title())}</td>')
    cells.insert(3, f'<td style="max-width:260px;font-size:12px;">{reason_html}</td>')

    # Change 3b — replace the Test cell (now at index 4) with the description
    description = getattr(report, "_description", "")
    nodeid = getattr(report, "_nodeid_full", "")
    # Short function name as fallback (last segment after ::)
    func_name = nodeid.split("::")[-1] if nodeid else ""
    display_text = description if description else func_name

    cells[4] = (
        f'<td style="font-size:13px; max-width:380px;" title="{nodeid}">'
        f'{display_text}'
        f'</td>'
    )

    # Change 1 — remove the Links column (last data cell)
    del cells[-1]


# ---------------------------------------------------------------------------
# Summary: DUT card + run stats + per-category breakdown + JS/CSS injection
# ---------------------------------------------------------------------------

def pytest_html_results_summary(prefix, summary, postfix, session):
    """Inject DUT info, overall stats, per-category breakdown, and JS/CSS into the report."""
    elapsed = time.time() - _session_start if _session_start else 0.0

    # Aggregate totals
    totals = {"passed": 0, "failed": 0, "skipped": 0, "xfailed": 0, "xpassed": 0, "duration": 0.0}
    for cat_stats in _category_stats.values():
        for k in totals:
            totals[k] += cat_stats.get(k, 0)

    total_run = totals["passed"] + totals["failed"] + totals["xfailed"] + totals["xpassed"]
    pass_rate = (totals["passed"] / total_run * 100) if total_run > 0 else 0.0

    def _fmt_dur(secs):
        if secs < 60:
            return f"{secs:.1f}s"
        m, s = divmod(int(secs), 60)
        return f"{m}m {s:02d}s"

    # Edit 3 — DUT info: two rows (system info + hardware identity)
    dut_html = ""
    if _dut_info:
        # Row 1: System information (7 tiles)
        sys_fields = [
            ("\U0001f5a5", "Hostname",   _dut_info.get("hostname", "—")),
            ("\U0001f310", "IP Address", _dut_info.get("ip", "—")),
            ("\U0001f427", "OS",         _dut_info.get("os", "—")),
            ("\u2699\ufe0f", "Kernel",  _dut_info.get("kernel", "—")),
            ("\U0001f532", "CPU",        _dut_info.get("cpu", "—")),
            ("\U0001f4a1", "Cores",      _dut_info.get("cores", "—")),
            ("\U0001f4be", "Memory",     _dut_info.get("memory", "—")),
        ]

        def _tile(icon, label, value):
            return (
                f'<div style="background:#fff;border:1px solid #dde3f0;border-radius:8px;'
                f'padding:10px 16px;min-width:130px;max-width:240px;'
                f'box-shadow:0 1px 4px rgba(50,83,220,0.07);flex:1;">'
                f'<div style="font-size:10px;color:#888;text-transform:uppercase;'
                f'letter-spacing:0.6px;margin-bottom:4px;">{icon} {label}</div>'
                f'<div style="font-size:13px;font-weight:600;color:#1a1a2e;'
                f'font-family:monospace;word-break:break-all;">{value}</div>'
                f'</div>'
            )

        sys_tiles = "".join(_tile(ic, lb, vl) for ic, lb, vl in sys_fields)

        # Row 2: Hardware identity (FRU serials)
        id_fields = []
        if _dut_info.get("mb_serial"):
            id_fields.append(("\U0001f4cb", "Motherboard Serial", _dut_info["mb_serial"]))
        if _dut_info.get("pcie_sw_serial"):
            id_fields.append(("\U0001f517", "PCIe Switch Serial", _dut_info["pcie_sw_serial"]))
        if _dut_info.get("dc_scm_serial"):
            id_fields.append(("\U0001f4e6", "Data Center SCM Serial", _dut_info["dc_scm_serial"]))

        id_tiles = "".join(_tile(ic, lb, vl) for ic, lb, vl in id_fields)

        # AI200 Ultra+ card serials — compact 2-column table, not a tile per card
        card_serials = _dut_info.get("card_serials", [])
        cards_html = ""
        if card_serials:
            # Render cards in a 4-column grid so the table is wide and short, not tall
            cells = ""
            for i, sn in enumerate(card_serials):
                cells += (
                    f'<td style="font-size:11px;padding:5px 14px;white-space:nowrap;">'
                    f'<span style="color:#888;font-size:10px;">Card {i+1}</span><br>'
                    f'<span style="font-family:monospace;font-weight:600;color:#1a1a2e;">{sn}</span>'
                    f'</td>'
                )
                if (i + 1) % 4 == 0 and i + 1 < len(card_serials):
                    cells += '</tr><tr style="border-top:1px solid #eef0f8;">'
            cards_html = (
                f'<div style="background:#fff;border:1px solid #dde3f0;border-radius:8px;'
                f'box-shadow:0 1px 4px rgba(50,83,220,0.07);overflow:hidden;">'
                f'<div style="font-size:10px;color:#888;text-transform:uppercase;'
                f'letter-spacing:0.6px;padding:7px 14px 4px 14px;background:#f7faff;'
                f'border-bottom:1px solid #dde3f0;">'
                f'\U0001f4f1 AI200 Ultra+ Cards Serial</div>'
                f'<table style="border-collapse:collapse;width:100%;">'
                f'<tr>{cells}</tr>'
                f'</table>'
                f'</div>'
            )

        id_row_html = ""
        if id_tiles or cards_html:
            # Identity tiles (MB/PCIe-SW/DC-SCM serials) on one flex row
            tiles_row = (
                f'<div style="display:flex;flex-wrap:wrap;gap:10px;">'
                f'{id_tiles}'
                f'</div>'
            ) if id_tiles else ""

            # AI200 card serials — full-width table below the tiles, 4 cards per row
            cards_row = ""
            if cards_html:
                cards_row = f'<div style="margin-top:10px;">{cards_html}</div>'

            id_row_html = (
                f'<div style="margin-top:12px;">'
                f'<div style="font-size:10px;color:#3253DC;text-transform:uppercase;'
                f'letter-spacing:0.8px;font-weight:bold;margin-bottom:6px;">'
                f'Hardware Identity</div>'
                f'{tiles_row}'
                f'{cards_row}'
                f'</div>'
            )

        # Storage inventory — NVMe drives in a compact table (node / model / serial / fw / size)
        storage_drives = _dut_info.get("storage_drives", [])
        storage_row_html = ""
        if storage_drives:
            header = (
                '<tr style="background:#f7faff;border-bottom:1px solid #dde3f0;">'
                '<th style="font-size:10px;color:#888;text-transform:uppercase;text-align:left;padding:6px 14px;">Device</th>'
                '<th style="font-size:10px;color:#888;text-transform:uppercase;text-align:left;padding:6px 14px;">Model</th>'
                '<th style="font-size:10px;color:#888;text-transform:uppercase;text-align:left;padding:6px 14px;">Serial</th>'
                '<th style="font-size:10px;color:#888;text-transform:uppercase;text-align:left;padding:6px 14px;">Firmware</th>'
                '<th style="font-size:10px;color:#888;text-transform:uppercase;text-align:left;padding:6px 14px;">Size</th>'
                '</tr>'
            )
            body_rows = ""
            for i, d in enumerate(storage_drives):
                bg = "#ffffff" if i % 2 == 0 else "#f7faff"
                body_rows += (
                    f'<tr style="background:{bg};border-top:1px solid #eef0f8;">'
                    f'<td style="font-size:11px;font-family:monospace;font-weight:600;color:#1a1a2e;padding:5px 14px;">{d["node"]}</td>'
                    f'<td style="font-size:11px;color:#1a1a2e;padding:5px 14px;">{d["model"]}</td>'
                    f'<td style="font-size:11px;font-family:monospace;color:#1a1a2e;padding:5px 14px;">{d["serial"]}</td>'
                    f'<td style="font-size:11px;font-family:monospace;color:#555;padding:5px 14px;">{d["firmware"]}</td>'
                    f'<td style="font-size:11px;color:#555;padding:5px 14px;">{d["size"]}</td>'
                    f'</tr>'
                )
            summary = _dut_info.get("storage_summary", "")
            storage_row_html = (
                f'<div style="margin-top:12px;">'
                f'<div style="font-size:10px;color:#3253DC;text-transform:uppercase;'
                f'letter-spacing:0.8px;font-weight:bold;margin-bottom:6px;">'
                f'Storage — {summary}</div>'
                f'<div style="background:#fff;border:1px solid #dde3f0;border-radius:8px;'
                f'box-shadow:0 1px 4px rgba(50,83,220,0.07);overflow:hidden;">'
                f'<table style="border-collapse:collapse;width:100%;">'
                f'{header}{body_rows}'
                f'</table></div></div>'
            )

        dut_html = f"""
<div style="font-family:'Segoe UI',Arial,sans-serif; margin:0 0 18px 0;">
  <div style="background:linear-gradient(90deg,#3253DC,#00B4D8); color:#fff;
              padding:8px 16px; border-radius:8px 8px 0 0; font-size:13px; font-weight:bold;">
    Device Under Test (DUT)
  </div>
  <div style="border:1px solid #dde3f0; border-top:none; border-radius:0 0 8px 8px;
              padding:14px 14px; background:#f7faff;">
    <div style="font-size:10px;color:#3253DC;text-transform:uppercase;
                letter-spacing:0.8px;font-weight:bold;margin-bottom:6px;">
      System Information
    </div>
    <div style="display:flex; flex-wrap:wrap; gap:10px;">
      {sys_tiles}
    </div>
    {id_row_html}
    {storage_row_html}
  </div>
</div>
"""

    # Edit 4 — Run Summary with gradient header + progress bar
    overall_html = f"""
<div style="font-family:'Segoe UI',Arial,sans-serif; margin:12px 0 8px 0;">
{dut_html}
  <div style="background:linear-gradient(90deg,#3253DC,#00B4D8); color:#fff;
              padding:8px 16px; border-radius:8px 8px 0 0; font-size:13px;
              font-weight:bold; margin-bottom:0;">
    Run Summary
  </div>
  <div style="border:1px solid #dde3f0; border-top:none; border-radius:0 0 8px 8px;
              padding:14px 14px; background:#f7faff; margin-bottom:14px;">
    <div style="display:flex; flex-wrap:wrap; gap:10px; margin-bottom:10px;">
      <div style="background:#d4edda; border:1px solid #c3e6cb; border-radius:8px;
                  padding:8px 18px; text-align:center; min-width:80px;
                  box-shadow:0 1px 4px rgba(0,200,150,0.10);">
        <div style="font-size:22px; font-weight:bold; color:#155724;">{totals['passed']}</div>
        <div style="font-size:11px; color:#155724;">PASSED</div>
      </div>
      <div style="background:#f8d7da; border:1px solid #f5c6cb; border-radius:8px;
                  padding:8px 18px; text-align:center; min-width:80px;
                  box-shadow:0 1px 4px rgba(255,71,87,0.10);">
        <div style="font-size:22px; font-weight:bold; color:#721c24;">{totals['failed']}</div>
        <div style="font-size:11px; color:#721c24;">FAILED</div>
      </div>
      <div style="background:#e2e3e5; border:1px solid #d6d8db; border-radius:8px;
                  padding:8px 18px; text-align:center; min-width:80px;
                  box-shadow:0 1px 4px rgba(56,61,65,0.07);">
        <div style="font-size:22px; font-weight:bold; color:#383d41;">{totals['skipped']}</div>
        <div style="font-size:11px; color:#383d41;">SKIPPED</div>
      </div>
      <div style="background:#fff3cd; border:1px solid #ffeeba; border-radius:8px;
                  padding:8px 18px; text-align:center; min-width:80px;
                  box-shadow:0 1px 4px rgba(133,100,4,0.07);">
        <div style="font-size:22px; font-weight:bold; color:#856404;">{totals['xfailed']}</div>
        <div style="font-size:11px; color:#856404;">EXP. FAILURE</div>
      </div>
      <div style="background:#fde8d8; border:1px solid #f5c6a0; border-radius:8px;
                  padding:8px 18px; text-align:center; min-width:80px;
                  box-shadow:0 1px 4px rgba(125,60,0,0.07);">
        <div style="font-size:22px; font-weight:bold; color:#7d3c00;">{totals['xpassed']}</div>
        <div style="font-size:11px; color:#7d3c00;">UNEXP. PASS</div>
      </div>
      <div style="background:#cce5ff; border:1px solid #b8daff; border-radius:8px;
                  padding:8px 18px; text-align:center; min-width:80px;
                  box-shadow:0 1px 4px rgba(0,64,133,0.07);">
        <div style="font-size:22px; font-weight:bold; color:#004085;">{pass_rate:.1f}%</div>
        <div style="font-size:11px; color:#004085;">PASS RATE</div>
      </div>
      <div style="background:#f8f9fa; border:1px solid #dee2e6; border-radius:8px;
                  padding:8px 18px; text-align:center; min-width:80px;
                  box-shadow:0 1px 4px rgba(73,80,87,0.07);">
        <div style="font-size:22px; font-weight:bold; color:#495057;">{_fmt_dur(elapsed)}</div>
        <div style="font-size:11px; color:#495057;">DURATION</div>
      </div>
    </div>
    <div style="margin:4px 0 12px 0; background:#e9ecef; border-radius:4px; height:6px; overflow:hidden;">
      <div style="width:{pass_rate:.1f}%; background:linear-gradient(90deg,#00C896,#3253DC);
                  height:100%; border-radius:4px; transition:width 0.3s;"></div>
    </div>
  </div>
"""

    # Edit 4 — Category Breakdown with coloured left-border accents
    if _category_stats:
        overall_html += """
  <div style="background:linear-gradient(90deg,#3253DC,#00B4D8); color:#fff;
              padding:8px 16px; border-radius:8px 8px 0 0; font-size:13px;
              font-weight:bold; margin-bottom:0;">
    Category Breakdown
  </div>
  <div style="border:1px solid #dde3f0; border-top:none; border-radius:0 0 8px 8px;
              padding:14px 14px; background:#f7faff; margin-bottom:14px; overflow-x:auto;">
  <table style="border-collapse:collapse; font-size:13px; width:auto; min-width:520px;">
    <thead>
      <tr style="background:#f0f4ff;">
        <th style="border:1px solid #dde3f0; padding:5px 12px; text-align:left;">Category</th>
        <th style="border:1px solid #dde3f0; padding:5px 12px; text-align:center; color:#155724;">Passed</th>
        <th style="border:1px solid #dde3f0; padding:5px 12px; text-align:center; color:#721c24;">Failed</th>
        <th style="border:1px solid #dde3f0; padding:5px 12px; text-align:center; color:#383d41;">Skipped</th>
        <th style="border:1px solid #dde3f0; padding:5px 12px; text-align:center; color:#856404;">Exp. Failure</th>
        <th style="border:1px solid #dde3f0; padding:5px 12px; text-align:center; color:#7d3c00;">Unexp. Pass</th>
        <th style="border:1px solid #dde3f0; padding:5px 12px; text-align:center; color:#004085;">Pass Rate</th>
        <th style="border:1px solid #dde3f0; padding:5px 12px; text-align:center; color:#495057;">Duration</th>
      </tr>
    </thead>
    <tbody>
"""
        for cat in sorted(_category_stats):
            s = _category_stats[cat]
            cat_run = s["passed"] + s["failed"] + s.get("xfailed", 0) + s.get("xpassed", 0)
            cat_rate = (s["passed"] / cat_run * 100) if cat_run > 0 else 0.0
            row_bg = "#fff8f8" if s["failed"] > 0 else "#f9fff9"
            accent = CATEGORY_COLORS.get(cat, "#ccc")
            overall_html += f"""
      <tr style="background:{row_bg};">
        <td style="border:1px solid #dde3f0; padding:4px 12px; font-weight:bold;
                   border-left:4px solid {accent}; padding-left:10px;">{CATEGORY_DISPLAY_NAMES.get(cat, cat.title())}</td>
        <td style="border:1px solid #dde3f0; padding:4px 12px; text-align:center; color:#155724;">{s['passed']}</td>
        <td style="border:1px solid #dde3f0; padding:4px 12px; text-align:center; color:#721c24;">{s['failed']}</td>
        <td style="border:1px solid #dde3f0; padding:4px 12px; text-align:center; color:#383d41;">{s['skipped']}</td>
        <td style="border:1px solid #dde3f0; padding:4px 12px; text-align:center; color:#856404;">{s.get('xfailed', 0)}</td>
        <td style="border:1px solid #dde3f0; padding:4px 12px; text-align:center; color:#7d3c00;">{s.get('xpassed', 0)}</td>
        <td style="border:1px solid #dde3f0; padding:4px 12px; text-align:center; color:#004085;">{cat_rate:.1f}%</td>
        <td style="border:1px solid #dde3f0; padding:4px 12px; text-align:center; color:#495057;">{_fmt_dur(s['duration'])}</td>
      </tr>"""

        overall_html += "\n    </tbody>\n  </table>\n  </div>"

    overall_html += "\n</div>"
    prefix.append(overall_html)

    # Inject CSS + JS via postfix so it runs after the table is in the DOM
    postfix.append(_REPORT_JS_CSS)


# ---------------------------------------------------------------------------
# Config fixture
# ---------------------------------------------------------------------------

@pytest.fixture(scope="session")
def server_config(request) -> dict:
    """Load and return the server configuration YAML, with optional --env override."""
    env_name = request.config.getoption("--env", default=None) or os.environ.get("ENV")
    cfg = _load_config(env=env_name, server_path=CONFIG_PATH)
    if env_name:
        logger.info("Loaded config from %s with env=%s (server=%s)",
                    CONFIG_PATH, env_name, cfg["server"]["ip"])
    else:
        logger.info("Loaded config from %s (server=%s)", CONFIG_PATH, cfg["server"]["ip"])
    return cfg


# ---------------------------------------------------------------------------
# SSH fixture — one connection per test session
# ---------------------------------------------------------------------------

@pytest.fixture(scope="session")
def ssh(server_config) -> SSHClient:
    """
    Establish a single SSH connection for the entire test session.
    Automatically disconnects after all tests complete.
    Handles Ctrl+C gracefully — disconnects even on interrupt.
    """
    client = SSHClient(server_config)
    client.connect()
    logger.info("SSH session established to %s", server_config["server"]["ip"])
    _collect_dut_info(client, server_config)

    # Register signal handler to disconnect SSH on forced Ctrl+C (second interrupt)
    _original_sigint = signal.getsignal(signal.SIGINT)

    def _force_cleanup(signum, frame):
        """On second Ctrl+C, disconnect SSH before exiting."""
        logger.warning("Forced interrupt — disconnecting SSH...")
        try:
            client.disconnect()
        except Exception:
            pass
        # Re-raise via original handler (pytest's default) or exit
        if callable(_original_sigint):
            _original_sigint(signum, frame)
        else:
            raise KeyboardInterrupt

    signal.signal(signal.SIGINT, _force_cleanup)

    try:
        yield client
    finally:
        signal.signal(signal.SIGINT, _original_sigint)
        try:
            client.disconnect()
            logger.info("SSH session closed")
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Convenience fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(scope="session")
def cpu_config(server_config) -> dict:
    """Return the cpu section of server_config."""
    return server_config["cpu"]


@pytest.fixture(scope="session")
def bmc_config(server_config) -> dict:
    """Return the bmc section of server_config."""
    return server_config["bmc"]


@pytest.fixture(scope="session")
def storage_config(server_config) -> dict:
    """Return the storage section of server_config."""
    return server_config["storage"]


@pytest.fixture(scope="session")
def network_config(server_config) -> dict:
    """Return the network section of server_config."""
    return server_config["network"]


@pytest.fixture(scope="session")
def tools_config(server_config) -> dict:
    """Return the tools section of server_config."""
    return server_config["tools"]


# ---------------------------------------------------------------------------
# Generic config fixture (alias for server_config)
# ---------------------------------------------------------------------------

@pytest.fixture(scope="session")
def config(server_config) -> dict:
    """Full server config dict — used by all test modules."""
    return server_config


# ---------------------------------------------------------------------------
# Per-test log directory fixture
# ---------------------------------------------------------------------------

# Module-level variable to hold the per-run log directory path
_run_log_dir: str = ""


@pytest.fixture(scope="function")
def log_dir(request) -> str:
    """
    Return a per-test log directory path and create it.
    Path: reports/logs/run_<session_ts>/<module>/<test_name>/
    """
    module = request.module.__name__.replace(".", "/")
    # Strip leading "tests/" prefix for cleaner paths
    if module.startswith("tests/"):
        module = module[len("tests/"):]
    test_name = request.node.name
    # Sanitize test name for filesystem
    safe_name = "".join(c if c.isalnum() or c in "-_" else "_" for c in test_name)
    path = os.path.join(_run_log_dir, module, safe_name)
    os.makedirs(path, exist_ok=True)
    # Stash on the node so the makereport hook can find log files after the test
    request.node._log_dir = path
    return path


# ---------------------------------------------------------------------------
# Reports directory
# ---------------------------------------------------------------------------

@pytest.fixture(scope="session", autouse=True)
def ensure_reports_dir():
    """Create a per-run log directory for this test session.

    Reuses the timestamp set in pytest_configure so the log folder name
    (run_YYYYMMDD_HHMMSS) always matches the report filename exactly.
    """
    global _run_log_dir
    # Reuse the timestamp from pytest_configure so report and log folder are in sync.
    # Fall back to a fresh timestamp only when running without --html (e.g. unit tests).
    ts = _run_ts if _run_ts else datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    _run_log_dir = os.path.join("reports", "logs", f"run_{ts}")
    os.makedirs(_run_log_dir, exist_ok=True)


@pytest.fixture(scope="function", autouse=True)
def _auto_log_ssh_commands(request, ssh, log_dir):
    """Wire the current test's log_dir into SSHClient for auto-capture.

    Every ssh.run_command() call will automatically append the full command,
    return code, stdout, and stderr to commands.log in the test's log directory.
    """
    ssh.set_log_dir(log_dir)
    yield
    ssh.set_log_dir(None)


# ---------------------------------------------------------------------------
# Pass/Fail Criteria fixture
# ---------------------------------------------------------------------------

@pytest.fixture(scope="function")
def criteria(request):
    """
    Fixture to document pass/fail criteria for a test.

    Usage in a test:
        def test_something(self, ssh, log_dir, criteria):
            criteria(
                "PASS if: CPU temperature < 85 C for all sensors",
                "FAIL if: any sensor reports >= 85 C",
            )
    """
    _items = []

    def _add(*items):
        for item in items:
            _items.append(item)

    request.node._criteria_items = _items
    return _add


# ---------------------------------------------------------------------------
# pytest-html: inject criteria + outcome section into every test report entry
# ---------------------------------------------------------------------------

@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    """Inject a Pass/Fail Criteria section into the HTML report for every test."""
    outcome = yield
    report = outcome.get_result()

    # Assign TC ID and category on every phase so table-row hook can read them
    module_doc = (getattr(item.module, "__doc__", "") or "").strip()
    m_id = re.match(r'^([A-Z]+-\d+)', module_doc)
    module_id = m_id.group(1) if m_id else "TC"

    # Prefer the stable tc_id marker (CATEGORY-NNN). Fall back to the legacy
    # docstring-prefix + runtime counter only for tests that lack the marker,
    # so migration is graceful and the report never breaks mid-rollout.
    _tc_marker = item.get_closest_marker("tc_id")
    stable_tc_id = (_tc_marker.args[0] if (_tc_marker and _tc_marker.args) else None)

    category = next(
        (mk.name for mk in item.iter_markers() if mk.name in _KNOWN_CATEGORIES),
        "other",
    )

    # Change 3a — extract short description and full node ID for both call and setup phases
    raw_doc = (getattr(item.function, "__doc__", "") or "").strip()
    objective_doc, validation_doc = _split_docstring(raw_doc)
    short_desc = objective_doc.splitlines()[0].strip() if objective_doc else ""
    report._description = short_desc
    report._nodeid_full = item.nodeid

    if report.when == "call":
        if stable_tc_id:
            tc_id = stable_tc_id
        else:
            _tc_counters[module_id] = _tc_counters.get(module_id, 0) + 1
            tc_id = f"{module_id}-{_tc_counters[module_id]}"
        item._tc_id = tc_id
        report._tc_id = tc_id
        item._category = category
        report._category = category
        report._reason = _extract_reason(report)

        # Accumulate per-category stats
        if category not in _category_stats:
            _category_stats[category] = {
                "passed": 0, "failed": 0, "skipped": 0, "xfailed": 0, "xpassed": 0, "duration": 0.0,
            }
        stats = _category_stats[category]
        stats["duration"] += getattr(report, "duration", 0.0) or 0.0
        wasxfail_stat = getattr(report, "wasxfail", None)
        if wasxfail_stat is not None:
            if report.passed:
                stats["xpassed"] += 1
            else:
                stats["xfailed"] += 1
        elif report.passed:
            stats["passed"] += 1
        elif report.failed:
            stats["failed"] += 1
        elif report.skipped:
            stats["skipped"] += 1

    elif report.when == "setup":
        # Propagate category and reason to report
        report._category = category
        report._reason = _extract_reason(report) if (report.skipped or report.failed) else ""
        if report.skipped:
            if category not in _category_stats:
                _category_stats[category] = {
                    "passed": 0, "failed": 0, "skipped": 0, "xfailed": 0, "xpassed": 0, "duration": 0.0,
                }
            _category_stats[category]["skipped"] += 1
        # Assign a TC ID for setup-skipped/failed tests (prefer the stable marker)
        if stable_tc_id:
            tc_id = stable_tc_id
        else:
            _tc_counters[module_id] = _tc_counters.get(module_id, 0) + 1
            tc_id = f"{module_id}-{_tc_counters[module_id]}"
        item._tc_id = tc_id
        report._tc_id = tc_id

    if report.when != "call":
        return

    try:
        from pytest_html import extras  # noqa: PLC0415

        tc_id = getattr(item, "_tc_id", "—")

        # Determine outcome label and colour
        wasxfail = getattr(report, "wasxfail", None)

        if wasxfail is not None:
            if report.passed:
                outcome_label = "XPASSED — Unexpectedly Passed"
                outcome_color = "#fd7e14"
                outcome_bg = "#fff3cd"
            else:
                outcome_label = "XFAILED — Expected Failure"
                outcome_color = "#856404"
                outcome_bg = "#fff3cd"
        elif report.passed:
            outcome_label = "PASSED"
            outcome_color = "#155724"
            outcome_bg = "#d4edda"
        elif report.failed:
            outcome_label = "FAILED"
            outcome_color = "#721c24"
            outcome_bg = "#f8d7da"
        else:
            outcome_label = report.outcome.upper()
            outcome_color = "#383d41"
            outcome_bg = "#e2e3e5"

        # Collect criteria items set by the test
        criteria_items = getattr(item, "_criteria_items", [])

        # Split docstring into objective + validation details
        docstring = (item.function.__doc__ or "").strip()
        objective_doc, validation_doc = _split_docstring(docstring)

        # Build HTML
        html = []
        html.append(
            f'<div style="border:1px solid #ccc; border-radius:5px; '
            f'padding:10px 14px; margin:6px 0; font-size:13px; '
            f'font-family:\'Segoe UI\',Arial,sans-serif; background:#fafafa;">'
        )

        # TC ID badge
        html.append(
            f'<div style="font-size:11px; color:#555; margin-bottom:6px;">'
            f'<span style="font-weight:bold;">TC ID:</span> '
            f'<span style="font-family:monospace; background:#e9ecef; '
            f'border-radius:3px; padding:1px 6px;">{tc_id}</span>'
            f'&nbsp;&nbsp;'
            f'<span style="font-weight:bold;">Category:</span> '
            f'<span style="font-family:monospace; background:#e9ecef; '
            f'border-radius:3px; padding:1px 6px;">{category}</span>'
            f'</div>'
        )

        # Change 3c — full test node ID line (after TC ID badge)
        nodeid_full = getattr(item, "nodeid", item.nodeid)
        html.append(
            f'<div style="font-size:11px; color:#555; margin-bottom:8px;">'
            f'<span style="font-weight:bold;">Test:</span> '
            f'<span style="font-family:monospace; color:#3253DC;">{nodeid_full}</span>'
            f'</div>'
        )

        # Outcome badge
        html.append(
            f'<div style="display:inline-block; background:{outcome_bg}; '
            f'color:{outcome_color}; border:1px solid {outcome_color}; '
            f'border-radius:4px; padding:3px 10px; font-weight:bold; '
            f'margin-bottom:8px;">{outcome_label}</div>'
        )

        # Change 3c — Objective block (replaces "What is tested")
        if objective_doc:
            html.append(
                f'<div style="margin-bottom:8px; padding:8px 12px; background:#f0f4ff; '
                f'border-left:3px solid #3253DC; border-radius:0 4px 4px 0;">'
                f'<span style="font-size:10px; text-transform:uppercase; letter-spacing:0.5px; '
                f'color:#3253DC; font-weight:bold;">Objective</span><br>'
                f'<span style="font-size:13px; color:#1a1a2e;">{objective_doc}</span>'
                f'</div>'
            )

        # Validation Schema — plain-English explanation of how the test validates
        if validation_doc:
            html.append(
                f'<div style="margin-bottom:8px; padding:8px 12px; background:#eaf7ee; '
                f'border-left:3px solid #28a745; border-radius:0 4px 4px 0;">'
                f'<span style="font-size:10px; text-transform:uppercase; letter-spacing:0.5px; '
                f'color:#1e7e34; font-weight:bold;">Validation Schema</span><br>'
                f'<span style="font-size:13px; color:#1a1a2e;">{validation_doc}</span>'
                f'</div>'
            )

        # Pass/Fail criteria
        if criteria_items:
            html.append(
                '<div style="margin-bottom:4px;">'
                '<span style="font-weight:bold;">Pass / Fail Criteria:</span></div>'
                '<ul style="margin:2px 0 6px 22px; padding:0;">'
            )
            for c in criteria_items:
                c_html = (
                    c.replace("PASS if:", '<span style="color:#155724;font-weight:bold;">PASS if:</span>')
                     .replace("FAIL if:", '<span style="color:#721c24;font-weight:bold;">FAIL if:</span>')
                     .replace("SKIP if:", '<span style="color:#856404;font-weight:bold;">SKIP if:</span>')
                     .replace("XFAIL if:", '<span style="color:#856404;font-weight:bold;">XFAIL if:</span>')
                )
                html.append(f'<li style="margin-bottom:3px;">{c_html}</li>')
            html.append('</ul>')

        # Failure reason
        if report.failed and report.longrepr:
            longrepr_str = str(report.longrepr)
            for line in longrepr_str.splitlines():
                stripped = line.strip()
                if stripped.startswith("AssertionError:") or stripped.startswith("E  ") or stripped.startswith("E AssertionError"):
                    msg = stripped.lstrip("E").strip()
                    html.append(
                        f'<div style="margin-top:6px; color:#721c24;">'
                        f'<span style="font-weight:bold;">Failure reason:</span> '
                        f'<code>{msg[:300]}</code></div>'
                    )
                    break

        # xfail / xpass reason
        if wasxfail is not None:
            html.append(
                f'<div style="margin-top:6px; color:#856404;">'
                f'<span style="font-weight:bold;">Expected failure reason:</span> '
                f'{wasxfail}</div>'
            )

        # Test Steps (extracted from function source)
        try:
            src = inspect.getsource(item.function)
            src = textwrap.dedent(src)
            steps = []
            for line in src.splitlines():
                stripped = line.strip()
                if "ssh.run_command(" in stripped:
                    m = re.search(r'run_command\(\s*[f]?["\'](.{4,120}?)["\']', stripped)
                    if m:
                        cmd = m.group(1).strip()
                        if len(cmd) > 6 and not cmd.startswith("test -"):
                            steps.append(cmd)
                elif stripped.startswith("pytest.skip(") or stripped.startswith("pytest.fail("):
                    m = re.search(r'\(\s*[f]?["\'](.{4,100}?)["\']', stripped)
                    if m:
                        steps.append(f"[skip/fail check] {m.group(1)}")
            if steps:
                html.append(
                    '<div style="margin-top:8px;">'
                    '<span style="font-weight:bold;">Test Steps:</span>'
                    '</div>'
                    '<ol style="margin:4px 0 6px 22px; padding:0; font-size:12px; '
                    'font-family:monospace; color:#333;">'
                )
                for step in steps[:20]:
                    safe_step = step.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                    html.append(f'<li style="margin-bottom:2px;">{safe_step}</li>')
                html.append('</ol>')
        except (OSError, TypeError):
            pass

        # Embedded sub-report (e.g. the AI200 LLM benchmark HTML report).
        # A test may register a standalone HTML report by setting
        # item._embedded_report = "<path to report.html>". We inline it directly
        # into the main report via an <iframe srcdoc> so it travels with the
        # self-contained / emailed report — management opens the benchmark report
        # straight from the main report without navigating the logs tree. The
        # iframe sandboxes the sub-report's own CSS/JS from the main report.
        embedded_report = getattr(item, "_embedded_report", None)
        if embedded_report and os.path.isfile(embedded_report):
            report_title = getattr(item, "_embedded_report_title", "Embedded Report")
            _MAX_EMBED_BYTES = 5 * 1024 * 1024   # 5 MB cap — skip inlining if larger
            try:
                size = os.path.getsize(embedded_report)
            except OSError:
                size = 0
            # Relative link fallback (works for local runs where logs/ sits beside report)
            rel_report = embedded_report.replace("\\", "/")
            if rel_report.startswith("reports/"):
                rel_report = rel_report[len("reports/"):]

            if 0 < size <= _MAX_EMBED_BYTES:
                try:
                    with open(embedded_report, "r", encoding="utf-8", errors="replace") as fh:
                        report_html = fh.read()
                    # Escape for the srcdoc attribute (double-quote context).
                    srcdoc = (report_html.replace("&", "&amp;")
                                          .replace('"', "&quot;"))
                    html.append(
                        '<details style="margin-top:8px;" open>'
                        '<summary style="color:#004085; cursor:pointer; '
                        'font-size:13px; font-weight:bold;">'
                        f'📊 {report_title} (embedded — click to collapse)</summary>'
                        '<div style="margin-top:6px;">'
                        f'<a href="{rel_report}" target="_blank" '
                        'style="color:#004085; font-size:11px;">'
                        'Open in new tab ↗</a></div>'
                        f'<iframe srcdoc="{srcdoc}" '
                        'style="width:100%; height:800px; border:1px solid #ddd; '
                        'border-radius:4px; margin-top:6px; background:#fff;"></iframe>'
                        '</details>'
                    )
                except OSError:
                    # Fall back to a link if the file can't be read
                    html.append(
                        '<div style="margin-top:8px;">'
                        f'<a href="{rel_report}" target="_blank" '
                        'style="color:#004085; font-size:12px; font-weight:bold;">'
                        f'📊 View {report_title} ↗</a></div>'
                    )
            else:
                # Too large to inline — link to it instead (note the size).
                size_mb = size / (1024 * 1024) if size else 0
                html.append(
                    '<div style="margin-top:8px;">'
                    f'<a href="{rel_report}" target="_blank" '
                    'style="color:#004085; font-size:12px; font-weight:bold;">'
                    f'📊 View {report_title} ↗</a> '
                    f'<span style="color:#888; font-size:11px;">'
                    f'(not embedded — {size_mb:.1f} MB exceeds inline cap)</span></div>'
                )

        # Log File (commands.log — full SSH command transcript)
        #
        # The emailed/self-contained report travels away from the reports/
        # directory, so a relative <a href> link to commands.log breaks on the
        # recipient's machine. For tests that FAILED or XFAILED — the ones whose
        # logs people actually need — we INLINE the log contents (tail-capped)
        # in a collapsible block so the report is truly self-contained. For
        # passing/skipped tests we keep the lightweight relative link (works for
        # local runs, where the logs/ tree sits beside the report).
        log_dir_path = getattr(item, "_log_dir", None)
        # Stash on the report object so pytest_unconfigure can collect
        # commands.log paths for the filer-copy / email-attachment logic.
        report._log_dir = log_dir_path
        if log_dir_path:
            commands_log = os.path.join(log_dir_path, "commands.log")
            if os.path.isfile(commands_log):
                rel_path = commands_log.replace("\\", "/")
                if rel_path.startswith("reports/"):
                    rel_path = rel_path[len("reports/"):]

                embed = report.failed or (wasxfail is not None)
                if embed:
                    _MAX_LOG_BYTES = 100 * 1024   # cap inlined log at last 100 KB
                    try:
                        size = os.path.getsize(commands_log)
                        with open(commands_log, "r", errors="replace") as fh:
                            if size > _MAX_LOG_BYTES:
                                fh.seek(size - _MAX_LOG_BYTES)
                                log_text = ("... (truncated — showing last "
                                            f"{_MAX_LOG_BYTES // 1024} KB of "
                                            f"{size // 1024} KB) ...\n") + fh.read()
                            else:
                                log_text = fh.read()
                    except OSError:
                        log_text = ""

                    if log_text:
                        safe_log = (log_text.replace("&", "&amp;")
                                            .replace("<", "&lt;")
                                            .replace(">", "&gt;"))
                        html.append(
                            '<details style="margin-top:8px;">'
                            '<summary style="color:#004085; cursor:pointer; '
                            'font-size:12px; font-weight:bold;">'
                            'View full command log (commands.log)</summary>'
                            '<pre style="max-height:400px; overflow:auto; '
                            'background:#f6f8fa; border:1px solid #ddd; '
                            'border-radius:4px; padding:8px; font-size:11px; '
                            'white-space:pre-wrap; word-break:break-all; '
                            'margin-top:4px;">'
                            f'{safe_log}</pre>'
                            '</details>'
                        )
                else:
                    html.append(
                        '<div style="margin-top:8px;">'
                        f'<a href="{rel_path}" target="_blank" '
                        f'style="color:#004085; text-decoration:none; font-size:12px;">'
                        f'View full command log (commands.log)</a>'
                        '</div>'
                    )

        html.append('</div>')

        extra = getattr(report, "extras", [])
        extra.insert(0, extras.html("".join(html)))
        report.extras = extra

    except Exception:
        pass  # Never break test execution due to reporting errors


# ---------------------------------------------------------------------------
# Session-finish: send HTML report via email if notifications are configured
# ---------------------------------------------------------------------------

@pytest.hookimpl(trylast=True)
def pytest_unconfigure(config):
    """Send the HTML report by email after the session completes.

    Uses pytest_unconfigure (not pytest_sessionfinish) to ensure the HTML
    report has been fully written by pytest-html before we read and attach it.
    """
    import shutil as _shutil_rename

    # ── 0. Rename report to include MB serial (guaranteed post-write) ────────
    # pytest-html finishes writing in its own sessionfinish hook; pytest_unconfigure
    # runs after all sessionfinish hooks, so the file is fully written here.
    mb_serial = _dut_info.get("mb_serial", "")
    ts = getattr(config, "_report_ts", None)
    if mb_serial and ts:
        current_path = getattr(config.option, "htmlpath", None)
        expected_base = f"reports/SFT_{ts}.html"
        if current_path and os.path.normpath(current_path) == os.path.normpath(expected_base):
            new_path = f"reports/SFT_{ts}_SN{mb_serial}.html"
            try:
                if os.path.exists(current_path):
                    _shutil_rename.move(current_path, new_path)
                    config.option.htmlpath = new_path
                    # Print the final report path so the terminal line is correct.
                    # pytest-html already printed "Generated html report: <old_path>"
                    # during sessionfinish; this line replaces that with the actual name.
                    import pathlib as _pl
                    abs_path = _pl.Path(new_path).resolve().as_uri()
                    print(f"\nReport: {abs_path}")
                    logging.getLogger(__name__).info(
                        "Report renamed: %s → %s", current_path, new_path
                    )
            except Exception as _re:
                logging.getLogger(__name__).warning(
                    "Could not rename report to include serial: %s", _re
                )
    import smtplib
    import socket
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText
    from email.mime.base import MIMEBase
    from email import encoders
    from pathlib import Path

    # config is passed directly to pytest_unconfigure

    # ── 1. Load config (common + server, no --env — notifications are site-wide) ──
    server_cfg_path = os.environ.get(
        "SERVER_CONFIG",
        os.path.join(os.path.dirname(__file__), "config", "server_config.yaml"),
    )
    try:
        raw = _load_config(server_path=server_cfg_path)
    except Exception:
        return  # Can't load config — skip silently

    notif   = raw.get("notifications", {})
    ecfg    = notif.get("email", {})
    enabled = notif.get("enabled", False) and ecfg.get("enabled", False)

    # ── 2. Resolve recipient list ────────────────────────────────────────────
    # CLI --email always takes precedence over config to_addresses
    cli_email = config.getoption("--email", default=None)
    if cli_email:
        to_addresses = [a.strip() for a in cli_email.split(",") if a.strip()]
        enabled = True  # --email on CLI implicitly enables sending
    else:
        to_addresses = ecfg.get("to_addresses") or []

    if not enabled or not to_addresses:
        return

    # ── 3. Locate the HTML report ────────────────────────────────────────────
    report_path = getattr(config.option, "htmlpath", None)
    if not report_path or not os.path.exists(report_path):
        return
    report_name = os.path.basename(report_path)

    # ── 4. Gather run stats from terminalreporter ───────────────────────────
    tr = config.pluginmanager.get_plugin("terminalreporter")
    passed   = len(tr.stats.get("passed",   [])) if tr else 0
    failed   = len(tr.stats.get("failed",   [])) if tr else 0
    skipped  = len(tr.stats.get("skipped",  [])) if tr else 0
    xfailed  = len(tr.stats.get("xfailed",  [])) if tr else 0
    xpassed  = len(tr.stats.get("xpassed",  [])) if tr else 0
    errors   = len(tr.stats.get("error",    [])) if tr else 0

    status   = "PASSED" if _exit_status == 0 else "COMPLETED WITH FAILURES"
    # Status-banner display derivatives used by the email body template below.
    # Pass-rate denominator matches the HTML report convention (excludes skipped/errors).
    _total_run = passed + failed + xfailed + xpassed
    pass_rate  = f"{(passed / _total_run * 100):.1f}%" if _total_run > 0 else "N/A"
    total      = passed + failed + skipped + xfailed + xpassed + errors
    if _exit_status == 0:
        status_bg    = "#e8f5e9"          # green tint
        color_status = "#2e7d32"
        status_icon  = f"&#10004; {status}"   # ✔
    else:
        status_bg    = "#fdecea"          # red tint
        color_status = "#c62828"
        status_icon  = f"&#10008; {status}"   # ✘
    server   = raw.get("server", {})
    hostname = server.get("hostname") or server.get("ip", "unknown")
    elapsed  = str(datetime.timedelta(seconds=int(time.time() - _session_start)))
    ts       = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")

    # ── 4b. Filer copy (Tier 1) / email-attachment fallback (Tier 2) ────────
    import shutil as _shutil

    fcfg         = notif.get("filer", {})
    filer_ok     = False          # True = filer copy succeeded
    filer_dest   = ""             # path where the run tree was copied
    filer_url    = ""             # human-facing URL/path for the email body
    fallback_log_parts = []       # list of (filename, bytes) for Tier 2 attachments
    dropped_logs       = []       # names of logs that exceeded the attachment budget
    _notify_log  = logging.getLogger("conftest.notify")

    filer_enabled = fcfg.get("enabled", False)
    filer_path    = fcfg.get("path") or ""
    filer_url_cfg = fcfg.get("url_base") or ""

    if filer_enabled and filer_path and _run_log_dir and os.path.isdir(_run_log_dir):
        run_basename = os.path.basename(_run_log_dir)
        dest = os.path.join(filer_path, run_basename)
        try:
            # Quick reachability check before committing to a full copy
            if not os.path.isdir(filer_path):
                raise OSError(f"Filer path not accessible: {filer_path}")
            _shutil.copytree(_run_log_dir, dest, dirs_exist_ok=True)
            # Also copy the HTML report into the filer tree for convenience
            try:
                _shutil.copy2(report_path, dest)
            except OSError:
                pass  # best-effort; the report is also attached to the email
            filer_dest = dest
            filer_url  = filer_url_cfg or dest
            filer_ok   = True
            _notify_log.info("Run logs copied to filer: %s", dest)
        except Exception as _fe:
            _notify_log.warning(
                "Filer copy failed (%s) — falling back to email attachments", _fe
            )

    if not filer_ok and tr:
        # Collect commands.log paths from failed + skipped test reports (in that order)
        max_bytes = int(ecfg.get("max_attachment_mb", 8)) * 1024 * 1024
        seen_paths = set()
        log_candidates = []
        for outcome in ("failed", "skipped"):
            for r in tr.stats.get(outcome, []):
                ld = getattr(r, "_log_dir", None)
                if not ld or ld in seen_paths:
                    continue
                seen_paths.add(ld)
                clog = os.path.join(ld, "commands.log")
                if os.path.isfile(clog):
                    # Build a collision-free attachment filename from the dir structure:
                    # reports/logs/run_<ts>/<module>/<test> → <module>__<test>__commands.log
                    rel = os.path.relpath(ld, _run_log_dir) if _run_log_dir else ld
                    parts_name = rel.replace(os.sep, "__").replace("/", "__")
                    attach_name = f"{parts_name}__commands.log"
                    log_candidates.append((attach_name, clog, r.nodeid))

        budget_left = max_bytes
        for attach_name, clog, nodeid in log_candidates:
            if budget_left <= 0:
                dropped_logs.append(nodeid)
                continue
            try:
                file_size = os.path.getsize(clog)
                if file_size == 0:
                    continue
                with open(clog, "rb") as _fh:
                    if file_size <= budget_left:
                        raw_bytes = _fh.read()
                    else:
                        # Tail-truncate: take last `budget_left` bytes, prepend banner
                        banner = (
                            f"... (truncated — showing last {budget_left // 1024} KB "
                            f"of {file_size // 1024} KB) ...\n\n"
                        ).encode()
                        _fh.seek(file_size - budget_left)
                        raw_bytes = banner + _fh.read()
                budget_left -= len(raw_bytes)
                fallback_log_parts.append((attach_name, raw_bytes))
            except OSError:
                continue

    # ── 5. Build the email ───────────────────────────────────────────────────
    smtp_host  = ecfg.get("smtp_host", "localhost")
    smtp_port  = int(ecfg.get("smtp_port", 25))
    use_tls    = ecfg.get("smtp_use_tls", False)
    smtp_user  = ecfg.get("smtp_username")
    smtp_pass  = ecfg.get("smtp_password")
    from_addr  = ecfg.get("from_address") or f"{os.getenv('USER','ci')}@{socket.getfqdn()}"
    send_on    = ecfg.get("send_on", "always")

    if send_on == "failure" and _exit_status == 0:
        return
    if send_on == "success" and _exit_status != 0:
        return

    # DUT info (collected at session start)
    dut_cpu = _dut_info.get("cpu", "N/A")
    dut_cores = _dut_info.get("cores", "N/A")
    dut_memory = _dut_info.get("memory", "N/A")
    dut_os = _dut_info.get("os", "N/A")
    dut_kernel = _dut_info.get("kernel", "N/A")
    dut_ip = _dut_info.get("ip", "N/A")
    dut_mb_serial = _dut_info.get("mb_serial", "N/A")
    dut_storage = _dut_info.get("storage_summary", "N/A")

    subject = f"[AI200 Validation] {hostname} (SN:{dut_mb_serial}) — {status} — {ts}"

    # Failed test names (for quick triage without opening report)
    failed_tests_html = ""
    if tr and tr.stats.get("failed"):
        failed_items = tr.stats["failed"][:10]
        rows = ""
        for item in failed_items:
            test_name = item.nodeid.split("::")[-1] if "::" in item.nodeid else item.nodeid
            module = item.nodeid.split("::")[0].replace("tests/", "").replace(".py", "")
            rows += (
                f'<tr>'
                f'<td style="font-size:12px;color:#c62828;padding:4px 12px;font-family:monospace;">{test_name}</td>'
                f'<td style="font-size:12px;color:#666;padding:4px 12px;">{module}</td>'
                f'</tr>'
            )
        more = f'<tr><td colspan="2" style="font-size:12px;color:#888;padding:4px 12px;">... and {len(tr.stats["failed"]) - 10} more</td></tr>' if len(tr.stats["failed"]) > 10 else ""
        failed_tests_html = f"""
  <tr>
    <td style="padding:0 30px 20px 30px;">
      <table width="100%" cellpadding="0" cellspacing="0" style="border:1px solid #ffcdd2;border-radius:6px;border-collapse:separate;overflow:hidden;">
        <tr style="background-color:#ffebee;">
          <td style="font-size:12px;color:#c62828;text-transform:uppercase;font-weight:bold;padding:10px 12px;" colspan="2">Failed Tests</td>
        </tr>
        {rows}
        {more}
      </table>
    </td>
  </tr>"""

    # Build the "Logs" row for the Run Details table in the email body
    if filer_ok:
        _logs_cell = (
            f'<a href="{filer_url}" style="color:#004085;word-break:break-all;">'
            f'{filer_url}</a>'
        )
    elif fallback_log_parts:
        _n_attached = len(fallback_log_parts)
        _logs_cell = f'{_n_attached} log file(s) attached'
        if dropped_logs:
            max_mb = ecfg.get("max_attachment_mb", 8)
            _logs_cell += (
                f' — <span style="color:#c62828;">'
                f'{len(dropped_logs)} log(s) omitted (exceeded {max_mb} MB budget)'
                f'</span>'
            )
    else:
        _logs_cell = (
            f'<span style="color:#888;">not available '
            f'(configure notifications.filer or run with email)</span>'
        )
    logs_row_html = (
        '<tr style="background-color:#fafafa;">'
        '<td style="font-size:13px;color:#666;padding:6px 12px;">Logs</td>'
        f'<td style="font-size:13px;color:#222;padding:6px 12px;">{_logs_cell}</td>'
        '</tr>'
    )

    body_html = f"""\
<html>
<body style="margin:0;padding:0;background-color:#f4f4f7;font-family:Arial,Helvetica,sans-serif;">
<table width="100%" cellpadding="0" cellspacing="0" style="background-color:#f4f4f7;padding:20px 0;">
<tr><td align="center">
<table width="600" cellpadding="0" cellspacing="0" style="background-color:#ffffff;border-radius:8px;overflow:hidden;box-shadow:0 2px 8px rgba(0,0,0,0.08);">

  <!-- Header -->
  <tr>
    <td style="background-color:#1a237e;padding:24px 30px;">
      <table width="100%" cellpadding="0" cellspacing="0">
        <tr>
          <td style="color:#ffffff;font-size:20px;font-weight:bold;">AI200 Server Validation</td>
          <td align="right" style="color:#b3b8f0;font-size:13px;">{ts}</td>
        </tr>
      </table>
    </td>
  </tr>

  <!-- Status Banner -->
  <tr>
    <td style="background-color:{status_bg};padding:16px 30px;border-bottom:1px solid #e0e0e0;">
      <table width="100%" cellpadding="0" cellspacing="0">
        <tr>
          <td style="font-size:18px;font-weight:bold;color:{color_status};">{status_icon}</td>
          <td align="right" style="font-size:14px;color:#555;">Pass Rate: <b>{pass_rate}</b></td>
        </tr>
      </table>
    </td>
  </tr>

  <!-- DUT Hardware Info -->
  <tr>
    <td style="padding:20px 30px 10px 30px;">
      <table width="100%" cellpadding="0" cellspacing="0" style="border:1px solid #e0e0e0;border-radius:6px;border-collapse:separate;overflow:hidden;">
        <tr style="background-color:#f8f9fa;">
          <td style="font-size:12px;color:#666;text-transform:uppercase;font-weight:bold;padding:10px 12px;" colspan="4">Device Under Test</td>
        </tr>
        <tr>
          <td style="font-size:12px;color:#666;padding:6px 12px;width:80px;">Host</td>
          <td style="font-size:12px;color:#222;padding:6px 12px;font-weight:bold;">{hostname}</td>
          <td style="font-size:12px;color:#666;padding:6px 12px;width:80px;">IP</td>
          <td style="font-size:12px;color:#222;padding:6px 12px;">{dut_ip}</td>
        </tr>
        <tr style="background-color:#fafafa;">
          <td style="font-size:12px;color:#666;padding:6px 12px;">CPU</td>
          <td style="font-size:12px;color:#222;padding:6px 12px;" colspan="3">{dut_cpu}</td>
        </tr>
        <tr>
          <td style="font-size:12px;color:#666;padding:6px 12px;">Cores</td>
          <td style="font-size:12px;color:#222;padding:6px 12px;">{dut_cores} vCPUs</td>
          <td style="font-size:12px;color:#666;padding:6px 12px;">RAM</td>
          <td style="font-size:12px;color:#222;padding:6px 12px;">{dut_memory}</td>
        </tr>
        <tr style="background-color:#fafafa;">
          <td style="font-size:12px;color:#666;padding:6px 12px;">OS</td>
          <td style="font-size:12px;color:#222;padding:6px 12px;">{dut_os}</td>
          <td style="font-size:12px;color:#666;padding:6px 12px;">Kernel</td>
          <td style="font-size:12px;color:#222;padding:6px 12px;">{dut_kernel}</td>
        </tr>
        <tr>
          <td style="font-size:12px;color:#666;padding:6px 12px;">Motherboard Serial</td>
          <td style="font-size:12px;color:#222;padding:6px 12px;font-weight:bold;font-family:monospace;" colspan="3">{dut_mb_serial}</td>
        </tr>
        <tr style="background-color:#fafafa;">
          <td style="font-size:12px;color:#666;padding:6px 12px;">Storage</td>
          <td style="font-size:12px;color:#222;padding:6px 12px;" colspan="3">{dut_storage}</td>
        </tr>
      </table>
    </td>
  </tr>

  <!-- Run Details -->
  <tr>
    <td style="padding:10px 30px 10px 30px;">
      <table width="100%" cellpadding="0" cellspacing="0" style="border:1px solid #e0e0e0;border-radius:6px;border-collapse:separate;overflow:hidden;">
        <tr style="background-color:#f8f9fa;">
          <td style="font-size:12px;color:#666;text-transform:uppercase;font-weight:bold;padding:10px 12px;" colspan="2">Run Details</td>
        </tr>
        <tr>
          <td style="font-size:13px;color:#666;padding:6px 12px;width:120px;">Duration</td>
          <td style="font-size:13px;color:#222;padding:6px 12px;">{elapsed}</td>
        </tr>
        <tr style="background-color:#fafafa;">
          <td style="font-size:13px;color:#666;padding:6px 12px;">Total Tests</td>
          <td style="font-size:13px;color:#222;padding:6px 12px;">{total}</td>
        </tr>
        <tr>
          <td style="font-size:13px;color:#666;padding:6px 12px;">Report</td>
          <td style="font-size:13px;color:#222;padding:6px 12px;">{report_name} (attached)</td>
        </tr>
        {logs_row_html}
      </table>
    </td>
  </tr>

  <!-- Results Grid -->
  <tr>
    <td style="padding:10px 30px 20px 30px;">
      <table width="100%" cellpadding="0" cellspacing="8" style="border-collapse:separate;">
        <tr>
          <td width="33%" align="center" style="background-color:#e8f5e9;border-radius:6px;padding:14px 8px;">
            <div style="font-size:28px;font-weight:bold;color:#2e7d32;">{passed}</div>
            <div style="font-size:11px;color:#555;text-transform:uppercase;margin-top:4px;">Passed</div>
          </td>
          <td width="33%" align="center" style="background-color:{'#ffebee' if failed else '#f5f5f5'};border-radius:6px;padding:14px 8px;">
            <div style="font-size:28px;font-weight:bold;color:{'#c62828' if failed else '#999'};">{failed}</div>
            <div style="font-size:11px;color:#555;text-transform:uppercase;margin-top:4px;">Failed</div>
          </td>
          <td width="33%" align="center" style="background-color:#fff8e1;border-radius:6px;padding:14px 8px;">
            <div style="font-size:28px;font-weight:bold;color:#f57f17;">{skipped}</div>
            <div style="font-size:11px;color:#555;text-transform:uppercase;margin-top:4px;">Skipped</div>
          </td>
        </tr>
      </table>
    </td>
  </tr>

  <!-- XFail/Errors row (if any) -->
  {'<tr><td style="padding:0 30px 10px 30px;font-size:13px;color:#666;">XFailed: ' + str(xfailed) + ' | XPassed: ' + str(xpassed) + (' | <span style="color:#c62828;">Errors: ' + str(errors) + '</span>' if errors else '') + '</td></tr>' if xfailed or xpassed or errors else ''}

  <!-- Failed Tests List (if any) -->
  {failed_tests_html}

  <!-- Footer -->
  <tr>
    <td style="background-color:#f8f9fa;padding:16px 30px;border-top:1px solid #e0e0e0;">
      <table width="100%" cellpadding="0" cellspacing="0">
        <tr>
          <td style="font-size:12px;color:#888;">AI200 ServerAutomation Framework</td>
          <td align="right" style="font-size:12px;color:#888;">Full report attached</td>
        </tr>
      </table>
    </td>
  </tr>

</table>
</td></tr>
</table>
</body>
</html>
"""

    msg = MIMEMultipart("mixed")
    msg["From"]    = from_addr
    msg["To"]      = ", ".join(to_addresses)
    msg["Subject"] = subject
    msg.attach(MIMEText(body_html, "html"))

    report_size = os.path.getsize(report_path)
    with open(report_path, "rb") as f:
        part = MIMEBase("application", "octet-stream")
        part.set_payload(f.read())
    encoders.encode_base64(part)
    part.add_header("Content-Disposition", f'attachment; filename="{report_name}"')
    msg.attach(part)

    # Attach fallback commands.log files (Tier 2 — only when filer copy failed)
    for _attach_name, _log_bytes in fallback_log_parts:
        _lpart = MIMEBase("text", "plain")
        _lpart.set_payload(_log_bytes)
        encoders.encode_base64(_lpart)
        _lpart.add_header(
            "Content-Disposition", f'attachment; filename="{_attach_name}"'
        )
        msg.attach(_lpart)

    # ── 6. Send ──────────────────────────────────────────────────────────────
    log = logging.getLogger("conftest.notify")
    try:
        if use_tls:
            smtp = smtplib.SMTP(smtp_host, smtp_port, timeout=30)
            smtp.starttls()
        else:
            smtp = smtplib.SMTP(smtp_host, smtp_port, timeout=30)
        if smtp_user and smtp_pass:
            smtp.login(smtp_user, smtp_pass)
        smtp.sendmail(from_addr, to_addresses, msg.as_string())
        smtp.quit()
        log.info(
            "Report emailed to %s (%d KB, %d log attachment(s)) via %s:%s",
            ", ".join(to_addresses), report_size // 1024,
            len(fallback_log_parts), smtp_host, smtp_port,
        )
    except Exception as exc:
        log.warning("Failed to send email notification: %s", exc)
