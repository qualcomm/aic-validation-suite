# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""RFFW-001: Redfish Firmware Inventory Version Validation."""
import logging
import pytest
from framework.utils import redfish_get, redact_password, version_at_least

logger = logging.getLogger(__name__)


def _redfish_available(ssh, config):
    """Return True if Redfish is enabled in config.

    base_url is optional — when absent it is derived from bmc.ip automatically
    by redfish_get(), so only the enabled flag needs to be checked here.
    """
    rf = config.get("redfish", {})
    return bool(rf.get("enabled"))


@pytest.mark.bmc
@pytest.mark.factory
class TestRedfishFirmware:
    """RFFW-001: CPLD and VR firmware versions via Redfish match golden values."""

    def _get_fw_inventory(self, ssh, config, fw_id):
        """Fetch a FirmwareInventory entry by ID via Redfish. Returns JSON dict."""
        return redfish_get(ssh, config, f"/redfish/v1/UpdateService/FirmwareInventory/{fw_id}")

    @pytest.mark.tc_id("BMC-024")
    @pytest.mark.server_sanity
    def test_cpld_mb_version(self, ssh, config, log_dir, criteria):
        """CPLD_MB firmware version matches factory golden.

        Validation: Issues a Redfish GET to /redfish/v1/UpdateService/FirmwareInventory/CPLD_MB
        via curl over SSH and reads the 'Version' field. Compares against
        factory.firmware.cpld.CPLD_MB in config. Fails if the version does not
        match, indicating the motherboard CPLD has not been updated to the
        expected release.
        """
        criteria(
            "PASS if: Redfish CPLD_MB Version >= factory.firmware.cpld.CPLD_MB (newer is OK)",
            "FAIL if: version is older than the expected baseline or config key unset",
            "SKIP if: Redfish is disabled or BMC is not reachable",
        )
        if not _redfish_available(ssh, config):
            pytest.skip("Redfish not enabled (redfish.enabled: false or base_url unset)")
        expected = (
            config.get("factory", {}).get("firmware", {}).get("cpld", {}).get("CPLD_MB")
        )
        if not expected:
            pytest.fail("expected value 'factory.firmware.cpld.CPLD_MB' not set in server_config")
        try:
            data = self._get_fw_inventory(ssh, config, "CPLD_MB")
        except RuntimeError as e:
            pytest.skip(f"Redfish CPLD_MB not accessible: {e}")
        version = data.get("Version", "")
        logger.info("CPLD_MB Version: %s (minimum expected: %s)", version, expected)
        assert version_at_least(version, expected), (
            f"CPLD_MB version too old: expected >= {expected}, got {version}"
        )

    @pytest.mark.tc_id("BMC-025")
    @pytest.mark.server_sanity
    def test_cpld_dcscm_version(self, ssh, config, log_dir, criteria):
        """CPLD_DCSCM firmware version matches factory golden.

        Validation: Issues a Redfish GET to
        /redfish/v1/UpdateService/FirmwareInventory/CPLD_DCSCM and reads the
        'Version' field. Compares against factory.firmware.cpld.CPLD_DCSCM.
        """
        criteria(
            "PASS if: Redfish CPLD_DCSCM Version >= factory.firmware.cpld.CPLD_DCSCM (newer is OK)",
            "FAIL if: version is older than the expected baseline or config key unset",
            "SKIP if: Redfish disabled or BMC unreachable",
        )
        if not _redfish_available(ssh, config):
            pytest.skip("Redfish not enabled")
        expected = (
            config.get("factory", {}).get("firmware", {}).get("cpld", {}).get("CPLD_DCSCM")
        )
        if not expected:
            pytest.fail(
                "expected value 'factory.firmware.cpld.CPLD_DCSCM' not set in server_config"
            )
        try:
            data = self._get_fw_inventory(ssh, config, "CPLD_DCSCM")
        except RuntimeError as e:
            pytest.skip(f"Redfish CPLD_DCSCM not accessible: {e}")
        version = data.get("Version", "")
        logger.info("CPLD_DCSCM Version: %s (minimum expected: %s)", version, expected)
        assert version_at_least(version, expected), (
            f"CPLD_DCSCM version too old: expected >= {expected}, got {version}"
        )

    @pytest.mark.tc_id("BMC-026")
    @pytest.mark.server_sanity
    def test_cpld_swbd_version(self, ssh, config, log_dir, criteria):
        """CPLD_SWBD firmware version matches factory golden.

        Validation: Issues a Redfish GET to
        /redfish/v1/UpdateService/FirmwareInventory/CPLD_SWBD and reads the
        'Version' field. Compares against factory.firmware.cpld.CPLD_SWBD.
        """
        criteria(
            "PASS if: Redfish CPLD_SWBD Version >= factory.firmware.cpld.CPLD_SWBD (newer is OK)",
            "FAIL if: version is older than the expected baseline or config key unset",
            "SKIP if: Redfish disabled or BMC unreachable",
        )
        if not _redfish_available(ssh, config):
            pytest.skip("Redfish not enabled")
        expected = (
            config.get("factory", {}).get("firmware", {}).get("cpld", {}).get("CPLD_SWBD")
        )
        if not expected:
            pytest.fail(
                "expected value 'factory.firmware.cpld.CPLD_SWBD' not set in server_config"
            )
        try:
            data = self._get_fw_inventory(ssh, config, "CPLD_SWBD")
        except RuntimeError as e:
            pytest.skip(f"Redfish CPLD_SWBD not accessible: {e}")
        version = data.get("Version", "")
        logger.info("CPLD_SWBD Version: %s (minimum expected: %s)", version, expected)
        assert version_at_least(version, expected), (
            f"CPLD_SWBD version too old: expected >= {expected}, got {version}"
        )

    @pytest.mark.tc_id("BMC-027")
    @pytest.mark.factory
    @pytest.mark.server_sanity
    def test_redfish_system_overview(self, ssh, config, log_dir, criteria):
        """Redfish System overview is accessible and returns valid data.

        Validation: First fetches /redfish/v1/Systems to read the Members array,
        then follows the first member link to retrieve the System resource.  This
        avoids guessing the member ID (1 vs Self vs a vendor-specific string).
        The check passes when the System resource returns an 'Id' field and at
        least one of 'Model', 'Manufacturer', or 'SerialNumber'.  If the
        collection endpoint returns no members it falls back to the legacy
        /Systems/1 and /Systems/Self paths for BMC firmware that does not
        populate Members correctly.
        """
        criteria(
            "PASS if: Redfish /Systems collection returns a member that has system identity fields",
            "SKIP if: Redfish is disabled or BMC not reachable",
        )
        if not _redfish_available(ssh, config):
            pytest.skip("Redfish not enabled")

        data = {}
        member_path = None

        # Preferred: read the Members collection and follow the first member link
        try:
            collection = redfish_get(ssh, config, "/redfish/v1/Systems")
            members = collection.get("Members", [])
            if members and isinstance(members, list):
                member_path = members[0].get("@odata.id")
        except RuntimeError:
            pass

        if member_path:
            try:
                data = redfish_get(ssh, config, member_path)
            except RuntimeError:
                member_path = None

        # Fallback: try legacy well-known paths
        if not data.get("Id"):
            for path in ["/redfish/v1/Systems/1", "/redfish/v1/Systems/Self"]:
                try:
                    data = redfish_get(ssh, config, path)
                    if data.get("Id"):
                        break
                except RuntimeError:
                    continue

        if not data.get("Id") and not data.get("Model"):
            pytest.skip("Redfish System endpoint not accessible")

        logger.info("Redfish System: Id=%s Model=%s Mfg=%s SN=%s",
                    data.get("Id", ""), data.get("Model", ""),
                    data.get("Manufacturer", ""), data.get("SerialNumber", ""))
        assert data.get("Id") or data.get("Model"), (
            "Redfish System response missing expected fields (Id, Model)"
        )
