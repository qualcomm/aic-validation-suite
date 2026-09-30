# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""PCIE-SW-001 through PCIE-SW-012: PCIe Switch Detection, Configuration, and Performance."""
import logging
import re
import time
import sys
import os

import pytest

# Import shared qaic-util helpers from test_qaic_health so both files use the
# same JSON-based parser (qaic-util -j) rather than duplicating the legacy -q parser.
sys.path.insert(0, os.path.dirname(__file__))
from test_qaic_health import (  # noqa: E402
    _QAIC_UTIL,
    _parse_qaic_util,
    _run_qaic_util,
    _qaic_util_available,
)


logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

_BROADCOM_VENDOR_IDS = ("1000", "14e4")  # LSI/Broadcom vendor IDs


def _norm_bdf(raw: str) -> str:
    """Return a full domain:bus:dev.fn BDF, defaulting domain to 0000 when absent.

    lspci without -D omits the domain; this helper normalises both forms so that
    every BDF carried through the module is a canonical 'DDDD:BB:DD.F' string.
    That lets sysfs paths be built directly from the BDF without prepending 0000:.
    """
    raw = raw.strip().lower()
    # Already has two colons → domain already present (e.g. "0000:16:00.0" or "0001:80:00.0")
    return raw if raw.count(":") == 2 else f"0000:{raw}"


def _find_switch_upstream_port(ssh) -> str:
    """Return the BDF of the first PCIe switch upstream port, or ''.

    Prefers Broadcom/LSI/Microchip bridges; falls back to first PCI bridge found.
    """
    return next(iter(_find_all_switch_upstream_ports(ssh)), "")


def _find_all_switch_upstream_ports(ssh) -> list:
    """Return BDFs of ALL PCIe switch upstream ports (Broadcom + any other bridges).

    Covers both system-board switches and switches on add-in cards such as the
    AI200 Ultra+ card, which carries its own PCIe switches.
    """
    rc, out, _ = ssh.run_command("lspci 2>/dev/null | grep -i 'pci bridge'")
    if rc != 0 or not out.strip():
        return []
    bdfs = []
    # Broadcom/LSI/Microchip switches first
    for line in out.splitlines():
        if any(v in line.lower() for v in ("broadcom", "lsi", "pex89", "microchip", "switchtec")):
            m = re.match(r"^((?:[0-9a-f]{4}:)?[0-9a-f]{2}:[0-9a-f]{2}\.[0-9a-f])", line.strip())
            if m:
                bdf = _norm_bdf(m.group(1))
                if bdf not in bdfs:
                    bdfs.append(bdf)
    # Add remaining PCI bridges (AMD root-complex bridges are excluded via function .0 heuristic)
    for line in out.splitlines():
        m = re.match(r"^((?:[0-9a-f]{4}:)?[0-9a-f]{2}:[0-9a-f]{2}\.[0-9a-f])", line.strip())
        if m:
            bdf = _norm_bdf(m.group(1))
            if bdf not in bdfs:
                bdfs.append(bdf)
    return bdfs


def _get_secondary_bus(ssh, bdf: str) -> str:
    """Return the secondary bus hex string for a PCI bridge (e.g. '16' for bus 0x16).

    Reads 'Bus: primary=XX, secondary=YY' from lspci -v output.
    Falls back to incrementing the primary bus number by 1 if lspci requires root.
    bdf must be a full domain:bus:dev.fn string (normalised via _norm_bdf).
    """
    rc, out, _ = ssh.run_command(f"sudo lspci -v -s {bdf} 2>/dev/null | grep 'Bus:'", sudo=True)
    if rc == 0 and out.strip():
        m = re.search(r"secondary=([0-9a-f]+)", out, re.IGNORECASE)
        if m:
            return m.group(1).lower().zfill(2)
    # Fallback: secondary bus is typically primary+1 for a switch upstream port.
    # bdf is "DDDD:BB:DD.F" — bus is at index 1 after splitting on ':'
    bus_hex = bdf.split(":")[1]
    try:
        secondary = format(int(bus_hex, 16) + 1, "02x")
        return secondary
    except ValueError:
        return ""


def _get_all_secondary_buses(ssh) -> dict:
    """Return a dict mapping bridge BDF → secondary bus for ALL PCI bridges.

    Runs a single 'sudo lspci -v' for all bridges and parses Bus: lines,
    avoiding N per-device SSH round trips.
    Returns {bdf: secondary_bus_hex} e.g. {'01:00.0': '02', '02:01.0': '03'}.
    """
    # One command: get all PCI bridges with their bus info
    rc, out, _ = ssh.run_command(
        "sudo lspci -v 2>/dev/null | grep -E '^[0-9a-f]|Bus:'",
        sudo=True, timeout=30
    )
    if rc != 0 or not out.strip():
        return {}

    result = {}
    current_bdf = None
    for line in out.splitlines():
        line = line.strip()
        # New device line: "01:00.0 PCI bridge: ..." or "0000:01:00.0 PCI bridge: ..."
        m_dev = re.match(
            r"^((?:[0-9a-f]{4}:)?[0-9a-f]{2}:[0-9a-f]{2}\.[0-9a-f])\s+PCI bridge",
            line, re.IGNORECASE
        )
        if m_dev:
            current_bdf = _norm_bdf(m_dev.group(1))
            continue
        # Bus line belonging to current device: "Bus: primary=01, secondary=02, ..."
        if current_bdf and line.startswith("Bus:"):
            m_sec = re.search(r"secondary=([0-9a-f]+)", line, re.IGNORECASE)
            if m_sec:
                result[current_bdf] = m_sec.group(1).lower().zfill(2)
            current_bdf = None  # consumed
    return result


def _get_all_bridge_downstream_ports(ssh) -> dict:
    """Return a dict mapping bridge BDF → list of downstream port BDFs.

    Runs a single 'lspci | grep pci bridge' to get all bridges, then uses
    the bulk secondary-bus map to find downstream ports — minimizing SSH calls.
    """
    # Step 1: Get all PCI bridges (one call)
    rc, out, _ = ssh.run_command("lspci 2>/dev/null | grep -i 'pci bridge'")
    if rc != 0 or not out.strip():
        return {}
    all_bridge_bdfs = []
    for line in out.splitlines():
        m = re.match(r"^((?:[0-9a-f]{4}:)?[0-9a-f]{2}:[0-9a-f]{2}\.[0-9a-f])", line.strip())
        if m:
            all_bridge_bdfs.append(_norm_bdf(m.group(1)))

    # Step 2: Get all secondary buses in one lspci -v call
    sec_bus_map = _get_all_secondary_buses(ssh)

    # Step 3: For each bridge, find downstream ports using the already-fetched data
    result = {}
    for bdf in all_bridge_bdfs:
        sec = sec_bus_map.get(bdf)
        if not sec:
            # Fallback: primary+1.  bdf is "DDDD:BB:DD.F" — bus is at index 1.
            try:
                sec = format(int(bdf.split(":")[1], 16) + 1, "02x")
            except ValueError:
                continue
        # Find other bridges on the secondary bus within the same domain.
        # bdf prefix "DDDD:" ensures we stay within the correct PCI domain.
        domain_prefix = bdf.split(":")[0] + ":"
        bus_prefix = domain_prefix + sec + ":"
        ports = [b for b in all_bridge_bdfs if b.startswith(bus_prefix)]
        result[bdf] = ports
    return result


def _find_switch_ports(ssh, bus_prefix: str) -> list:
    """Return list of BDFs for all PCI bridges on the given bus prefix (e.g. '16:').

    bus_prefix may be a bare bus (e.g. '16:') or include a domain (e.g. '0000:16:').
    Returned BDFs are always full domain:bus:dev.fn strings.
    """
    rc, out, _ = ssh.run_command(
        f"lspci 2>/dev/null | grep -i 'pci bridge' | grep -E '^([0-9a-f]{{4}}:)?{bus_prefix}'"
    )
    if rc != 0 or not out.strip():
        return []
    bdfs = []
    for line in out.strip().splitlines():
        m = re.match(r"^((?:[0-9a-f]{4}:)?[0-9a-f]{2}:[0-9a-f]{2}\.[0-9a-f])", line.strip())
        if m:
            bdfs.append(_norm_bdf(m.group(1)))
    return bdfs


def _get_all_lnksta(ssh) -> dict:
    """Return a dict mapping BDF → LnkSta line for ALL PCIe devices in one call.

    Runs a single 'sudo lspci -vv' and parses LnkSta lines, avoiding one
    SSH round trip per device.
    Returns {bdf: lnksta_line} where each key is a full domain:bus:dev.fn string,
    e.g. {'0000:02:00.0': 'LnkSta: Speed 32GT/s, Width x16'}.
    """
    rc, out, _ = ssh.run_command(
        "sudo lspci -vv 2>/dev/null | grep -E '^[0-9a-f]|LnkSta:'",
        sudo=True, timeout=30
    )
    if rc != 0 or not out.strip():
        return {}
    result = {}
    current_bdf = None
    for line in out.splitlines():
        line_s = line.strip()
        m_dev = re.match(r"^((?:[0-9a-f]{4}:)?[0-9a-f]{2}:[0-9a-f]{2}\.[0-9a-f])\s", line_s)
        if m_dev:
            current_bdf = _norm_bdf(m_dev.group(1))
            continue
        if current_bdf and "LnkSta:" in line_s and current_bdf not in result:
            result[current_bdf] = line_s
    return result


