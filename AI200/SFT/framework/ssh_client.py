# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""
SSH Client wrapper using Paramiko.
Handles sudo privilege escalation transparently.
"""
import os
import logging
import time
import datetime
import paramiko
from typing import Tuple, Optional

from framework.utils import redact_password

logger = logging.getLogger(__name__)


class SSHClient:
    """Paramiko-based SSH client with sudo support and optional jump host."""

    def __init__(self, config: dict):
        srv = config["server"]
        self._config = srv
        self.host = srv["ip"]
        self.port = srv.get("ssh_port", 22)
        self.user = srv["ssh_user"]
        self.password = srv.get("ssh_password")
        self.key_file = srv.get("ssh_key_file")
        self.use_sudo = srv.get("use_sudo", True)
        self.sudo_password = srv.get("sudo_password")
        self._client: Optional[paramiko.SSHClient] = None

        # Jump/Bastion host configuration (optional)
        self.jump_host = srv.get("jump_host")
        self.jump_port = srv.get("jump_port", 22)
        self.jump_user = srv.get("jump_user")
        self.jump_password = srv.get("jump_password")
        self.jump_key_file = srv.get("jump_key_file")
        self._jump_client: Optional[paramiko.SSHClient] = None

        # Auto-logging: captures all commands to the active test's log directory
        self._log_dir: Optional[str] = None
        self._cmd_counter: int = 0

    # ------------------------------------------------------------------
    def connect(self, retries: int = 5, retry_delay: float = 10.0):
        """Connect to the SSH server with automatic retry on transient failures.

        If jump_host is configured, connects through the intermediate host
        using a direct-tcpip tunnel (SSH ProxyJump equivalent).

        Args:
            retries:     Number of connection attempts before giving up.
            retry_delay: Seconds to wait between attempts (doubles each retry).
        """
        last_exc: Exception = RuntimeError("No connection attempt made")
        delay = retry_delay
        for attempt in range(1, retries + 1):
            try:
                # If jump host is configured, establish tunnel first
                sock = None
                if self.jump_host:
                    sock = self._connect_jump_host()

                # Connect to DUT (directly or through tunnel)
                kwargs = dict(hostname=self.host, port=self.port,
                              username=self.user, timeout=30)
                if self.key_file:
                    kwargs["key_filename"] = self.key_file
                else:
                    kwargs["password"] = self.password
                if sock:
                    kwargs["sock"] = sock

                self._client = paramiko.SSHClient()
                self._client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
                # Temporarily suppress paramiko.transport's internal ERROR logs
                # (e.g. "Error reading SSH protocol banner") during the connect
                # attempt — these fire before our exception handler and produce
                # confusing noise when polling for a server that is still booting.
                # Our own retry WARNING is unaffected (different logger).
                import logging as _logging
                _pt = _logging.getLogger("paramiko.transport")
                _pt_saved = _pt.level
                _pt.setLevel(_logging.CRITICAL)
                try:
                    self._client.connect(**kwargs)
                finally:
                    _pt.setLevel(_pt_saved)
                keepalive = self._config.get("keepalive_interval_sec", 30)
                if keepalive > 0:
                    self._client.get_transport().set_keepalive(keepalive)

                if self.jump_host:
                    logger.info("SSH connected via jump host %s@%s → %s@%s",
                                self.jump_user, self.jump_host, self.user, self.host)
                else:
                    logger.info("SSH connected to %s@%s", self.user, self.host)
                return
            except (
                paramiko.ssh_exception.SSHException,
                paramiko.ssh_exception.NoValidConnectionsError,
                ConnectionResetError,
                ConnectionRefusedError,
                OSError,
            ) as exc:
                last_exc = exc
                # Clean up partial connections on failure
                self._disconnect_jump_host()
                if attempt < retries:
                    logger.warning(
                        "SSH connection attempt %d/%d failed (%s: %s) — "
                        "retrying in %.0fs...",
                        attempt, retries, type(exc).__name__, exc, delay,
                    )
                    time.sleep(delay)
                    delay = min(delay * 2, 60.0)  # exponential backoff, cap at 60s
                else:
                    logger.error(
                        "SSH connection failed after %d attempts: %s", retries, exc
                    )
        raise last_exc

    def _connect_jump_host(self) -> paramiko.Channel:
        """Establish SSH connection to jump host and open tunnel to DUT.

        Returns:
            A paramiko Channel (direct-tcpip) to use as socket for DUT connection.
        """
        self._disconnect_jump_host()
        logger.info("Connecting to jump host %s@%s:%d ...",
                    self.jump_user, self.jump_host, self.jump_port)

        jump_kwargs = dict(hostname=self.jump_host, port=self.jump_port,
                           username=self.jump_user, timeout=30)
        if self.jump_key_file:
            jump_kwargs["key_filename"] = self.jump_key_file
        else:
            jump_kwargs["password"] = self.jump_password

        self._jump_client = paramiko.SSHClient()
        self._jump_client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        self._jump_client.connect(**jump_kwargs)
        logger.info("Jump host connected: %s@%s", self.jump_user, self.jump_host)

        # Open a direct-tcpip channel from jump host to DUT
        jump_transport = self._jump_client.get_transport()
        dest_addr = (self.host, self.port)
        local_addr = (self.jump_host, self.jump_port)
        channel = jump_transport.open_channel("direct-tcpip", dest_addr, local_addr)
        logger.debug("Tunnel opened: %s:%d → %s:%d",
                     self.jump_host, self.jump_port, self.host, self.port)
        return channel

    def _disconnect_jump_host(self):
        """Close jump host connection if active."""
        if self._jump_client:
            try:
                self._jump_client.close()
            except Exception:
                pass
            self._jump_client = None

    def disconnect(self):
        if self._client:
            self._client.close()
            self._client = None
        self._disconnect_jump_host()

    # ------------------------------------------------------------------
    # Auto-logging
    # ------------------------------------------------------------------

    def set_log_dir(self, log_dir: Optional[str]):
        """Set the active test's log directory for command auto-capture.

        Called automatically by the _auto_log_ssh_commands fixture at the
        start/end of each test. When set, every run_command() call appends
        the full command, return code, stdout, and stderr to commands.log.
        """
        self._log_dir = log_dir
        self._cmd_counter = 0

    def _write_command_log(self, cmd: str, rc: int, stdout: str, stderr: str):
        """Append command and output to the active test's commands.log.

        Passwords are redacted before writing — ipmitool -P, curl -u user:pw,
        and echo 'pw' | sudo -S patterns are all scrubbed to ***.
        """
        if not self._log_dir:
            return
        log_path = os.path.join(self._log_dir, "commands.log")
        ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        safe_cmd = redact_password(cmd)
        try:
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(f"{'=' * 80}\n")
                f.write(f"[{ts}] CMD #{self._cmd_counter}: {safe_cmd}\n")
                f.write(f"{'-' * 80}\n")
                f.write(f"RC: {rc}\n")
                f.write(f"STDOUT:\n{stdout}\n")
                if stderr:
                    f.write(f"STDERR:\n{stderr}\n")
                f.write(f"{'=' * 80}\n\n")
        except OSError:
            pass  # Don't let logging failures break tests

    # ------------------------------------------------------------------
    def run_command(self, cmd: str, sudo: bool = False,
                    timeout: int = 300) -> Tuple[int, str, str]:
        """
        Execute a command over SSH.

        Args:
            cmd:     Shell command to run.
            sudo:    If True and use_sudo=True, prefix with sudo.
            timeout: Seconds to wait for command completion.

        Returns:
            (exit_code, stdout, stderr)
        """
        # Log the user-facing command (before sudo wrapping) for the HTML report
        original_cmd = cmd
        if sudo and self.use_sudo:
            logger.info("SSH [sudo]: %s", cmd[:200])
        else:
            logger.info("SSH: %s", cmd[:200])

        if sudo and self.use_sudo:
            if self.sudo_password:
                # Feed password via stdin to sudo -S.
                # Use printf with %s to avoid echo interpreting backslashes, and
                # escape the password with shlex.quote so single-quotes / special
                # chars in the password don't break the shell syntax.
                import shlex as _shlex
                quoted_pw = _shlex.quote(self.sudo_password)
                cmd = f"printf '%s\\n' {quoted_pw} | sudo -S -p '' {cmd}"
            else:
                cmd = f"sudo {cmd}"

        logger.debug("RUN: %s", cmd)
        try:
            stdin, stdout, stderr = self._client.exec_command(cmd, timeout=timeout)
        except (paramiko.ssh_exception.SSHException, EOFError, OSError) as exc:
            # Transport died (e.g. server-side keepalive timeout, command timeout
            # that closed the channel, or transient network drop).  Attempt a
            # single silent reconnect before propagating the error.
            logger.warning("SSH transport lost (%s) — attempting reconnect...", exc)
            try:
                self.connect()
                logger.info("SSH reconnected to %s@%s", self.user, self.host)
                stdin, stdout, stderr = self._client.exec_command(cmd, timeout=timeout)
            except Exception as reconnect_exc:
                logger.error("SSH reconnect failed: %s", reconnect_exc)
                raise
        # Drain stdout/stderr continuously to prevent SSH channel window exhaustion.
        # recv_exit_status() before .read() deadlocks when output volume exceeds the
        # channel window: the remote process blocks in pipe_write, the client blocks
        # waiting for exit status.
        channel = stdout.channel
        out_chunks: list = []
        err_chunks: list = []
        deadline = time.monotonic() + timeout

        while True:
            if channel.recv_ready():
                out_chunks.append(channel.recv(65536))
            if channel.recv_stderr_ready():
                err_chunks.append(channel.recv_stderr(65536))
            if channel.exit_status_ready():
                # Final drain — flush data that arrived after the last recv_ready check
                while channel.recv_ready():
                    out_chunks.append(channel.recv(65536))
                while channel.recv_stderr_ready():
                    err_chunks.append(channel.recv_stderr(65536))
                break
            if time.monotonic() > deadline:
                channel.close()
                raise TimeoutError(
                    f"Command timed out after {timeout}s: {original_cmd[:120]}"
                )
            time.sleep(0.01)

        exit_code = channel.recv_exit_status()
        out = b"".join(out_chunks).decode("utf-8", errors="replace").strip()
        err = b"".join(err_chunks).decode("utf-8", errors="replace").strip()
        logger.debug("EXIT=%d STDOUT=%s STDERR=%s", exit_code, out[:200], err[:200])
        # Auto-capture to the active test's log file
        if self._log_dir:
            self._cmd_counter += 1
            self._write_command_log(cmd, exit_code, out, err)
        return exit_code, out, err

    # ------------------------------------------------------------------
    def run_command_assert(self, cmd: str, sudo: bool = False,
                           timeout: int = 300) -> str:
        """Run command and raise AssertionError on non-zero exit."""
        rc, out, err = self.run_command(cmd, sudo=sudo, timeout=timeout)
        assert rc == 0, (
            f"Command failed (exit {rc}):\n  CMD: {cmd}\n"
            f"  STDOUT: {out}\n  STDERR: {err}"
        )
        return out

    # ------------------------------------------------------------------
    def put_file(self, local_path: str, remote_path: str):
        """Upload a file using exec_command + stdin pipe (no SFTP subsystem).

        SFTP subsystem channels are unreliable through jump-host direct-tcpip
        tunnels — they can fail with PermissionError, size-mismatch, or a
        generic SSH_FX_FAILURE even when the transport itself is healthy.
        Piping the file via `cat > <remote_path>` on an exec_command channel
        uses the same transport multiplexing that run_command uses and is
        stable across proxied/tunnelled connections.
        """
        with open(local_path, "rb") as fh:
            content = fh.read()

        stdin, stdout, stderr = self._client.exec_command(f"cat > {remote_path}")
        try:
            offset = 0
            while offset < len(content):
                chunk = content[offset:offset + 32768]
                stdin.write(chunk)
                offset += len(chunk)
        finally:
            stdin.channel.shutdown_write()  # send EOF so cat knows input is done

        exit_code = stdout.channel.recv_exit_status()
        if exit_code != 0:
            err = stderr.read().decode("utf-8", errors="replace").strip()
            raise OSError(
                f"put_file({local_path!r} → {remote_path!r}) failed "
                f"(rc={exit_code}): {err}"
            )

    def get_file(self, remote_path: str, local_path: str):
        """Download a file from the remote server."""
        sftp = self._client.open_sftp()
        try:
            sftp.get(remote_path, local_path)
        finally:
            sftp.close()