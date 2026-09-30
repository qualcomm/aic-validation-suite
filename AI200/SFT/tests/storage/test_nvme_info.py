# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""STORAGE-001: Storage Device Detection and Health."""
import logging
import re
from collections import Counter
import pytest
from framework.utils import parse_nvme_list_json, parse_nvme_smart_fields

logger = logging.getLogger(__name__)


@pytest.mark.storage
class TestStorageDeviceInfo:
    """STORAGE-001: Storage devices are detected and healthy."""



    @pytest.mark.tc_id("STORAGE-003")
    @pytest.mark.server_sanity
    def test_nvme_device_detected(self, ssh, log_dir, criteria):
        """NVMe devices are detected.

        Validation: Queries lsblk for devices whose type is "nvme" and verifies
        at least one is listed; if the server uses only SATA storage the test
        is skipped, otherwise a missing NVMe entry would indicate the drive
        failed to enumerate on the PCIe bus.
        """
        criteria(
            "PASS if: lsblk shows at least 1 device with type 'nvme'",
            "SKIP if: no NVMe devices present (server uses SATA storage)",
        )
        rc, out, _ = ssh.run_command("lsblk -d -o NAME,TYPE 2>/dev/null | grep nvme")
        if not out.strip():
            pytest.skip("No NVMe devices on this server — using SATA storage")
        logger.info("NVMe devices:\n%s", out.strip())

    @pytest.mark.tc_id("STORAGE-004")
    @pytest.mark.server_sanity
    def test_nvme_id_ctrl(self, ssh, log_dir, criteria):
        """NVMe controller identification returns model, firmware, and serial number. (STOR-001 Step 2)

        Validation: Runs nvme id-ctrl against each detected NVMe device and
        checks the output for the Model Number (mn), Firmware Revision (fr), and
        Serial Number (sn) fields; all three must be present to confirm the
        drive's identity information is readable and complete.
        """
        criteria(
            "PASS if: nvme id-ctrl returns Model Number, Firmware Revision, and Serial Number",
            "FAIL if: id-ctrl output is missing expected fields for a detected NVMe device",
            "SKIP if: no NVMe devices present or nvme-cli not installed",
        )
        rc_list, list_out, _ = ssh.run_command(
            "nvme list 2>/dev/null | grep -v '^Node' | grep -v '^-' | head -3"
        )
        if not list_out.strip():
            pytest.skip("No NVMe devices — id-ctrl check not applicable")
        rc_nvme, _, _ = ssh.run_command("which nvme 2>/dev/null")
        if rc_nvme != 0:
            pytest.skip("nvme-cli not installed — cannot run nvme id-ctrl")
        devices = [line.split()[0] for line in list_out.splitlines() if line.strip()]
        for dev in devices:
            rc2, out2, _ = ssh.run_command(f"sudo nvme id-ctrl {dev} 2>/dev/null", sudo=True)
            if rc2 != 0 and not out2.strip():
                pytest.skip(f"nvme id-ctrl not accessible for {dev}")
            if rc2 != 0:
                pytest.fail(f"nvme id-ctrl {dev} failed (rc={rc2}): {out2.strip()[:200]}")
            logger.info("nvme id-ctrl %s:\n%s", dev, out2.strip()[:400])
            assert "mn" in out2.lower() or "model" in out2.lower(), \
                f"nvme id-ctrl {dev} missing Model Number field"
            assert "fr" in out2.lower() or "firmware" in out2.lower(), \
                f"nvme id-ctrl {dev} missing Firmware Revision field"
            assert "sn" in out2.lower() or "serial" in out2.lower(), \
                f"nvme id-ctrl {dev} missing Serial Number field"


    @pytest.mark.tc_id("STORAGE-006")
    @pytest.mark.server_sanity
    def test_nvme_smart_healthy(self, ssh, log_dir, criteria):
        """NVMe SMART health is OK.

        Validation: Runs nvme smart-log on each detected NVMe device and reads
        the critical_warning field; if the value is non-zero the drive is
        flagging a health concern such as a reliability issue, read-only mode,
        or volatile memory backup failure, all of which require immediate
        attention.
        """
        criteria(
            "PASS if: NVMe critical_warning field = 0 for all NVMe devices",
            "FAIL if: any NVMe device reports critical_warning != 0",
            "SKIP if: no NVMe devices present",
        )
        rc, out, _ = ssh.run_command("nvme list 2>/dev/null | grep -v '^Node' | grep -v '^-'")
        if not out.strip():
            pytest.skip("No NVMe devices — skipping NVMe SMART check")
        for line in out.splitlines():
            dev = line.split()[0]
            rc2, out2, _ = ssh.run_command(
                f"sudo nvme smart-log {dev} 2>/dev/null | grep 'critical_warning'", sudo=True
            )
            val = out2.strip().split(":")[-1].strip().rstrip(",") if ":" in out2 else ""
            logger.info("NVMe %s critical_warning: %s", dev, val)
            if val:
                # nvme-cli may report "0" or "0x0" (hex); both mean no warning
                try:
                    numeric = int(val, 0)  # int(..., 0) handles both decimal and 0x hex
                except ValueError:
                    logger.warning("Could not parse critical_warning value: %s", val)
                    continue
                assert numeric == 0, f"NVMe {dev} has critical warning: {val}"