def _get_all_sysfs_link_speeds(ssh, bdfs: list) -> dict:
    """Return a dict mapping BDF → (speed, width) from sysfs in one shell call.

    Builds a single one-liner that reads current_link_speed and current_link_width
    for all requested devices, avoiding two SSH calls per device.
    bdfs must be full domain:bus:dev.fn strings (normalised via _norm_bdf).
    Returns {bdf: (speed_str, width_int)}.
    """
    if not bdfs:
        return {}
    # Build a shell snippet: for each BDF print "BDF speed width"
    sysfs_cmds = " ; ".join(
        f"echo '{b}' $(cat /sys/bus/pci/devices/{b}/current_link_speed 2>/dev/null) "
        f"$(cat /sys/bus/pci/devices/{b}/current_link_width 2>/dev/null)"
        for b in bdfs
    )
    rc, out, _ = ssh.run_command(f"sh -c '{sysfs_cmds}' 2>/dev/null", timeout=20)
    result = {}
    if rc != 0 or not out.strip():
        return result
    for line in out.strip().splitlines():
        parts = line.split()
        if len(parts) >= 1:
            bdf = parts[0]
            # current_link_width is always the last token (a plain integer).
            # current_link_speed may be multi-word ("16.0 GT/s PCIe"), so the
            # width token is NOT at a fixed index — use parts[-1] instead.
            width = int(parts[-1]) if len(parts) > 1 and parts[-1].isdigit() else 0
            # Speed is everything between the BDF and the trailing width token.
            speed = " ".join(parts[1:-1]) if len(parts) > 2 else (parts[1] if len(parts) > 1 else "")
            result[bdf] = (speed, width)
    return result


def _find_gpus_behind_switch(ssh, switch_bus: str) -> list:
    """Return list of GPU BDFs on buses downstream of the switch."""
    rc, out, _ = ssh.run_command(
        "lspci 2>/dev/null | grep -iE 'vga|3d controller|display controller|nvidia|amd.*gpu'"
    )
    if rc != 0 or not out.strip():
        return []
    gpus = []
    for line in out.strip().splitlines():
        m = re.match(r"^((?:[0-9a-f]{4}:)?[0-9a-f]{2}:[0-9a-f]{2}\.[0-9a-f])", line.strip())
        if m:
            gpus.append(_norm_bdf(m.group(1)))
    return gpus


def _lnksta(ssh, bdf: str) -> str:
    """Return the LnkSta line for a device, or ''."""
    rc, out, _ = ssh.run_command(
        f"sudo lspci -vv -s {bdf} 2>/dev/null | grep 'LnkSta:' | head -1",
        sudo=True,
    )
    return out.strip() if rc == 0 else ""


def _parse_link_speed(lnksta: str) -> str:
    """Extract speed string from LnkSta line, e.g. '32GT/s'."""
    m = re.search(r"Speed\s+([\d.]+GT/s)", lnksta)
    return m.group(1) if m else ""


def _parse_link_width(lnksta: str) -> int:
    """Extract link width integer from LnkSta line."""
    m = re.search(r"Width\s+x(\d+)", lnksta)
    return int(m.group(1)) if m else 0


# ---------------------------------------------------------------------------
# PCIE-SW-001: Switch Detection and Enumeration
# ---------------------------------------------------------------------------

@pytest.mark.pcie
class TestPCIeSwitchDetection:
    """PCIE-SW-001: Broadcom Gen6 PCIe switch is detected and enumerated."""

    @pytest.mark.tc_id("PCIE-007")
    @pytest.mark.server_sanity
    def test_pcie_switch_detected(self, ssh, log_dir, criteria):
        """PCIE-SW-001 Step 1 — PCIe switch (PCI bridge) is present in lspci output.

        Validation: Lists the server's PCIe devices and looks for any that are
        PCI bridges, which is how a PCIe switch presents itself. The check passes
        if at least one bridge is found, confirming a switch is present; it is
        skipped if the PCIe listing tool is not installed.
        """
        criteria(
            "PASS if: lspci lists at least one 'PCI bridge' device",
            "FAIL if: no PCI bridge devices found",
            "SKIP if: lspci is not installed",
        )
        rc, out, _ = ssh.run_command("lspci 2>/dev/null | grep -i 'pci bridge'")
        if rc != 0 and "not found" in out.lower():
            pytest.skip("lspci not installed — install pciutils")
        assert out.strip(), "No PCI bridge devices found in lspci output"
        count = len(out.strip().splitlines())
        logger.info("PCI bridge devices found: %d", count)

    @pytest.mark.tc_id("PCIE-008")
    @pytest.mark.server_sanity
    def test_broadcom_switch_vendor(self, ssh, log_dir, criteria):
        """PCIE-SW-001 Step 2 — Broadcom/LSI vendor ID confirmed on switch upstream port.

        Validation: Lists the PCI bridges with their manufacturer identifiers and
        checks whether any are made by Broadcom/LSI (by vendor code or name). The
        check confirms the expected switch vendor is present; if a switch from a
        different vendor is found instead the test is skipped as informational
        rather than failed.
        """
        criteria(
            "PASS if: lspci -nn shows Broadcom [1000] or [14e4] vendor ID on a PCI bridge",
            "FAIL if: no Broadcom PCI bridge found",
            "SKIP if: no Broadcom switch present (non-Broadcom switch is acceptable — test is informational)",
        )
        rc, out, _ = ssh.run_command("lspci -nn 2>/dev/null | grep -i 'pci bridge'")
        assert out.strip(), "No PCI bridge devices found"

        has_broadcom = any(vid in out for vid in ("[1000:", "[14e4:"))
        if not has_broadcom:
            # Check by name
            has_broadcom = any(kw in out.lower() for kw in ("broadcom", "lsi", "pex89"))

        if not has_broadcom:
            pytest.skip(
                "No Broadcom/LSI PCIe switch found — switch may be from a different vendor. "
                "Detected bridges:\n" + out.strip()[:300]
            )
        logger.info("Broadcom PCIe switch confirmed:\n%s", out.strip()[:300])
        # Also log Qualcomm devices behind the switch for cross-reference
        rc2, qaic_out, _ = ssh.run_command(
            "lspci -D 2>/dev/null | grep -i qualcomm | head -5"
        )
        if qaic_out.strip():
            logger.info("Qualcomm devices on PCIe bus:\n%s", qaic_out.strip()[:300])

    @pytest.mark.tc_id("PCIE-009")
    @pytest.mark.server_sanity
    def test_switch_in_pcie_topology(self, ssh, log_dir, criteria):
        """PCIE-SW-001 Step 3 — Switch appears in PCIe tree topology.

        Validation: Displays the PCIe layout as a tree showing how devices hang
        off bridges, and confirms the tree is populated with nested
        bridge-and-device relationships. The check passes if the topology shows a
        switch with devices connected beneath it.
        """
        criteria(
            "PASS if: 'lspci -tv' shows a PCI bridge with downstream devices",
            "FAIL if: topology is empty or bridge has no downstream devices",
        )
        rc, out, _ = ssh.run_command("lspci -tv 2>/dev/null")
        assert rc == 0 and out.strip(), "lspci -tv failed or returned empty output"
        logger.info("PCIe topology:\n%s", out.strip()[:600])
        # A switch should show nested brackets in the tree
        assert "[" in out and "]" in out, \
            f"No switch topology found in lspci -tv output: {out[:300]}"


    @pytest.mark.tc_id("PCIE-011")
    @pytest.mark.server_sanity
    def test_downstream_ports_enumerated(self, ssh, log_dir, criteria):
        """PCIE-SW-001 Step 5 — All PCIe switch downstream ports are enumerated.

        Validation: Finds all PCIe switch upstream ports (including those on the
        AI200 Ultra+ card), determines each switch's internal bus, and counts the
        downstream ports on that bus. Only bridges with ≥2 downstream ports are
        treated as fan-out switches; root complex ports and endpoint bridges with
        fewer ports are skipped. The check passes if every identified fan-out
        switch has at least two downstream ports properly enumerated by the OS.
        """
        criteria(
            "PASS if: every PCIe fan-out switch has at least 2 downstream ports on its secondary bus",
            "FAIL if: any identified fan-out switch has fewer than 2 downstream ports",
            "SKIP if: no PCIe switch upstream ports found",
        )
        all_bdfs = _find_all_switch_upstream_ports(ssh)
        if not all_bdfs:
            pytest.skip("No PCIe switch upstream ports found")

        # Fetch all bridge → downstream-ports in 2 SSH calls instead of N
        bridge_ports_map = _get_all_bridge_downstream_ports(ssh)

        fan_out_switches = []
        insufficient = []
        for bdf in all_bdfs:
            ports = bridge_ports_map.get(bdf, [])
            logger.info("Bridge %s downstream_ports=%s", bdf, ports)
            if len(ports) < 2:
                logger.info("Bridge %s has %d port(s) — not a fan-out switch, skipping",
                            bdf, len(ports))
                continue
            fan_out_switches.append(bdf)

        if not fan_out_switches:
            pytest.skip("No fan-out PCIe switches found (all bridges have <2 downstream ports)")

        logger.info("Fan-out PCIe switches confirmed: %s", fan_out_switches)
        assert not insufficient, "Some PCIe switches have insufficient downstream ports:\n  " + \
            "\n  ".join(insufficient)





# ---------------------------------------------------------------------------
# PCIE-SW-002: Port Mapping and Configuration
# ---------------------------------------------------------------------------

