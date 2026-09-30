# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""FRU-001: BMC FRU Data Validation (Field and Serial Number Checks)."""
import logging
import re
import pytest
from framework.utils import ipmitool_cmd, redact_password, parse_ipmitool_fru

logger = logging.getLogger(__name__)


@pytest.mark.bmc
@pytest.mark.factory
class TestBMCFRU:
    """FRU-001: BMC FRU fields are populated and match golden values."""

    @pytest.mark.tc_id("BMC-006")
    @pytest.mark.server_sanity
    def test_fru_fields_present(self, ssh, config, log_dir, criteria):
        """FRU Board/Product fields are non-empty.

        Validation: Reads the FRU inventory via 'ipmitool fru print', parses
        Board Manufacturer, Board Part Number, Board Serial Number, Product
        Manufacturer, and Product Part Number fields, and asserts each field
        is non-empty. Confirms the FRU EEPROM has been programmed.
        """
        criteria(
            "PASS if: all key FRU fields (Board Mfg, Board Part Number, Board Serial, "
            "Product Mfg, Product Part Number) are present and non-empty",
            "FAIL if: any required FRU field is empty or missing",
            "SKIP if: BMC is not accessible via IPMI",
        )
        cmd = ipmitool_cmd(config, "fru print")
        rc, out, _ = ssh.run_command(cmd, timeout=30)
        # Only skip on actual LAN connectivity failure; per-area "Error" lines in fru print
        # output are benign noise for unpopulated FRU IDs and must not mask a blank EEPROM.
        if "Unable to establish" in out or (rc != 0 and not out.strip()):
            pytest.skip(f"BMC not accessible for FRU read: {out[:100]}")
        logger.info("FRU output (first 400 chars):\n%s", out[:400])
        fru = parse_ipmitool_fru(out)
        required_keys = [
            "Board Mfg", "Board Part Number", "Board Serial",
            "Product Manufacturer", "Product Part Number",
        ]
        missing = []
        for key in required_keys:
            val = fru.get(key, "") or fru.get(key + " ", "")
            if not val:
                # Try partial match — ipmitool fru uses slightly varied key names
                matched = next((v for k, v in fru.items() if key.lower() in k.lower()), "")
                val = matched
            if not val:
                missing.append(key)
            else:
                logger.info("  %s: %s", key, val)
        assert not missing, f"FRU fields missing or empty: {missing}"

    @pytest.mark.tc_id("BMC-008")
    @pytest.mark.factory
    @pytest.mark.server_sanity
    def test_bmc_mac_golden(self, ssh, config, log_dir, criteria):
        """BMC dedicated port MAC address matches factory golden.

        Validation: Reads the BMC LAN configuration via 'ipmitool lan print <ch>'
        where the channel number comes from bmc.lan_channel in config (default 1).
        Extracts the MAC address from the 'MAC Address' field and compares it
        against factory.mac.bmc_dedicated in config.

        Note: Channel 1 may be the dedicated or shared BMC NIC depending on the
        platform. Confirm with 'ipmitool lan print 1' and 'ipmitool lan print 2'
        and set bmc.lan_channel to the channel that shows the dedicated-port MAC.
        """
        criteria(
            "PASS if: BMC dedicated MAC == factory.mac.bmc_dedicated (case-insensitive)",
            "FAIL if: MAC differs or factory.mac.bmc_dedicated not set",
            "SKIP if: BMC not accessible",
        )
        expected_mac = config.get("factory", {}).get("mac", {}).get("bmc_dedicated", "")
        if not expected_mac:
            pytest.fail("expected value 'factory.mac.bmc_dedicated' not set in server_config")
        # Allow the channel to be configured; default to channel 1 (common for dedicated-port BMC)
        lan_channel = config.get("bmc", {}).get("lan_channel", 1)
        cmd = ipmitool_cmd(config, f"lan print {lan_channel}")
        rc, out, _ = ssh.run_command(cmd, timeout=30)
        if rc != 0 or "Unable to establish" in out:
            pytest.skip("BMC not accessible for lan print")
        m = re.search(r'MAC Address\s*:\s*([0-9a-fA-F:]{17})', out)
        if not m:
            pytest.fail(f"MAC Address not found in ipmitool lan print output:\n{out[:200]}")
        actual_mac = m.group(1)
        logger.info("BMC MAC (channel %d): %s (expected: %s)", lan_channel, actual_mac, expected_mac)
        normalized_expected = expected_mac.upper().replace("-", ":").replace(" ", "")
        assert actual_mac.upper() == normalized_expected, (
            f"BMC dedicated MAC mismatch: expected {expected_mac}, got {actual_mac}. "
            f"If channel {lan_channel} is the shared NIC, set bmc.lan_channel to the "
            "dedicated port channel number."
        )
