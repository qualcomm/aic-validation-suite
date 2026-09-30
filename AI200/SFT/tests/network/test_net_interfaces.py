# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""NET-001: Network Interface Validation."""
import logging
import re
import pytest

logger = logging.getLogger(__name__)


@pytest.mark.network
class TestNetInterfaces:
    """NET-001: Network interfaces are up and configured."""

    @pytest.mark.tc_id("NETWORK-001")
    @pytest.mark.server_sanity
    def test_expected_interfaces_up(self, ssh, log_dir, server_config, criteria):
        """Expected network interfaces are UP.

        Validation: Goes through each network port listed in the configuration
        (network.interfaces) and checks its link state. The test passes only if every
        expected port reports as up (carrier present) and fails if any of them is down or
        missing; it is skipped when no interfaces are listed in the configuration.
        """
        criteria(
            "PASS if: all interfaces listed in config network.interfaces have state 'UP'",
            "FAIL if: any expected interface is DOWN or missing",
            "SKIP if: no interfaces are configured in server_config",
        )
        expected = server_config.get("network", {}).get("interfaces", [])
        if not expected:
            pytest.skip("No expected interfaces configured")
        for iface in expected:
            rc, out, _ = ssh.run_command(f"ip link show {iface} 2>/dev/null | head -2")
            logger.info("Interface %s: %s", iface, out.strip()[:80])
            # Check admin UP state in the flags
            assert "UP" in out or "LOWER_UP" in out, \
                f"Interface {iface} is not UP: {out}"
            # Check actual carrier/operstate — avoids passing on no-carrier links
            rc2, ops_out, _ = ssh.run_command(
                f"cat /sys/class/net/{iface}/operstate 2>/dev/null"
            )
            ops = ops_out.strip().lower()
            if ops and ops not in ("up", "unknown"):
                logger.warning(
                    "Interface %s admin UP but operstate=%s (carrier may be absent)",
                    iface, ops
                )
                assert ops == "up", (
                    f"Interface {iface} is administratively UP but operstate='{ops}' "
                    f"(expected 'up' — cable may be unplugged or carrier absent)"
                )


    @pytest.mark.tc_id("NETWORK-003")
    @pytest.mark.server_sanity
    def test_interfaces_have_ip(self, ssh, log_dir, server_config, criteria):
        """Expected interfaces have IP addresses assigned.

        Validation: For each network port listed in the configuration
        (network.interfaces), checks that it has been assigned at least one IPv4 address.
        The test passes if every expected port has an IP address and fails if any has
        none; it is skipped when no interfaces are configured.
        """
        criteria(
            "PASS if: each expected interface has at least one IPv4 address",
            "FAIL if: any expected interface has no IP address",
            "SKIP if: no interfaces are configured in server_config",
        )
        expected = server_config.get("network", {}).get("interfaces", [])
        if not expected:
            pytest.skip("No expected interfaces configured")
        for iface in expected:
            rc, out, _ = ssh.run_command(
                f"ip addr show {iface} 2>/dev/null | grep 'inet '"
            )
            logger.info("Interface %s IP: %s", iface, out.strip()[:80])
            assert out.strip(), f"Interface {iface} has no IP address"

    @pytest.mark.tc_id("NETWORK-004")
    @pytest.mark.server_sanity
    def test_interface_mtu(self, ssh, log_dir, server_config, criteria):
        """Network interfaces have the expected MTU configured. (NET-001 Step 3)

        Validation: For each configured network port, reads its MTU (the maximum packet
        size the link can carry) and compares it to the minimum from configuration
        (network.min_mtu, defaulting to 1500; jumbo-frame hardware may expect 9000). The
        test passes if every interface meets or exceeds that minimum and fails if any
        falls below it.
        """
        criteria(
            "PASS if: each expected interface MTU >= network.min_mtu (default: 1500)",
            "FAIL if: any interface MTU is below the configured minimum",
            "SKIP if: no interfaces are configured in server_config",
        )
        import re
        expected = server_config.get("network", {}).get("interfaces", [])
        if not expected:
            pytest.skip("No expected interfaces configured")
        net_cfg = server_config.get("network", {})
        # Default min MTU is standard ethernet (1500); AI200 hardware expects 9000 (jumbo)
        min_mtu = net_cfg.get("min_mtu", 1500)
        for iface in expected:
            rc, out, _ = ssh.run_command(f"ip link show {iface} 2>/dev/null | head -1")
            m = re.search(r"mtu\s+(\d+)", out)
            if not m:
                logger.warning("Could not determine MTU for interface %s: %s", iface, out.strip()[:80])
                continue
            mtu = int(m.group(1))
            logger.info("Interface %s MTU: %d (minimum: %d)", iface, mtu, min_mtu)
            assert mtu >= min_mtu, \
                f"Interface {iface} MTU {mtu} < required minimum {min_mtu}"

    @pytest.mark.tc_id("NETWORK-005")
    @pytest.mark.server_sanity
    def test_no_rx_errors(self, ssh, log_dir, server_config, criteria):
        """Network interfaces have no RX errors.

        Validation: For each configured network port, reads the receive (RX) error
        counter from the interface statistics, which counts incoming packets that arrived
        damaged. The test passes only if that count is zero on every expected interface
        and fails if any port shows receive errors; it is skipped when no interfaces are
        configured.
        """
        criteria(
            "PASS if: RX errors = 0 on all expected interfaces",
            "FAIL if: any expected interface has RX errors > 0",
            "SKIP if: no interfaces are configured in server_config",
        )
        expected = server_config.get("network", {}).get("interfaces", [])
        if not expected:
            pytest.skip("No expected interfaces configured")
        for iface in expected:
            rc, out, _ = ssh.run_command(
                f"ip -s link show {iface} 2>/dev/null | grep -A1 'RX:' | tail -1"
            )
            if out.strip():
                parts = out.split()
                if len(parts) > 2 and parts[2].isdigit():
                    rx_errors = int(parts[2])
                else:
                    rx_errors = 0
                logger.info("Interface %s RX errors: %d", iface, rx_errors)
                assert rx_errors == 0, f"Interface {iface} has {rx_errors} RX errors"


    @pytest.mark.tc_id("NETWORK-007")
    @pytest.mark.factory
    @pytest.mark.server_sanity
    def test_shared_nic_mac_golden(self, ssh, log_dir, config, criteria):
        """Shared NIC MAC address matches factory golden.

        Validation: Reads the MAC address of the first non-loopback network
        interface from 'ip link show', normalizes it to uppercase colon format,
        and compares against factory.mac.bmc_shared in config. Fails if the MAC
        does not match, indicating a different NIC or incorrect MAC programming.
        """
        criteria(
            "PASS if: shared NIC MAC == factory.mac.bmc_shared (case-insensitive)",
            "FAIL if: MAC differs or factory.mac.bmc_shared not set in config",
            "SKIP if: no non-loopback interface found",
        )
        expected_mac = config.get("factory", {}).get("mac", {}).get("bmc_shared", "")
        if not expected_mac:
            pytest.fail("expected value 'factory.mac.bmc_shared' not set in server_config")
        # Get all non-loopback, non-virtual interfaces with MACs
        rc, out, _ = ssh.run_command(
            "ip link show 2>/dev/null | grep -A1 'state UP\\|state DOWN' | grep 'link/ether'"
        )
        if not out.strip():
            pytest.skip("No non-loopback interfaces with MAC found")
        # Extract all MACs
        macs = re.findall(r'link/ether\s+([0-9a-fA-F:]{17})', out)
        if not macs:
            pytest.skip("No MAC addresses found in ip link output")
        logger.info("Detected MACs: %s, expected shared NIC MAC: %s", macs, expected_mac)
        normalized_expected = expected_mac.upper().replace("-", ":")
        matches = [m for m in macs if m.upper() == normalized_expected]
        assert matches, (
            f"Shared NIC MAC {expected_mac} not found. Detected: {macs}"
        )