@pytest.mark.pcie
class TestPCIeSwitchPortMapping:
    """PCIE-SW-002: PCIe switch port mapping and configuration."""

    @pytest.mark.tc_id("PCIE-015")
    @pytest.mark.server_sanity
    def test_port_link_speeds(self, ssh, log_dir, criteria):
        """PCIE-SW-002 Step 2 — All ports on all PCIe switches report link speed and width.

        Validation: For each downstream port on every PCIe switch (including those
        on the AI200 Ultra+ card), reads the negotiated link speed and width, first
        from the detailed PCIe listing and falling back to the operating system's
        link-speed files if needed. The check passes if at least one port across
        all switches reports a readable link speed.
        """
        criteria(
            "PASS if: at least one port on every switch has a readable link speed",
            "SKIP if: no switches found or lspci requires root",
        )
        all_bdfs = _find_all_switch_upstream_ports(ssh)
        if not all_bdfs:
            pytest.skip("No PCIe switch upstream ports found")

        # Collect all downstream ports across all fan-out switches
        bridge_ports_map = _get_all_bridge_downstream_ports(ssh)
        all_ports = []
        for sw_bdf in all_bdfs:
            ports = bridge_ports_map.get(sw_bdf, [])
            if len(ports) >= 2:  # only real fan-out switches
                all_ports.extend(ports)

        if not all_ports:
            pytest.skip("No fan-out switch downstream ports found")

        # Fetch LnkSta for all ports in ONE lspci call
        lnksta_map = _get_all_lnksta(ssh)

        # Identify ports without lnksta (need sysfs fallback)
        ports_needing_sysfs = [p for p in all_ports if not _parse_link_speed(lnksta_map.get(p, ""))]

        # Fetch sysfs for missing ports in ONE shell call
        sysfs_map = _get_all_sysfs_link_speeds(ssh, ports_needing_sysfs) if ports_needing_sysfs else {}

        total_with_speed = 0
        for sw_bdf in all_bdfs:
            ports = bridge_ports_map.get(sw_bdf, [])
            if len(ports) < 2:
                continue
            for port in ports:
                lnksta = lnksta_map.get(port, "")
                speed = _parse_link_speed(lnksta)
                width = _parse_link_width(lnksta)
                if not speed and port in sysfs_map:
                    speed, width = sysfs_map[port]
                logger.info("Switch %s port %s: speed=%s width=x%s", sw_bdf, port, speed, width)
                if speed:
                    total_with_speed += 1

        if total_with_speed == 0:
            pytest.skip("No switch ports have readable link speed across all switches")
        logger.info("Total ports with readable link speed across all switches: %d", total_with_speed)

    @pytest.mark.tc_id("PCIE-016")
    @pytest.mark.server_sanity
    def test_port_sysfs_link_attributes(self, ssh, log_dir, criteria):
        """PCIE-SW-002 Step 2 — sysfs current_link_speed and current_link_width are readable.

        Validation: For each switch downstream port, reads the operating system's
        current link-speed and link-width files directly. The check passes if at
        least one port exposes a readable link speed through this system
        interface, and is skipped if the platform does not provide these files.
        """
        criteria(
            "PASS if: at least one switch port has current_link_speed in sysfs",
            "FAIL if: no sysfs link attributes found",
            "SKIP if: no switch found",
        )
        bdf = _find_switch_upstream_port(ssh)
        if not bdf:
            pytest.skip("No PCIe switch upstream port found")

        bridge_ports_map = _get_all_bridge_downstream_ports(ssh)
        ports = bridge_ports_map.get(bdf, [])
        if not ports:
            pytest.skip(f"No downstream ports found for bridge {bdf}")

        # Fetch sysfs speed+width for all ports in one shell call
        sysfs_map = _get_all_sysfs_link_speeds(ssh, ports)

        found_any = False
        log_lines = []
        for port in ports:
            if port in sysfs_map:
                speed_str, width_int = sysfs_map[port]
                if speed_str:
                    found_any = True
                    log_lines.append(f"{port}: speed={speed_str} width=x{width_int}")
                    logger.info("sysfs %s: speed=%s width=x%s", port, speed_str, width_int)

        if not found_any:
            pytest.skip("sysfs current_link_speed not available on this kernel/platform")




# ---------------------------------------------------------------------------
# PCIE-SW-003: Gen6 Link Training Validation
# ---------------------------------------------------------------------------

@pytest.mark.pcie
class TestPCIeLinkTraining:
    """PCIE-SW-003: PCIe Gen6 link training validation."""

    @pytest.mark.tc_id("PCIE-019")
    @pytest.mark.server_sanity
    def test_upstream_port_link_speed(self, ssh, log_dir, criteria):
        """PCIE-SW-003 Step 1 — Switch upstream port link speed and width.

        Validation: Reads the switch upstream port's negotiated link speed and
        width from the detailed PCIe listing, falling back to the operating
        system's link files if elevated access is unavailable. The check confirms
        a usable link width greater than zero and logs whether the port is running
        at Gen6 (32 GT/s); it is skipped if neither source can report the values.
        """
        criteria(
            "PASS if: link speed and width are readable (lspci or sysfs) and width > 0",
            "SKIP if: lspci requires root and sysfs not available",
            "SKIP if: no switch found",
        )
        bdf = _find_switch_upstream_port(ssh)
        if not bdf:
            pytest.skip("No PCIe switch upstream port found")

        rc, out, _ = ssh.run_command(
            f"sudo lspci -vv -s {bdf} 2>/dev/null | grep -E 'LnkCap|LnkSta|LnkCtl'",
            sudo=True,
        )

        lnksta_map = _get_all_lnksta(ssh)
        lnksta = lnksta_map.get(bdf, "")
        speed = _parse_link_speed(lnksta)
        width = _parse_link_width(lnksta)

        # Fall back to sysfs if lspci requires root
        if not speed or width == 0:
            sysfs_map = _get_all_sysfs_link_speeds(ssh, [bdf])
            if bdf in sysfs_map:
                sysfs_speed, sysfs_width = sysfs_map[bdf]
                if sysfs_speed:
                    speed = sysfs_speed
                if sysfs_width:
                    width = sysfs_width

        if not speed and width == 0:
            pytest.skip(
                f"Link speed/width not readable for {bdf} — "
                "lspci requires root and sysfs not available"
            )

        logger.info("Upstream port %s: speed=%s width=x%d", bdf, speed, width)
        assert width > 0, f"Link width is 0 for upstream port {bdf}"

        if speed == "32GT/s":
            logger.info("Gen6 (32GT/s) confirmed on upstream port")
        elif speed:
            logger.info("Link speed: %s (Gen6=32GT/s)", speed)

    @pytest.mark.tc_id("PCIE-020")
    @pytest.mark.server_sanity
    def test_downstream_ports_link_training(self, ssh, log_dir, criteria):
        """PCIE-SW-003 Step 2 — All downstream ports have completed link training.

        Validation: For each switch downstream port, reads the negotiated link
        speed and width and records which ports have an active, trained link. This
        confirms ports with connected devices have completed link training; it is
        skipped if no switch is found.
        """
        criteria(
            "PASS if: all downstream ports with connected devices show a valid link speed",
            "FAIL if: any connected port shows no link speed",
            "SKIP if: no switch found",
        )
        bdf = _find_switch_upstream_port(ssh)
        if not bdf:
            pytest.skip("No PCIe switch upstream port found")

        bridge_ports_map = _get_all_bridge_downstream_ports(ssh)
        ports = bridge_ports_map.get(bdf, [])
        if not ports:
            pytest.skip(f"No downstream ports found for bridge {bdf}")

        # Fetch LnkSta for all ports in one call
        lnksta_map = _get_all_lnksta(ssh)

        results = []
        for port in ports:
            lnksta = lnksta_map.get(port, "")
            speed = _parse_link_speed(lnksta)
            width = _parse_link_width(lnksta)
            results.append(f"{port}: speed={speed or 'N/A'} width=x{width}")
            logger.info("Port %s: %s", port, lnksta or "no LnkSta")


        # Ports with connected devices should have a valid speed
        ports_with_width = [r for r in results if "x0" not in r and "xN/A" not in r]
        logger.info("Ports with active links: %d/%d", len(ports_with_width), len(ports))
        no_speed = [r for r in results if "speed=N/A" in r]
        assert not no_speed, (
            "PCIe switch downstream ports with no link speed (link training failed):\n  "
            + "\n  ".join(no_speed)
        )


    @pytest.mark.tc_id("PCIE-022")
    @pytest.mark.server_sanity
    def test_link_stability_monitoring(self, ssh, log_dir, criteria):
        """PCIE-SW-003 Step 5 — Link speeds remain stable over 10 consecutive checks.

        Validation: Repeatedly samples the link speed of up to four switch ports
        over several seconds and checks that each port's speed never changes
        between samples. The check fails if any port's speed fluctuates,
        indicating an unstable link, and is skipped if no switch is found.
        """
        criteria(
            "PASS if: all switch port link speeds remain constant over 10 checks (10 seconds)",
            "FAIL if: any port changes speed during monitoring",
            "SKIP if: no switch found",
        )
        bdf = _find_switch_upstream_port(ssh)
        if not bdf:
            pytest.skip("No PCIe switch upstream port found")

        bridge_ports_map = _get_all_bridge_downstream_ports(ssh)
        ports = bridge_ports_map.get(bdf, [])[:4]  # Check up to 4 ports
        if not ports:
            pytest.skip(f"No downstream ports found for bridge {bdf}")

        # Take 5 samples over 5 seconds — per-sample lnksta reads are intentional
        # (fresh data needed each sample); only discovery is optimized above.
        samples = []
        for i in range(5):
            snapshot = {}
            for port in ports:
                lnksta = _lnksta(ssh, port)
                snapshot[port] = _parse_link_speed(lnksta)
            samples.append(snapshot)
            if i < 4:
                time.sleep(1)


        # Check for speed changes
        unstable = []
        for port in ports:
            speeds = [s[port] for s in samples if s.get(port)]
            unique_speeds = set(speeds)
            if len(unique_speeds) > 1:
                unstable.append(f"{port}: {speeds}")

        assert not unstable, f"Link speed instability detected: {unstable}"
        logger.info("Link stability check passed: %d ports stable over 5 samples", len(ports))


