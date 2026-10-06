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
