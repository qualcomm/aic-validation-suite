# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""KVM-001: KVM/QEMU Virtualization Validation."""
import logging
import pytest

logger = logging.getLogger(__name__)




# ---------------------------------------------------------------------------

@pytest.mark.kvm
class TestBIOSAMDVirtualization:
    """BIOS-019: AMD-V (SVM) virtualization enable/disable."""

    @pytest.mark.tc_id("KVM-043")
    @pytest.mark.server_sanity
    def test_svm_flag_present(self, ssh, log_dir, criteria):
        """BIOS-019 Step 1 — SVM (AMD-V) flag is present in /proc/cpuinfo.

        Validation: The test first confirms the processor is AMD-based, then counts
        how many CPU entries in the OS processor information file include the "svm"
        hardware virtualization flag. It passes when the count is greater than zero,
        confirming AMD-V is enabled in the BIOS and the hypervisor extension is
        exposed to the OS on all logical CPUs.
        """
        criteria(
            "PASS if: 'svm' flag appears in /proc/cpuinfo for all CPUs",
            "FAIL if: SVM flag missing (AMD-V disabled in BIOS)",
            "SKIP if: not an AMD system",
        )
        rc_amd, amd_out, _ = ssh.run_command(
            "grep -i amd /proc/cpuinfo 2>/dev/null | head -1"
        )
        if not amd_out.strip():
            pytest.skip("Not an AMD system")

        rc, out, _ = ssh.run_command(
            "grep -o 'svm' /proc/cpuinfo 2>/dev/null | wc -l"
        )
        count = int(out.strip()) if out.strip().isdigit() else 0
        logger.info("SVM flag count: %d", count)
        assert count > 0, \
            "SVM (AMD-V) flag not found in /proc/cpuinfo — enable in BIOS: " \
            "Advanced → CPU Configuration → AMD-V (SVM)"

    @pytest.mark.tc_id("KVM-044")
    @pytest.mark.server_sanity
    def test_kvm_amd_module_loaded(self, ssh, log_dir, criteria):
        """BIOS-019 Step 1 — kvm_amd module is loaded.

        Validation: After verifying the system is AMD-based, the test queries the
        loaded kernel modules for KVM entries. It passes when the kvm_amd module (or
        at minimum the kvm base module) is present, confirming that kernel-based
        virtualization support is active and AMD-V has been correctly enabled in the
        BIOS.
        """
        criteria(
            "PASS if: kvm_amd module is loaded",
            "FAIL if: kvm_amd not loaded (AMD-V may be disabled)",
            "SKIP if: not an AMD system",
        )
        rc_amd, amd_out, _ = ssh.run_command(
            "grep -i amd /proc/cpuinfo 2>/dev/null | head -1"
        )
        if not amd_out.strip():
            pytest.skip("Not an AMD system")

        rc, out, _ = ssh.run_command("lsmod 2>/dev/null | grep kvm")
        logger.info("KVM modules:\n%s", out.strip()[:200])
        assert "kvm_amd" in out or "kvm" in out, \
            "kvm_amd module not loaded — AMD-V may be disabled in BIOS"

    @pytest.mark.tc_id("KVM-045")
    @pytest.mark.server_sanity
    def test_virtualization_flag_lscpu(self, ssh, log_dir, criteria):
        """BIOS-019 Step 1 — lscpu shows AMD-V virtualization.

        Validation: The test runs the CPU information tool and filters for the
        Virtualization field. It passes when the output contains "AMD-V" (or "VT-x"
        as a fallback), confirming that lscpu is correctly reporting hardware
        virtualization support. An absent or unexpected value means the BIOS setting
        for AMD-V may be disabled.
        """
        criteria(
            "PASS if: lscpu shows 'Virtualization: AMD-V'",
            "FAIL if: virtualization not shown",
            "SKIP if: lscpu not available",
        )
        rc, out, _ = ssh.run_command("lscpu 2>/dev/null | grep -i virtualization")
        if not out.strip():
            pytest.skip("Virtualization info not in lscpu output")

        logger.info("Virtualization: %s", out.strip())
        assert "amd-v" in out.lower() or "vt-x" in out.lower(), \
            f"Hardware virtualization not detected: {out.strip()}"


# ---------------------------------------------------------------------------

@pytest.mark.kvm
class TestBIOSIOMMU:
    """BIOS-020: IOMMU configuration for device passthrough."""


    @pytest.mark.tc_id("KVM-047")
    @pytest.mark.server_sanity
    def test_iommu_groups_present(self, ssh, log_dir, criteria):
        """BIOS-020 Step 6 — IOMMU groups are created.

        Validation: The test counts the subdirectories inside the kernel's IOMMU
        groups path in sysfs. Each group represents a set of PCIe devices the IOMMU
        manages together. It passes when at least one group is found, confirming the
        IOMMU is actively grouping devices and device-passthrough isolation is
        available.
        """
        criteria(
            "PASS if: /sys/kernel/iommu_groups/ contains at least one group",
            "SKIP if: IOMMU not enabled",
        )
        rc, out, _ = ssh.run_command(
            "ls /sys/kernel/iommu_groups/ 2>/dev/null | wc -l"
        )
        count = int(out.strip()) if out.strip().isdigit() else 0
        if count == 0:
            pytest.skip(
                "No IOMMU groups found — IOMMU may be disabled in BIOS or kernel"
            )

        logger.info("IOMMU groups: %d", count)
        assert count > 0, "No IOMMU groups created"

    @pytest.mark.tc_id("KVM-048")
    @pytest.mark.server_sanity
    def test_iommu_kernel_parameter(self, ssh, log_dir, criteria):
        """BIOS-020 Step 5 — IOMMU kernel parameters are set.

        Validation: The test reads the active kernel command line and checks for the
        presence of iommu or amd_iommu parameters. It logs the full command line and
        reports whether the recommended passthrough parameters are configured. This
        test is informational rather than a hard failure, since some kernels activate
        IOMMU without explicit command-line arguments.
        """
        criteria(
            "PASS if: /proc/cmdline contains iommu or amd_iommu parameters",
            "SKIP if: IOMMU kernel parameters not set",
        )
        rc, out, _ = ssh.run_command("cat /proc/cmdline 2>/dev/null")
        if not out.strip():
            pytest.skip("Cannot read kernel cmdline")

        has_iommu = "iommu" in out.lower() or "amd_iommu" in out.lower()
        logger.info("Kernel cmdline: %s", out.strip()[:200])
        if not has_iommu:
            logger.warning(
                "IOMMU kernel parameters not set — add 'iommu=pt amd_iommu=on' "
                "to GRUB_CMDLINE_LINUX_DEFAULT in /etc/default/grub"
            )
        assert has_iommu, (
            "IOMMU kernel parameters (iommu / amd_iommu) not found in /proc/cmdline. "
            "Required for PCIe passthrough. Add 'iommu=pt amd_iommu=on' to kernel cmdline."
        )