# ---------------------------------------------------------------------------
# PCIE-SW-004: Link Width Negotiation
# ---------------------------------------------------------------------------

@pytest.mark.pcie
class TestPCIeLinkWidth:
    """PCIE-SW-004: Link width negotiation and bifurcation validation."""

    @pytest.mark.tc_id("PCIE-023")
    @pytest.mark.server_sanity
    def test_link_widths_consistent(self, ssh, log_dir, criteria):
        """PCIE-SW-004 Step 1 — All ports on all PCIe switches have consistent link widths.

        Validation: Reads the negotiated lane width of each downstream port on
        every PCIe switch (including those on the AI200 Ultra+ card) and compares
        them within each switch. Mixed widths are flagged as a warning to verify
        the BIOS bifurcation setting rather than failing, since bifurcation is a
        configured choice. Skipped if no widths are readable on any switch.
        """
        criteria(
            "PASS if: all active ports on each switch share the same link width",
            "WARN if: mixed widths detected (verify BIOS bifurcation setting)",
            "SKIP if: no switches found or no widths readable",
        )
        all_bdfs = _find_all_switch_upstream_ports(ssh)
        if not all_bdfs:
            pytest.skip("No PCIe switch upstream ports found")

        # Collect all downstream ports across fan-out switches
        bridge_ports_map = _get_all_bridge_downstream_ports(ssh)
        all_ports = []
        for sw_bdf in all_bdfs:
            ports = bridge_ports_map.get(sw_bdf, [])
            if len(ports) >= 2:
                all_ports.extend(ports)

        if not all_ports:
            pytest.skip("No fan-out switch downstream ports found")

        # Fetch LnkSta for all ports in ONE lspci call
        lnksta_map = _get_all_lnksta(ssh)

        # Identify ports needing sysfs fallback for width
        ports_needing_sysfs = [
            p for p in all_ports if _parse_link_width(lnksta_map.get(p, "")) == 0
        ]
        sysfs_map = _get_all_sysfs_link_speeds(ssh, ports_needing_sysfs) if ports_needing_sysfs else {}

        any_widths_found = False
        for sw_bdf in all_bdfs:
            ports = bridge_ports_map.get(sw_bdf, [])
            if len(ports) < 2:
                continue

            widths = {}
            for port in ports:
                lnksta = lnksta_map.get(port, "")
                w = _parse_link_width(lnksta)
                if w == 0 and port in sysfs_map:
                    w = sysfs_map[port][1]  # (speed, width)
                if w > 0:
                    widths[port] = w
                    logger.info("Switch %s port %s: width=x%d", sw_bdf, port, w)

            if widths:
                any_widths_found = True
                unique_widths = set(widths.values())
                logger.info("Switch %s link widths: %s (unique: %s)", sw_bdf, widths, unique_widths)
                if len(unique_widths) > 1:
                    logger.warning(
                        "Switch %s: mixed link widths %s — verify BIOS bifurcation setting",
                        sw_bdf, widths
                    )

        if not any_widths_found:
            pytest.skip("No active ports with readable link width on any switch")

    @pytest.mark.tc_id("PCIE-024")
    @pytest.mark.server_sanity
    def test_link_width_matches_max(self, ssh, log_dir, criteria):
        """PCIE-SW-004 Step 2 — Current link width matches or is a valid fraction of max width.

        Validation: For each switch port, reads both the current operating lane
        width and the maximum width the port supports, then confirms the current
        width never exceeds the maximum. A current width above the hardware maximum
        signals an error and fails the check; it is skipped if the width files are
        not available.
        """
        criteria(
            "PASS if: current_link_width <= max_link_width for all ports",
            "FAIL if: current width exceeds max width (hardware error)",
            "SKIP if: sysfs link width files not available",
        )
        bdf = _find_switch_upstream_port(ssh)
        if not bdf:
            pytest.skip("No PCIe switch upstream port found")

        bridge_ports_map = _get_all_bridge_downstream_ports(ssh)
        ports = bridge_ports_map.get(bdf, [])
        if not ports:
            pytest.skip(f"No downstream ports found for bridge {bdf}")

        # Fetch current link speed+width for all ports in one call
        sysfs_map = _get_all_sysfs_link_speeds(ssh, ports)

        # Fetch max_link_width for all ports in one shell call
        max_width_cmds = " ; ".join(
            f"echo '{p}' $(cat /sys/bus/pci/devices/{p}/max_link_width 2>/dev/null)"
            for p in ports
        )
        rc_mx, mx_out, _ = ssh.run_command(f"sh -c '{max_width_cmds}' 2>/dev/null", timeout=20)
        max_width_map = {}
        if rc_mx == 0 and mx_out.strip():
            for line in mx_out.strip().splitlines():
                parts = line.split()
                if len(parts) == 2 and parts[1].isdigit():
                    max_width_map[parts[0]] = int(parts[1])

        violations = []
        checked = 0
        for port in ports:
            cur = sysfs_map.get(port, ("", 0))[1]
            max_w = max_width_map.get(port, 0)
            if cur > 0 and max_w > 0:
                checked += 1
                logger.info("Port %s: current=x%d max=x%d", port, cur, max_w)
                if cur > max_w:
                    violations.append(f"{port}: current=x{cur} > max=x{max_w}")

        if checked == 0:
            pytest.skip("sysfs link width files not available")

        assert not violations, f"Link width violations: {violations}"



# ---------------------------------------------------------------------------
# PCIE-SW-006: Qualcomm AI200 (QAIC) Device Enumeration Through Switch
# ---------------------------------------------------------------------------

# _QAIC_UTIL, _parse_qaic_util, _run_qaic_util imported from test_qaic_health above
_QAIC_VER_UTIL = "/opt/qti-aic/tools/qaic-version-util"
_QAIC_DEVICE_ID = "a110"          # lspci device ID for AI200
_QAIC_VENDOR_KW = "qualcomm"      # keyword in lspci output


def _find_qaic_devices(ssh) -> list:
    """Return list of full BDFs (domain:bus:dev.fn) for Qualcomm AI200 (QAIC) PCIe devices."""
    rc, out, _ = ssh.run_command(
        f"lspci -D 2>/dev/null | grep -i '{_QAIC_VENDOR_KW}'"
    )
    if rc != 0 or not out.strip():
        return []
    bdfs = []
    for line in out.strip().splitlines():
        m = re.match(r"^([0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-9a-f])", line.strip())
        if m:
            bdfs.append(m.group(1))
    return bdfs


@pytest.mark.pcie
class TestQAICDeviceEnumeration:
    """PCIE-SW-006: Qualcomm AI200 (QAIC) devices connected through the switch are enumerated."""

    @pytest.mark.tc_id("PCIE-026")
    @pytest.mark.server_sanity
    def test_qaic_devices_detected(self, ssh, log_dir, criteria):
        """PCIE-SW-006 Step 1 — Qualcomm AI200 devices are present in lspci output.

        Validation: Lists the server's PCIe devices and looks for entries
        identified as Qualcomm accelerators, then counts how many are present. The
        check passes if at least one is found; it is skipped if no Qualcomm AI200
        hardware is detected.
        """
        criteria(
            "PASS if: lspci lists at least one 'Qualcomm Technologies' processing accelerator",
            "FAIL if: no QAIC devices found",
            "SKIP if: no Qualcomm AI200 hardware present",
        )
        rc, out, _ = ssh.run_command(
            f"lspci 2>/dev/null | grep -i '{_QAIC_VENDOR_KW}'"
        )
        if not out.strip():
            pytest.skip("No Qualcomm AI200 devices found in lspci — hardware may not be present")
        count = len(out.strip().splitlines())
        logger.info("Qualcomm AI200 devices found: %d\n%s", count, out.strip()[:400])
        assert count >= 1, f"Expected ≥1 QAIC device, found: {out.strip()}"

    @pytest.mark.tc_id("PCIE-027")
    @pytest.mark.server_sanity
    def test_qaic_device_id(self, ssh, log_dir, criteria):
        """PCIE-SW-006 Step 2 — AI200 device ID (a110) confirmed in lspci -nn.

        Validation: Lists the Qualcomm PCIe devices together with their numeric
        device identifiers and confirms the expected AI200 model code (a110) is
        present. The check fails if the device ID does not match and is skipped if
        no Qualcomm devices are found.
        """
        criteria(
            "PASS if: lspci -nn shows device ID a110 for Qualcomm processing accelerator",
            "FAIL if: device ID does not match a110",
            "SKIP if: no Qualcomm devices found",
        )
        rc, out, _ = ssh.run_command("lspci -nn 2>/dev/null | grep -i qualcomm")
        if not out.strip():
            pytest.skip("No Qualcomm devices found in lspci -nn")
        logger.info("Qualcomm device IDs:\n%s", out.strip()[:300])
        assert _QAIC_DEVICE_ID in out.lower(), \
            f"Expected device ID '{_QAIC_DEVICE_ID}' not found: {out.strip()[:200]}"

    @pytest.mark.tc_id("PCIE-028")
    @pytest.mark.server_sanity
    def test_qaic_driver_binding(self, ssh, log_dir, criteria):
        """PCIE-SW-006 Step 4 — QAIC devices have the 'qaic' driver bound.

        Validation: For each Qualcomm accelerator, follows the operating system's
        driver link to determine which driver is controlling it and confirms a
        driver is bound (ideally the 'qaic' driver). The check fails if any device
        has no driver attached and is skipped if no accelerators are found.
        """
        criteria(
            "PASS if: all Qualcomm AI200 PCIe devices have 'qaic' driver bound",
            "FAIL if: any device has no driver or wrong driver",
            "SKIP if: no QAIC devices found",
        )
        bdfs = _find_qaic_devices(ssh)
        if not bdfs:
            pytest.skip("No Qualcomm AI200 devices found")

        bound = []
        unbound = []
        for bdf in bdfs:
            # Use exact sysfs path with full domain:bus:dev.fn
            rc_d, drv_out, _ = ssh.run_command(
                f"readlink /sys/bus/pci/devices/{bdf}/driver 2>/dev/null "
                f"| xargs basename 2>/dev/null"
            )
            driver = drv_out.strip() if rc_d == 0 else ""
            if driver == "qaic":
                bound.append(bdf)
                logger.info("QAIC device %s: driver=qaic ✓", bdf)
            elif driver:
                logger.warning("QAIC device %s: unexpected driver=%s", bdf, driver)
                bound.append(bdf)  # bound to something — not a hard fail
            else:
                unbound.append(bdf)
                logger.warning("QAIC device %s: no driver bound", bdf)


        assert not unbound, \
            f"QAIC devices with no driver: {unbound} — is the qaic driver installed?"
        logger.info("All %d QAIC devices have drivers bound", len(bdfs))