@pytest.mark.storage
@pytest.mark.factory
class TestNVMeFactoryGolden:
    """STORAGE-002: NVMe device count, model, firmware, and SMART meet factory golden values."""

    @pytest.mark.tc_id("STORAGE-011")
    @pytest.mark.server_sanity
    def test_nvme_exact_count(self, ssh, log_dir, config, criteria):
        """Exact NVMe device count matches factory golden.

        Validation: Runs 'nvme list -o json' to enumerate all NVMe devices and
        counts them. Compares the count against factory.storage.expected_nvme_count
        from config. Fails if the count does not match exactly, indicating a
        missing or extra drive compared to the expected BOM.
        """
        criteria(
            "PASS if: NVMe device count == factory.storage.expected_nvme_count",
            "FAIL if: count differs or factory.storage.expected_nvme_count is not set",
            "SKIP if: nvme-cli is not installed",
        )
        rc, out, _ = ssh.run_command("nvme list -o json 2>/dev/null", sudo=True, timeout=30)
        if rc != 0 or not out.strip():
            pytest.skip("nvme-cli not installed or no NVMe devices")
        devices = parse_nvme_list_json(out)
        expected = config.get("factory", {}).get("storage", {}).get("expected_nvme_count")
        if expected is None:
            pytest.fail("expected value 'factory.storage.expected_nvme_count' not set in server_config")
        logger.info("NVMe devices detected: %d, expected: %d", len(devices), expected)
        for d in devices:
            logger.info("  %s  Model: %s  FW: %s  Serial: %s",
                        d.get("DevicePath", ""), d.get("ModelNumber", ""),
                        d.get("Firmware", ""), d.get("SerialNumber", ""))
        assert len(devices) == expected, (
            f"NVMe count mismatch: expected {expected}, detected {len(devices)}"
        )

    @pytest.mark.tc_id("STORAGE-012")
    @pytest.mark.server_sanity
    def test_nvme_model_golden(self, ssh, log_dir, config, criteria):
        """NVMe model mix matches factory BOM golden.

        Validation: Reads 'nvme list -o json', groups devices by ModelNumber,
        and compares each model's count against the expected model to count map in
        factory.storage.expected_nvme_models. Fails if any model count differs
        or an unexpected model is found.
        """
        criteria(
            "PASS if: each model in factory.storage.expected_nvme_models matches the detected count",
            "FAIL if: any model count differs or an unexpected model is present, or config key unset",
            "SKIP if: nvme-cli is not installed",
        )
        rc, out, _ = ssh.run_command("nvme list -o json 2>/dev/null", sudo=True, timeout=30)
        if rc != 0 or not out.strip():
            pytest.skip("nvme-cli not installed")
        devices = parse_nvme_list_json(out)
        expected_models = config.get("factory", {}).get("storage", {}).get("expected_nvme_models")
        if not expected_models:
            pytest.fail("expected value 'factory.storage.expected_nvme_models' not set in server_config")
        actual_counts: Counter = Counter()
        for d in devices:
            model = d.get("ModelNumber", "").strip()
            # Match on model substring (strip whitespace/hyphens for comparison)
            for golden_model in expected_models:
                if (golden_model.replace("-", "").replace(" ", "") in
                        model.replace("-", "").replace(" ", "")):
                    actual_counts[golden_model] += 1
                    break
            else:
                actual_counts[f"UNKNOWN: {model}"] += 1
        logger.info("NVMe model counts: %s", dict(actual_counts))
        failures = []
        for model, exp_count in expected_models.items():
            act = actual_counts.get(model, 0)
            if act != exp_count:
                failures.append(f"Model '{model}': expected {exp_count}, got {act}")
        unknown = {k: v for k, v in actual_counts.items() if k.startswith("UNKNOWN")}
        if unknown:
            failures.append(f"Unexpected NVMe models: {unknown}")
        assert not failures, "NVMe model golden mismatch:\n" + "\n".join(failures)

    @pytest.mark.tc_id("STORAGE-013")
    @pytest.mark.server_sanity
    def test_nvme_firmware_golden(self, ssh, log_dir, config, criteria):
        """NVMe data drive firmware version matches factory golden.

        Validation: Uses 'nvme list -o json' to retrieve the firmware version of
        each NVMe device, then compares against factory.storage.expected_nvme_fw.
        Only checks PASCARI data drives (not the SAMSUNG OS drives whose firmware
        may vary). Fails if any data drive firmware version does not match.
        """
        criteria(
            "PASS if: all PASCARI data drive firmware versions == factory.storage.expected_nvme_fw",
            "FAIL if: any data drive firmware version differs or config key unset",
            "SKIP if: nvme-cli not installed or no PASCARI drives found",
        )
        rc, out, _ = ssh.run_command("nvme list -o json 2>/dev/null", sudo=True, timeout=30)
        if rc != 0 or not out.strip():
            pytest.skip("nvme-cli not installed")
        devices = parse_nvme_list_json(out)
        expected_fw = config.get("factory", {}).get("storage", {}).get("expected_nvme_fw")
        if not expected_fw:
            pytest.fail("expected value 'factory.storage.expected_nvme_fw' not set in server_config")
        # Check only PASCARI data drives (the factory golden is for those)
        data_drives = [d for d in devices if "PASCARI" in d.get("ModelNumber", "").upper()]
        if not data_drives:
            pytest.skip("No PASCARI data drives found — skipping firmware golden check")
        failures = []
        for d in data_drives:
            fw = d.get("Firmware", "").strip()
            logger.info("  %s: Firmware=%s (expected %s)",
                        d.get("DevicePath", ""), fw, expected_fw)
            if fw != expected_fw:
                failures.append(f"{d.get('DevicePath', '?')}: expected {expected_fw}, got {fw}")
        assert not failures, "NVMe firmware mismatch:\n" + "\n".join(failures)

    @pytest.mark.tc_id("STORAGE-014")
    @pytest.mark.server_sanity
    def test_nvme_smart_full_criteria(self, ssh, log_dir, config, criteria):
        """NVMe SMART attributes meet factory thresholds.

        Validation: Reads 'nvme smart-log' for each detected NVMe device and
        checks: available_spare >= factory.storage.smart_min_available_spare_pct,
        percentage_used <= factory.storage.smart_max_percentage_used, and
        temperature <= factory.storage.nvme_max_temp_celsius. Fails if any
        device exceeds any threshold.
        """
        criteria(
            "PASS if: all NVMe devices: available_spare >= min, percentage_used <= max, temp <= max_temp",
            "FAIL if: any device exceeds any SMART threshold or config keys unset",
            "SKIP if: nvme-cli not installed",
        )
        min_spare = config.get("factory", {}).get("storage", {}).get("smart_min_available_spare_pct")
        max_used = config.get("factory", {}).get("storage", {}).get("smart_max_percentage_used")
        max_temp = config.get("factory", {}).get("storage", {}).get("nvme_max_temp_celsius")
        if min_spare is None or max_used is None or max_temp is None:
            pytest.fail(
                "SMART threshold config keys not set: "
                "factory.storage.smart_min_available_spare_pct / "
                "smart_max_percentage_used / nvme_max_temp_celsius"
            )
        rc, out, _ = ssh.run_command("nvme list -o json 2>/dev/null", sudo=True, timeout=30)
        if rc != 0 or not out.strip():
            pytest.skip("nvme-cli not installed")
        devices = parse_nvme_list_json(out)
        failures = []
        for d in devices:
            dev_path = d.get("DevicePath", "")
            rc2, smart_out, _ = ssh.run_command(
                f"nvme smart-log {dev_path} 2>/dev/null", sudo=True, timeout=15
            )
            if rc2 != 0:
                logger.warning("nvme smart-log failed for %s — skipping", dev_path)
                continue
            fields = parse_nvme_smart_fields(smart_out)
            # available_spare: "100%"
            spare_str = fields.get("available_spare", "").replace("%", "").strip()
            used_str = fields.get("percentage_used", "").replace("%", "").strip()
            temp_str = fields.get("temperature", "").split("C")[0].strip().split()[-1]
            try:
                spare = int(spare_str) if spare_str.isdigit() else None
                used = int(used_str) if used_str.isdigit() else None
                temp = int(temp_str) if temp_str.isdigit() else None
            except Exception:
                spare = used = temp = None
            logger.info("  %s: spare=%s%% used=%s%% temp=%s°C",
                        dev_path, spare, used, temp)
            if spare is not None and spare < min_spare:
                failures.append(
                    f"{dev_path}: available_spare {spare}% < min {min_spare}%"
                )
            if used is not None and used > max_used:
                failures.append(
                    f"{dev_path}: percentage_used {used}% > max {max_used}%"
                )
            if temp is not None and temp > max_temp:
                failures.append(
                    f"{dev_path}: temperature {temp}°C > max {max_temp}°C"
                )
        assert not failures, "NVMe SMART threshold violations:\n" + "\n".join(failures)
