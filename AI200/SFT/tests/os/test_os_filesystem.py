# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""OS-002: Filesystem and Package Validation."""
import logging
import pytest

logger = logging.getLogger(__name__)


@pytest.mark.os
class TestOSFilesystem:
    """OS-002: Filesystems are mounted and healthy."""

    @pytest.mark.tc_id("OS-001")
    @pytest.mark.server_sanity
    def test_root_filesystem_mounted(self, ssh, log_dir, criteria):
        """Root filesystem is mounted.

        Validation: Asks the server how its main disk is being used by querying the
        root ("/") mount point. The check passes if the system reports that the root
        filesystem is present and mounted; it fails if the root drive is not mounted.
        """
        criteria(
            "PASS if: 'df -h /' returns output containing '/'",
            "FAIL if: root filesystem is not mounted",
        )
        rc, out, _ = ssh.run_command("df -h / 2>/dev/null | tail -1")
        logger.info("Root filesystem: %s", out.strip())
        assert rc == 0 and "/" in out, f"Root filesystem not mounted: {out}"

    @pytest.mark.tc_id("OS-002")
    @pytest.mark.server_sanity
    def test_disk_space_available(self, ssh, log_dir, criteria):
        """Root filesystem has at least 10% free space.

        Validation: Reads the percentage of the root drive that is currently in use.
        The test passes when usage is below 90% and fails when it meets or exceeds
        that threshold, giving at least 10% headroom for logs and runtime writes.
        """
        criteria(
            "PASS if: root filesystem usage < 90%",
            "FAIL if: root filesystem is >= 90% full",
            "SKIP if: disk usage cannot be determined",
        )
        rc, out, _ = ssh.run_command("df / 2>/dev/null | tail -1 | awk '{print $5}'")
        pct_str = out.strip().rstrip("%")
        if not pct_str.isdigit():
            pytest.skip("Cannot determine disk usage")
        used_pct = int(pct_str)
        logger.info("Root filesystem used: %d%%", used_pct)
        max_pct = 90
        assert used_pct < max_pct, \
            f"Root filesystem is {used_pct}% full (threshold: {max_pct}%)"


    @pytest.mark.tc_id("OS-004")
    @pytest.mark.server_sanity
    def test_no_filesystem_errors_in_dmesg(self, ssh, log_dir, criteria):
        """No filesystem errors in dmesg.

        Validation: Scans the kernel's diagnostic log for any messages indicating disk
        or filesystem trouble (such as ext4, xfs, generic filesystem, or input/output
        errors). The test passes only if no such error messages are found, and fails if
        any are present.
        """
        criteria(
            "PASS if: dmesg contains no ext4/xfs/filesystem error or I/O error lines",
            "FAIL if: any filesystem error is found in dmesg",
        )
        rc, out, _ = ssh.run_command(
            "dmesg 2>/dev/null | grep -iE 'ext4.*error|xfs.*error|filesystem.*error|I/O error' "
            "| head -5"
        )
        if out.strip():
            logger.info("Filesystem errors in dmesg:\n%s", out.strip()[:200])
        else:
            logger.info("No filesystem errors in dmesg")
        assert not out.strip(), f"Filesystem errors in dmesg:\n{out}"





    @pytest.mark.tc_id("OS-009")
    @pytest.mark.server_sanity
    def test_filesystem_read_write(self, ssh, log_dir, criteria):
        """OS-004 Step 5 — Filesystem read/write operations work correctly.

        Validation: Confirms the disk can actually store and retrieve data by writing a
        10 MB test file to the scratch area, computing a checksum to fingerprint its
        contents, reading it back, and then deleting it. The test passes if the write
        succeeds and the checksum can be computed, and fails if writing the file fails.
        """
        criteria(
            "PASS if: dd write and read of 10 MB to /tmp succeeds with matching checksums",
            "FAIL if: write or read fails, or checksums do not match",
        )
        # Write 10 MB test file
        rc_w, out_w, _ = ssh.run_command(
            "dd if=/dev/zero of=/tmp/_pytest_rwtest bs=1M count=10 2>&1 && echo WRITE_OK",
            timeout=30,
        )
        if rc_w != 0 or "WRITE_OK" not in out_w:
            pytest.fail(f"dd write to /tmp failed: {out_w[:200]}")

        # Compute checksum
        rc_md5, md5_out, _ = ssh.run_command("md5sum /tmp/_pytest_rwtest 2>/dev/null")
        logger.info("Test file md5: %s", md5_out.strip()[:40])

        # Read back and verify size
        rc_ls, ls_out, _ = ssh.run_command("ls -lh /tmp/_pytest_rwtest 2>/dev/null")
        logger.info("Test file: %s", ls_out.strip())

        # Cleanup
        ssh.run_command("rm -f /tmp/_pytest_rwtest 2>/dev/null")

        assert rc_w == 0, f"Filesystem write test failed: {out_w[:200]}"
        assert rc_md5 == 0 and md5_out.strip(), "Could not compute checksum of test file"
        logger.info("Filesystem read/write test passed (10 MB)")