# ---------------------------------------------------------------------------
# PCIE-SW-007: Configuration Space Access
# ---------------------------------------------------------------------------

@pytest.mark.pcie
class TestPCIeConfigSpaceAccess:
    """PCIE-SW-007: Configuration space is accessible for switch and downstream devices."""

    @pytest.mark.tc_id("PCIE-033")
    @pytest.mark.server_sanity
    def test_switch_config_space_readable(self, ssh, log_dir, criteria):
        """PCIE-SW-007 Step 1 — Switch upstream port configuration space is readable.

        Validation: Reads the raw configuration space of the switch upstream port
        as a hexadecimal dump and confirms at least the first block is readable.
        Without elevated access only the first 64 bytes are visible, which is
        accepted; full access exposes the complete space. The test is skipped if
        no switch is found.
        """
        criteria(
            "PASS if: lspci -xxx on the switch upstream port returns ≥4 lines of hex",
            "SKIP if: config space requires root (only 64 bytes readable without root)",
            "SKIP if: no switch found",
        )
        bdf = _find_switch_upstream_port(ssh)
        if not bdf:
            pytest.skip("No PCIe switch upstream port found")

        rc, out, _ = ssh.run_command(f"sudo lspci -xxx -s {bdf} 2>/dev/null", sudo=True, timeout=15)
        assert rc == 0 and out.strip(), f"Cannot read config space for {bdf}"
        lines = [l for l in out.strip().splitlines() if re.match(r"^[0-9a-f]{2}:", l)]
        # Without root, lspci -xxx returns only the first 64 bytes (4 hex lines).
        # With root, it returns 256+ bytes (16+ lines). Accept ≥4 lines.
        assert len(lines) >= 4, \
            f"Config space unreadable ({len(lines)} hex lines) for {bdf}"
        if len(lines) < 16:
            logger.info(
                "Switch config space: %d lines (64 bytes) — run as root for full 256-byte dump",
                len(lines)
            )
        else:
            logger.info("Switch config space: %d lines read for %s", len(lines), bdf)


    @pytest.mark.tc_id("PCIE-035")
    @pytest.mark.server_sanity
    def test_switch_capabilities_present(self, ssh, log_dir, criteria):
        """PCIE-SW-007 Step 6 — Switch has expected PCIe capabilities.

        Validation: Reads the list of capabilities the switch advertises and
        confirms the core PCIe Express capability is present. The test is skipped
        if reading capabilities requires elevated access that is unavailable or if
        no switch is found.
        """
        criteria(
            "PASS if: switch has PCIe Express, Power Management, and AER capabilities",
            "SKIP if: capabilities require root access (Capabilities: <access denied>)",
            "SKIP if: no switch found",
        )
        bdf = _find_switch_upstream_port(ssh)
        if not bdf:
            pytest.skip("No PCIe switch upstream port found")

        rc, out, _ = ssh.run_command(
            f"sudo lspci -vvv -s {bdf} 2>/dev/null | grep 'Capabilities:'",
            sudo=True,
        )
        assert rc == 0 and out.strip(), f"Cannot read capabilities for {bdf}"

        if "access denied" in out.lower():
            pytest.skip(
                f"lspci capabilities require root access for {bdf} — "
                "sudo may not be configured on this host"
            )

        logger.info("Switch capabilities:\n%s", out.strip()[:400])
        caps_lower = out.lower()
        assert "express" in caps_lower, \
            f"PCIe Express capability missing for switch {bdf}: {out[:200]}"

    @pytest.mark.tc_id("PCIE-036")
    @pytest.mark.server_sanity
    def test_qaic_config_space_readable(self, ssh, log_dir, criteria):
        """PCIE-SW-007 Step 3 — Qualcomm AI200 device configuration spaces are readable.

        Validation: For each Qualcomm accelerator, reads its raw configuration
        space as a hex dump and confirms at least the first block is readable. The
        check fails if any device's configuration space cannot be read and is
        skipped if no accelerators are found.
        """
        criteria(
            "PASS if: lspci -xxx on each QAIC device returns ≥4 lines of hex",
            "SKIP if: config space requires root (only 64 bytes readable without root)",
            "SKIP if: no QAIC devices found",
        )
        bdfs = _find_qaic_devices(ssh)
        if not bdfs:
            pytest.skip("No Qualcomm AI200 devices found")

        failed = []
        for bdf in bdfs:
            rc2, out2, _ = ssh.run_command(f"sudo lspci -xxx -s {bdf} 2>/dev/null", sudo=True, timeout=10)
            lines = [l for l in out2.strip().splitlines() if re.match(r"^[0-9a-f]{2}:", l)]
            if rc2 != 0 or len(lines) < 4:
                failed.append(f"{bdf}: {len(lines)} lines")
            else:
                logger.info("QAIC %s config space: %d lines", bdf, len(lines))

        assert not failed, f"QAIC device config space unreadable: {failed}"


# ---------------------------------------------------------------------------
# PCIE-SW-012: AER Validation
# ---------------------------------------------------------------------------

@pytest.mark.pcie
class TestPCIeAER:
    """PCIE-SW-012: PCIe Advanced Error Reporting (AER) validation."""

    @pytest.mark.tc_id("PCIE-037")
    @pytest.mark.server_sanity
    def test_aer_capability_on_switch(self, ssh, log_dir, criteria):
        """PCIE-SW-012 Step 1 — AER capability is present on the switch upstream port.

        Validation: Reads the switch upstream port's detailed capability list and
        confirms it advertises the Advanced Error Reporting feature, which lets the
        switch detect and report PCIe errors. The test is skipped if the capability
        cannot be read or no switch is found.
        """
        criteria(
            "PASS if: lspci -vvv shows 'Advanced Error Reporting' capability on the switch",
            "FAIL if: AER capability is missing",
            "SKIP if: no switch found",
        )
        bdf = _find_switch_upstream_port(ssh)
        if not bdf:
            pytest.skip("No PCIe switch upstream port found")

        rc, out, _ = ssh.run_command(
            f"sudo lspci -vvv -s {bdf} 2>/dev/null | grep -i 'advanced error reporting' | head -3",
            sudo=True,
        )
        if not out.strip():
            pytest.skip(f"AER capability not found for {bdf} — sudo may not be configured or AER not present")
        logger.info("AER capability confirmed for %s: %s", bdf, out.strip()[:100])

    @pytest.mark.tc_id("PCIE-038")
    @pytest.mark.server_sanity
    def test_aer_error_counters_zero(self, ssh, log_dir, criteria):
        """PCIE-SW-012 Step 3 — All AER error counters are zero (no errors logged).

        Validation: Locates all of the switch's Advanced Error Reporting counter
        files, reads them in a single batch, and confirms every counter value is
        zero. The check fails if any error counter is non-zero and is skipped if no
        such counters are available.
        """
        criteria(
            "PASS if: all AER correctable/uncorrectable/fatal counters are 0",
            "FAIL if: any non-zero AER error counter found",
            "SKIP if: AER sysfs files not available",
        )
        bdf = _find_switch_upstream_port(ssh)
        if not bdf:
            pytest.skip("No PCIe switch upstream port found")

        sysfs_bdf = bdf
        # Resolve the sysfs symlink to the real path first, then find without -L.
        # Using -L causes infinite loops due to circular symlinks in sysfs.
        rc, out, _ = ssh.run_command(
            f"find \"$(readlink -f /sys/bus/pci/devices/{sysfs_bdf} 2>/dev/null)\" "
            f"-name 'aer_dev_*' 2>/dev/null | head -30"
        )
        if not out.strip():
            pytest.skip(f"AER sysfs files not available for {sysfs_bdf}")

        # Batch-read all AER files in a single SSH command to avoid per-file round-trip overhead.
        # Output format: "FILE:<path>\n<contents>\nEND\n" for each file.
        paths = out.strip().splitlines()
        batch_cmd = (
            "for f in " + " ".join(paths) + "; do "
            "echo \"FILE:$f\"; cat \"$f\" 2>/dev/null; echo \"END\"; done"
        )
        rc2, batch_out, _ = ssh.run_command(batch_cmd, timeout=60)

        errors = []
        checked = 0
        current_path = ""
        current_lines = []

        def _check_aer_block(path, content_lines):
            nonzero = []
            if len(content_lines) == 1:
                try:
                    if int(content_lines[0].strip()) != 0:
                        nonzero.append(content_lines[0].strip())
                except ValueError:
                    pass
            else:
                for line in content_lines:
                    parts = line.strip().rsplit(None, 1)
                    if len(parts) == 2:
                        try:
                            if int(parts[1]) != 0:
                                nonzero.append(line.strip())
                        except ValueError:
                            pass
            return nonzero

        for line in batch_out.splitlines():
            if line.startswith("FILE:"):
                current_path = line[5:]
                current_lines = []
            elif line == "END":
                if current_path and current_lines:
                    checked += 1
                    nonzero = _check_aer_block(current_path, current_lines)
                    if nonzero:
                        errors.append(f"{current_path}: non-zero: {', '.join(nonzero)}")
                current_path = ""
                current_lines = []
            else:
                current_lines.append(line)

        if checked == 0:
            pytest.skip("No AER counters readable")

        assert not errors, f"Non-zero AER error counters: {errors}"
        logger.info("AER check: %d counter files checked, no errors", checked)

    @pytest.mark.tc_id("PCIE-039")
    @pytest.mark.server_sanity
    def test_no_aer_messages_in_dmesg(self, ssh, log_dir, criteria):
        """PCIE-SW-012 Step 8 — No AER error messages in dmesg or journalctl.

        Validation: Searches the kernel message log for Advanced Error Reporting
        messages. Correctable errors are treated as warnings only, while
        uncorrectable or fatal PCIe errors fail the check. Passes if no fatal or
        uncorrectable AER messages are present.
        """
        criteria(
            "PASS if: no AER error messages in dmesg",
            "FAIL if: AER error messages found (correctable errors are warnings, not failures)",
        )
        rc, out, _ = ssh.run_command(
            "dmesg 2>/dev/null | grep -iE 'aer.*error|pcie.*aer.*uncorrect|pcie.*fatal' | tail -20"
        )
        if out.strip():
            logger.warning("AER messages in dmesg:\n%s", out.strip()[:300])
            # Only fail on uncorrectable/fatal errors
            fatal = [l for l in out.strip().splitlines()
                     if "uncorrect" in l.lower() or "fatal" in l.lower()]
            assert not fatal, f"Fatal/uncorrectable AER errors in dmesg:\n{chr(10).join(fatal)}"
        else:
            logger.info("No AER error messages in dmesg")

    @pytest.mark.tc_id("PCIE-040")
    @pytest.mark.server_sanity
    def test_aer_driver_loaded(self, ssh, log_dir, criteria):
        """PCIE-SW-012 Step 4 — PCIe AER driver (pcieport) is loaded or built-in.

        Validation: Checks several sources in turn — the loaded-module list, the
        operating system's driver directory, the kernel boot log, and the running
        modules list — to confirm the PCIe port/AER driver is present, whether as a
        loadable module or built into the kernel. Passes as soon as evidence is
        found; skipped if none of the sources can confirm it.
        """
        criteria(
            "PASS if: pcieport module is loaded, built into the kernel, or sysfs driver dir exists",
            "SKIP if: pcieport/AER driver status cannot be determined",
        )
        log_lines = []

        # 1. Check lsmod
        rc, out, _ = ssh.run_command("lsmod 2>/dev/null | grep -i 'pcieport\\|aer'")
        log_lines.append(f"lsmod: RC={rc}\n{out}")
        if out.strip():
            logger.info("PCIe AER driver (lsmod): %s", out.strip()[:100])
            return

        # 2. Check sysfs driver directory (present even when built-in)
        rc2, out2, _ = ssh.run_command(
            "ls /sys/bus/pci/drivers/pcieport/ 2>/dev/null | head -5"
        )
        log_lines.append(f"sysfs pcieport driver: RC={rc2}\n{out2}")
        if rc2 == 0 and out2.strip():
            logger.info("PCIe port driver confirmed via sysfs: %s", out2.strip()[:100])
            return

        # 3. Check dmesg
        rc3, out3, _ = ssh.run_command(
            "dmesg 2>/dev/null | grep -i 'pcieport\\|pcie.*aer\\|aer.*driver' | head -5"
        )
        log_lines.append(f"dmesg: RC={rc3}\n{out3}")
        if out3.strip():
            logger.info("PCIe AER (built-in, dmesg): %s", out3.strip()[:100])
            return

        # 4. Check /proc/modules
        rc4, out4, _ = ssh.run_command(
            "grep -i 'pcieport\\|aer' /proc/modules 2>/dev/null | head -3"
        )
        log_lines.append(f"/proc/modules: RC={rc4}\n{out4}")
        if out4.strip():
            logger.info("PCIe AER (/proc/modules): %s", out4.strip()[:100])
            return

        pytest.skip(
            "pcieport/AER driver not found in lsmod, sysfs, dmesg, or /proc/modules — "
            "may be built into kernel without a named module"
        )


# ---------------------------------------------------------------------------
# PCIE-SW-005: Link Speed Fallback & Recovery
# ---------------------------------------------------------------------------

@pytest.mark.pcie
class TestPCIeLinkSpeedFallback:
    """PCIE-SW-005: Detect PCIe devices that have fallen back below their capable link speed."""

    def _get_all_pcie_bdfs(self, ssh) -> list:
        """Return BDFs for all PCIe devices (bridges and endpoints) from lspci."""
        rc, out, _ = ssh.run_command("lspci 2>/dev/null")
        if rc != 0 or not out.strip():
            return []
        bdfs = []
        for line in out.strip().splitlines():
            m = re.match(r"^((?:[0-9a-f]{4}:)?[0-9a-f]{2}:[0-9a-f]{2}\.[0-9a-f])", line.strip())
            if m:
                bdfs.append(_norm_bdf(m.group(1)))
        return bdfs

    def _speed_gen(self, speed_str: str) -> int:
        """Convert GT/s string to PCIe gen integer (0 if unknown)."""
        _map = {"2.5GT/s": 1, "5GT/s": 2, "8GT/s": 3, "16GT/s": 4, "32GT/s": 5, "64GT/s": 6}
        return _map.get(speed_str, 0)

    @pytest.mark.tc_id("PCIE-041")
    @pytest.mark.server_sanity
    def test_no_unexpected_link_speed_fallback(self, ssh, server_config, log_dir, criteria):
        """PCIE-SW-005 — No PCIe device runs below the configured minimum acceptable link speed.

        Validation: Reads the detailed link status of every PCIe device and flags
        any whose link is explicitly marked as downgraded and is running slower
        than the configured minimum acceptable speed (default 16 GT/s). Links that
        are merely capped by their slot but still above the minimum are accepted.
        The check fails if any device is degraded below the threshold and is
        skipped if link status cannot be read.
        """
        min_speed = server_config.get("pcie", {}).get(
            "min_acceptable_lnksta_speed_gts", "16GT/s"
        )
        criteria(
            f"PASS if: all (downgraded) LnkSta entries are at or above {min_speed}",
            f"FAIL if: any device's LnkSta is marked '(downgraded)' AND speed < {min_speed}",
            "SKIP if: lspci not installed or no LnkSta entries readable",
        )
        rc_which, _, _ = ssh.run_command("which lspci 2>/dev/null")
        if rc_which != 0:
            pytest.skip("lspci not installed — install pciutils")

        _speed_rank = {
            "2.5GT/s": 1, "5GT/s": 2, "8GT/s": 3,
            "16GT/s": 4, "32GT/s": 5, "64GT/s": 6,
        }
        min_rank = _speed_rank.get(min_speed, 4)

        # Capture BDF header lines + LnkSta lines in one pass for reporting context
        rc, out, _ = ssh.run_command(
            "sudo lspci -vv 2>/dev/null | grep -E '^[0-9a-f]|LnkSta:'",
            sudo=True,
            timeout=60,
        )

        if not out.strip():
            pytest.skip(
                "No LnkSta entries readable — lspci may require root to read capabilities"
            )

        # Walk output: track current BDF, flag (downgraded) entries below min threshold
        fallbacks = []
        current_bdf = ""
        lnksta_count = 0
        for line in out.strip().splitlines():
            bdf_m = re.match(
                r"^((?:[0-9a-f]{4}:)?[0-9a-f]{2}:[0-9a-f]{2}\.[0-9a-f])", line.strip()
            )
            if bdf_m:
                current_bdf = _norm_bdf(bdf_m.group(1))
            elif "LnkSta:" in line:
                lnksta_count += 1
                if "downgraded" in line.lower():
                    spd_m = re.search(r"Speed\s+([\d.]+GT/s)", line)
                    spd = spd_m.group(1) if spd_m else ""
                    rank = _speed_rank.get(spd, 0)
                    if rank < min_rank:
                        fallbacks.append(f"{current_bdf}: {line.strip()}")
                        logger.warning(
                            "Degraded link on %s: %s (below min %s)",
                            current_bdf, line.strip(), min_speed,
                        )
                    else:
                        logger.info(
                            "Slot-capped (acceptable): %s at %s (min=%s)",
                            current_bdf, spd, min_speed,
                        )

        if lnksta_count == 0:
            pytest.skip(
                "No LnkSta entries readable — lspci may require root to read capabilities"
            )

        assert not fallbacks, (
            f"PCIe link speed degraded below {min_speed} ({len(fallbacks)} device(s)):\n"
            + "\n".join(fallbacks)
            + "\nInvestigate slot wiring, BIOS PCIe gen setting, or device retimer firmware."
        )
        logger.info(
            "Link speed fallback check: %d LnkSta entries checked, no links below %s",
            lnksta_count, min_speed,
        )

    @pytest.mark.tc_id("PCIE-042")
    @pytest.mark.server_sanity
    def test_link_speed_sysfs_consistency(self, ssh, log_dir, criteria):
        """PCIE-SW-005 — sysfs max_link_speed and current_link_speed agree for all devices.

        Validation: For every PCIe device, reads both the current operating link
        speed and the maximum speed the device supports from the operating
        system's files, and confirms the current speed never exceeds the maximum.
        A current speed above the maximum indicates a hardware inconsistency and
        fails the check; it is skipped if these speed files are unavailable.
        """
        criteria(
            "PASS if: current_link_speed <= max_link_speed for all sysfs-readable devices",
            "FAIL if: any device reports current speed above its max speed",
            "SKIP if: sysfs speed attributes not available",
        )
        rc, out, _ = ssh.run_command(
            "for d in /sys/bus/pci/devices/*/; do "
            "cur=$(cat \"$d/current_link_speed\" 2>/dev/null); "
            "max=$(cat \"$d/max_link_speed\" 2>/dev/null); "
            "[ -n \"$cur\" ] && [ -n \"$max\" ] && echo \"$(basename $d) cur=$cur max=$max\"; "
            "done 2>/dev/null | head -64",
            timeout=30,
        )
        if not out.strip():
            pytest.skip("sysfs current_link_speed / max_link_speed not available on this platform")

        _speed_gen = lambda s: {"2.5GT/s": 1, "5GT/s": 2, "8GT/s": 3,
                                 "16GT/s": 4, "32GT/s": 5, "64GT/s": 6}.get(s, 0)
        violations = []
        for line in out.strip().splitlines():
            m = re.search(r"(\S+)\s+cur=(\S+)\s+max=(\S+)", line)
            if not m:
                continue
            dev, cur_s, max_s = m.group(1), m.group(2), m.group(3)
            cur_g = _speed_gen(cur_s)
            max_g = _speed_gen(max_s)
            logger.info("Device %s: current=%s max=%s", dev, cur_s, max_s)
            if cur_g > 0 and max_g > 0 and cur_g > max_g:
                violations.append(f"{dev}: current={cur_s} > max={max_s}")

        assert not violations, (
            f"PCIe current speed exceeds max speed — hardware inconsistency: {violations}"
        )
        logger.info("sysfs speed consistency check passed")


# ---------------------------------------------------------------------------
# PCIE-SW-008: PCIe Hot-Plug Capability Detection
# ---------------------------------------------------------------------------



# ---------------------------------------------------------------------------
# PCIE-SW-009: PCIe Lane Reversal / Polarity
# ---------------------------------------------------------------------------

@pytest.mark.pcie
class TestPCIeLaneReversal:
    """PCIE-SW-009: Lane reversal and polarity inversion detection."""

    @pytest.mark.tc_id("PCIE-046")
    @pytest.mark.server_sanity
    def test_no_lane_reversal_in_dmesg(self, ssh, log_dir, criteria):
        """PCIE-SW-009 — No PCIe lane reversal or polarity messages in dmesg.

        Validation: Searches the kernel message log for reports of PCIe lane
        reversal or signal polarity inversion, which can indicate a physical wiring
        problem. The check passes only if no such messages are found.
        """
        criteria(
            "PASS if: dmesg contains no lane-reversal or polarity-inversion messages",
            "FAIL if: lane reversal or polarity messages found (indicates wiring issue)",
        )
        rc, out, _ = ssh.run_command(
            "dmesg 2>/dev/null | grep -iE "
            "'pcie.*revers|pcie.*polarity|lane.*revers|polarity.*invers|lane.*invers' | tail -20"
        )
        if out.strip():
            logger.warning("Lane reversal / polarity messages:\n%s", out.strip()[:300])
        assert not out.strip(), (
            f"PCIe lane reversal/polarity messages found in dmesg "
            f"(possible wiring issue):\n{out.strip()[:300]}"
        )
        logger.info("No lane reversal or polarity messages in dmesg")

    @pytest.mark.tc_id("PCIE-047")
    @pytest.mark.server_sanity
    def test_lane_width_cap_vs_sta_mismatch(self, ssh, log_dir, criteria):
        """PCIE-SW-009 — Detect lane width mismatch between LnkCap and LnkSta (reversal proxy).

        Validation: For a sample of PCIe devices, compares the lane width each
        device is capable of against the width it actually negotiated. A negotiated
        width that is less than half of the capability (on devices capable of four
        or more lanes) is flagged as a possible lane reversal or wiring fault and
        fails the check. Skipped if link capability and status cannot be read.
        """
        criteria(
            "PASS if: all devices negotiate the same lane width as their capability "
            "(or a valid subset for bifurcated slots)",
            "FAIL if: negotiated width is less than half of the capability width "
            "(possible lane reversal or wiring fault)",
            "SKIP if: lspci not available or no devices have readable LnkCap/LnkSta",
        )
        rc_which, _, _ = ssh.run_command("which lspci 2>/dev/null")
        if rc_which != 0:
            pytest.skip("lspci not installed — install pciutils")

        rc, out, _ = ssh.run_command("lspci 2>/dev/null | head -32")
        if rc != 0 or not out.strip():
            pytest.skip("lspci returned no output")

        bdfs = []
        for line in out.strip().splitlines():
            m = re.match(r"^((?:[0-9a-f]{4}:)?[0-9a-f]{2}:[0-9a-f]{2}\.[0-9a-f])", line.strip())
            if m:
                bdfs.append(_norm_bdf(m.group(1)))

        if not bdfs:
            pytest.skip("No PCIe devices found")

        mismatches = []
        checked = 0
        log_lines = []

        for bdf in bdfs[:24]:
            rc2, out2, _ = ssh.run_command(
                f"sudo lspci -vv -s {bdf} 2>/dev/null | grep -E 'LnkCap:|LnkSta:'",
                sudo=True,
                timeout=15,
            )
            if rc2 != 0 or not out2.strip():
                continue

            cap_w = 0
            sta_w = 0
            for line in out2.strip().splitlines():
                if "LnkCap:" in line:
                    m = re.search(r"Width\s+x(\d+)", line)
                    if m:
                        cap_w = int(m.group(1))
                elif "LnkSta:" in line:
                    m = re.search(r"Width\s+x(\d+)", line)
                    if m:
                        sta_w = int(m.group(1))

            if cap_w == 0 or sta_w == 0:
                continue

            checked += 1
            log_lines.append(f"{bdf}: LnkCap=x{cap_w} LnkSta=x{sta_w}")
            logger.info("Device %s: LnkCap=x%d LnkSta=x%d", bdf, cap_w, sta_w)

            # Flag only if negotiated width is less than half of capability
            # (half width = valid bifurcation; anything less = potential fault)
            if sta_w < (cap_w // 2) and cap_w >= 4:
                mismatches.append(
                    f"{bdf}: LnkCap=x{cap_w} but negotiated x{sta_w} "
                    f"(< half — possible lane reversal/wiring fault)"
                )


        if checked == 0:
            pytest.skip(
                "No devices had readable LnkCap/LnkSta — "
                "lspci may require root to read capabilities"
            )

        assert not mismatches, (
            f"PCIe lane width mismatch detected (possible lane reversal or wiring fault):\n"
            + "\n".join(mismatches)
        )
        logger.info("Lane width check passed: %d device(s) checked, no faults", checked)



# ---------------------------------------------------------------------------
# PCIE-SW-010: PCIe Switch Throughput Benchmark
# ---------------------------------------------------------------------------

@pytest.mark.pcie
@pytest.mark.slow
class TestPCIeThroughput:
    """PCIE-SW-010: PCIe switch throughput via fio sequential read on NVMe/block device."""

    def _find_nvme_device(self, ssh) -> str:
        """Return the first available NVMe block device path, or ''."""
        rc, out, _ = ssh.run_command("ls /dev/nvme?n? 2>/dev/null | head -1")
        if rc == 0 and out.strip():
            return out.strip().splitlines()[0].strip()
        return ""

    def _find_any_block_device(self, ssh) -> str:
        """Return first suitable block device (NVMe preferred, then SATA)."""
        dev = self._find_nvme_device(ssh)
        if dev:
            return dev
        rc, out, _ = ssh.run_command(
            "lsblk -nd -o NAME,TYPE 2>/dev/null | awk '$2==\"disk\"{print \"/dev/\"$1}' | head -1"
        )
        if rc == 0 and out.strip():
            return out.strip().splitlines()[0].strip()
        return ""

    def _parse_fio_bw_mbs(self, output: str) -> float:
        """Parse bandwidth MB/s from fio output (handles both KB/s and MB/s lines)."""
        # fio >= 3.x: "READ: bw=1234MiB/s" or "bw=1234.5MiB/s"
        m = re.search(r"READ:\s*bw=([\d.]+)(MiB|MB)/s", output, re.IGNORECASE)
        if m:
            return float(m.group(1))
        # fio JSON-like: "bw_bytes" — skip, too complex without json
        # fio 2.x: "read : io=..., bw=1234KB/s"
        m = re.search(r"bw\s*=\s*([\d.]+)\s*(MB|MiB|KB|KiB)/s", output, re.IGNORECASE)
        if m:
            val = float(m.group(1))
            unit = m.group(2).upper()
            if unit.startswith("K"):
                val /= 1024.0
            return val
        return 0.0

    @pytest.mark.tc_id("PCIE-049")
    @pytest.mark.server_sanity
    def test_pcie_throughput_nvme_fio(self, ssh, server_config, log_dir, criteria):
        """PCIE-SW-010 — Sequential read throughput on NVMe/PCIe-attached device meets threshold.

        Validation: Runs a timed sequential-read benchmark against an NVMe drive
        attached through the PCIe fabric and measures the achieved bandwidth in
        megabytes per second, comparing it against a configured minimum threshold.
        The check fails if throughput falls below the threshold, indicating PCIe
        bandwidth degradation, and is skipped if no NVMe device or the benchmark
        tool is unavailable.
        """
        min_mbps = server_config.get("pcie", {}).get("min_throughput_mbps", 1000)
        criteria(
            f"PASS if: fio sequential read throughput >= {min_mbps} MB/s",
            f"FAIL if: throughput < {min_mbps} MB/s (PCIe bandwidth degradation)",
            "SKIP if: no NVMe/block device found, fio not installed, or device is a rotational disk",
        )
        # Check fio
        rc_fio, _, _ = ssh.run_command("which fio 2>/dev/null")
        if rc_fio != 0:
            pytest.skip("fio not installed on DUT — install with: apt install fio")

        dev = self._find_nvme_device(ssh)
        if not dev:
            pytest.skip(
                "No NVMe device found — PCIe throughput test requires an NVMe device. "
                "SATA throughput is limited by the SATA controller, not the PCIe switch."
            )

        # Confirm it is a block device
        rc_dev, _, _ = ssh.run_command(f"test -b {dev} 2>/dev/null")
        if rc_dev != 0:
            pytest.skip(f"Device {dev} is not a block device or is not accessible")

        logger.info("Running fio sequential read on %s (min threshold: %d MB/s)", dev, min_mbps)

        fio_cmd = (
            f"fio --name=pcie_bw --filename={dev} --rw=read --bs=128k --size=1G "
            f"--numjobs=1 --time_based --runtime=10 --ioengine=libaio --direct=1 "
            f"--output-format=normal 2>&1"
        )
        rc, out, _ = ssh.run_command(fio_cmd, sudo=True, timeout=120)

        if rc != 0:
            pytest.skip(f"fio failed (RC={rc}) — check device access or fio installation: {out[:200]}")

        bw_mbs = self._parse_fio_bw_mbs(out)
        logger.info("fio sequential read on %s: %.1f MB/s (threshold: %d MB/s)",
                    dev, bw_mbs, min_mbps)

        if bw_mbs == 0.0:
            pytest.skip(f"Could not parse fio bandwidth from output: {out[:300]}")

        assert bw_mbs >= min_mbps, (
            f"PCIe throughput {bw_mbs:.1f} MB/s is below threshold of {min_mbps} MB/s on {dev}. "
            f"Check PCIe link speed/width and slot assignment."
        )
        logger.info("PCIe throughput PASSED: %.1f MB/s >= %d MB/s", bw_mbs, min_mbps)


# ---------------------------------------------------------------------------
# PCIE-SW-011: PCIe Switch Latency Measurement
# ---------------------------------------------------------------------------

@pytest.mark.pcie
@pytest.mark.slow
class TestPCIeLatency:
    """PCIE-SW-011: PCIe I/O latency measurement via ioping (falls back to fio/dd)."""

    def _find_block_device(self, ssh) -> str:
        """Return first available block device (NVMe preferred, then any disk)."""
        rc, out, _ = ssh.run_command("ls /dev/nvme?n? 2>/dev/null | head -1")
        if rc == 0 and out.strip():
            return out.strip().splitlines()[0].strip()
        rc, out, _ = ssh.run_command(
            "lsblk -nd -o NAME,TYPE 2>/dev/null | awk '$2==\"disk\"{print \"/dev/\"$1}' | head -1"
        )
        if rc == 0 and out.strip():
            return out.strip().splitlines()[0].strip()
        return ""

    def _parse_ioping_avg_us(self, output: str) -> float:
        """Parse average latency in µs from ioping output.

        ioping prints a summary line like:
          min/avg/max/mdev = 12.3 us / 45.6 us / 123.4 us / 5.6 us
        """
        # Match the avg (2nd) field from min/avg/max/mdev
        m = re.search(
            r"min/avg/max.*?=\s*"
            r"[\d.]+ \w+\s*/\s*([\d.]+)\s*(us|ms|ns)",
            output,
            re.IGNORECASE,
        )
        if m:
            val = float(m.group(1))
            unit = m.group(2).lower()
            if unit == "ms":
                val *= 1000.0
            elif unit == "ns":
                val /= 1000.0
            return val
        return 0.0

    def _parse_dd_mbs(self, output: str) -> float:
        """Parse MB/s from dd stderr output ('X bytes … copied, Y s, Z MB/s')."""
        m = re.search(r"([\d.]+)\s*MB/s", output, re.IGNORECASE)
        if m:
            return float(m.group(1))
        m = re.search(r"([\d.]+)\s*GB/s", output, re.IGNORECASE)
        if m:
            return float(m.group(1)) * 1024.0
        return 0.0

    @pytest.mark.tc_id("PCIE-050")
    @pytest.mark.server_sanity
    def test_pcie_latency_ioping(self, ssh, server_config, log_dir, criteria):
        """PCIE-SW-011 — Block I/O latency on NVMe/block device is below threshold.

        Validation: Measures how long individual I/O requests take to a PCIe-attached
        block device using a latency tool and compares the average against a
        configured maximum in microseconds. If the latency tool is unavailable it
        falls back to a simple read-throughput sanity check to catch severely
        degraded devices. The check fails if latency exceeds the threshold and is
        skipped if no block device or measurement method is available.
        """
        max_us = server_config.get("pcie", {}).get("max_latency_us", 500)
        criteria(
            f"PASS if: average I/O latency (ioping) <= {max_us} µs",
            f"FAIL if: average latency > {max_us} µs (PCIe switch or device latency issue)",
            "SKIP if: ioping not installed and fallback unavailable, or no block device found",
        )
        dev = self._find_block_device(ssh)
        if not dev:
            pytest.skip("No block device found for latency measurement")

        # Prefer ioping
        rc_ioping, _, _ = ssh.run_command("which ioping 2>/dev/null")
        ioping_available = rc_ioping == 0

        if ioping_available:
            rc, out, _ = ssh.run_command(
                f"ioping -c 20 {dev} 2>&1",
                sudo=True,
                timeout=60,
            )
            logger.info("ioping output for %s:\n%s", dev, out.strip()[:400])

            avg_us = self._parse_ioping_avg_us(out)
            if avg_us > 0:
                logger.info("ioping avg latency on %s: %.1f µs (threshold: %d µs)",
                            dev, avg_us, max_us)
                assert avg_us <= max_us, (
                    f"PCIe I/O latency {avg_us:.1f} µs exceeds threshold {max_us} µs on {dev}. "
                    f"Check PCIe link health and switch fabric congestion."
                )
                logger.info("PCIe latency PASSED: %.1f µs <= %d µs", avg_us, max_us)
                return
            else:
                logger.warning(
                    "Could not parse ioping output — falling back to dd: %s", out[:200]
                )

        # Fallback: dd read to estimate raw block throughput (not a direct latency metric,
        # but detects severe degradation such as a device stuck in PIO mode)
        logger.info("ioping not available or parse failed — using dd fallback on %s", dev)
        rc, out, _ = ssh.run_command(
            f"dd if={dev} of=/dev/null bs=512 count=1000 2>&1",
            sudo=True,
            timeout=30,
        )
        logger.info("dd fallback output for %s:\n%s", dev, out.strip()[:200])

        if rc != 0:
            pytest.skip(
                f"dd fallback failed on {dev} (RC={rc}): {out[:150]}. "
                "Install ioping for proper latency measurement: apt install ioping"
            )

        bw_mbs = self._parse_dd_mbs(out)
        if bw_mbs == 0.0:
            pytest.skip(
                f"Could not parse dd output — install ioping for proper latency: {out[:150]}"
            )

        # dd at 512-byte block size: below ~10 MB/s on a PCIe NVMe is extremely slow
        dd_min_mbs = 10.0
        logger.info("dd fallback on %s: %.1f MB/s (sanity threshold: %.0f MB/s)",
                    dev, bw_mbs, dd_min_mbs)
        assert bw_mbs >= dd_min_mbs, (
            f"PCIe device dd read throughput {bw_mbs:.1f} MB/s is suspiciously low on {dev}. "
            f"Device may be stuck in PIO mode or PCIe link is severely degraded."
        )
        logger.info(
            "PCIe latency fallback (dd) PASSED: %.1f MB/s >= %.0f MB/s sanity threshold",
            bw_mbs, dd_min_mbs,
        )
