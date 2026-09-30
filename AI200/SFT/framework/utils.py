# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""
Utility helpers: output parsers, threshold checkers, log collectors.
"""
import re
import logging
import os
from datetime import datetime
from typing import Optional

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Log directory helpers
# ---------------------------------------------------------------------------

def make_log_dir(test_id: str) -> str:
    """Create and return a timestamped log directory for a test case."""
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = os.path.join("reports", "logs", test_id, ts)
    os.makedirs(path, exist_ok=True)
    return path


def save_log(log_dir: str, filename: str, content: str):
    """Write content to a log file inside log_dir."""
    filepath = os.path.join(log_dir, filename)
    with open(filepath, "w", encoding="utf-8") as f:
        f.write(content)
    logger.debug("Saved log: %s", filepath)


# ---------------------------------------------------------------------------
# lscpu parsers
# ---------------------------------------------------------------------------

def parse_lscpu(output: str) -> dict:
    """Parse lscpu output into a key-value dict."""
    result = {}
    for line in output.splitlines():
        if ":" in line:
            key, _, val = line.partition(":")
            result[key.strip()] = val.strip()
    return result


def get_lscpu_int(lscpu: dict, key: str) -> Optional[int]:
    val = lscpu.get(key)
    if val is None:
        return None
    try:
        return int(val)
    except ValueError:
        return None


def get_lscpu_float(lscpu: dict, key: str) -> Optional[float]:
    val = lscpu.get(key)
    if val is None:
        return None
    try:
        return float(val)
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# CPU flag checker
# ---------------------------------------------------------------------------

def check_cpu_flags(lscpu: dict, required_flags: list) -> list:
    """Return list of flags that are MISSING from lscpu Flags line."""
    flags_line = lscpu.get("Flags", "").lower()
    missing = [f for f in required_flags if f.lower() not in flags_line]
    return missing


# ---------------------------------------------------------------------------
# Sysbench parser
# ---------------------------------------------------------------------------

def parse_sysbench_cpu_eps(output: str) -> Optional[float]:
    """Extract 'events per second' from sysbench cpu output."""
    m = re.search(r"events per second:\s+([\d.]+)", output)
    if m:
        return float(m.group(1))
    return None


# ---------------------------------------------------------------------------
# Temperature parser (sensors output)
# ---------------------------------------------------------------------------

def parse_max_temp_celsius(sensors_output: str) -> Optional[float]:
    """
    Parse lm-sensors output and return the highest Tctl/Tccd temperature.
    Looks for lines like:  Tctl:  +72.5°C
    """
    temps = re.findall(r"[Tt]c[a-z0-9]*:\s+\+?([\d.]+)°C", sensors_output)
    if not temps:
        return None
    return max(float(t) for t in temps)


def parse_temp_from_ipmitool(sensor_output: str) -> Optional[float]:
    """Parse CPU temperature from ipmitool sensor list output."""
    for line in sensor_output.splitlines():
        if "CPU Temp" in line or "Processor Temp" in line:
            parts = line.split("|")
            if len(parts) >= 2:
                try:
                    return float(parts[1].strip())
                except ValueError:
                    pass
    return None


# ---------------------------------------------------------------------------
# CPU frequency parser
# ---------------------------------------------------------------------------

def parse_cpu_freq_mhz(cpuinfo_output: str) -> list:
    """Return list of current CPU MHz values from /proc/cpuinfo."""
    return [float(m) for m in re.findall(r"cpu MHz\s*:\s*([\d.]+)", cpuinfo_output)]


def parse_boost_enabled(boost_file_content: str) -> bool:
    """Return True if turbo boost is enabled (content == '1')."""
    return boost_file_content.strip() == "1"


def parse_governor(governor_output: str) -> str:
    """Return the CPU governor (first unique value from scaling_governor files)."""
    governors = set(governor_output.strip().splitlines())
    return governors.pop() if governors else "unknown"


# ---------------------------------------------------------------------------
# Phoronix parsers
# ---------------------------------------------------------------------------

def parse_7zip_mips(output: str) -> Optional[float]:
    """Extract 7-Zip compression MIPS from Phoronix output."""
    m = re.search(r"Compression Rating:\s+([\d,]+)\s+MIPS", output)
    if m:
        return float(m.group(1).replace(",", ""))
    return None


def parse_openssl_signs(output: str) -> Optional[float]:
    """Extract OpenSSL RSA signs/sec from Phoronix output."""
    m = re.search(r"Signs per second:\s+([\d.]+)", output)
    if m:
        return float(m.group(1))
    # Alternative format
    m = re.search(r"([\d.]+)\s+signs/s", output)
    if m:
        return float(m.group(1))
    return None


def parse_kernel_compile_seconds(output: str) -> Optional[float]:
    """Extract kernel compile time in seconds from Phoronix output."""
    m = re.search(r"Time:\s+([\d.]+)\s+Seconds", output, re.IGNORECASE)
    if m:
        return float(m.group(1))
    m = re.search(r"([\d.]+)\s+seconds", output, re.IGNORECASE)
    if m:
        return float(m.group(1))
    return None


# ---------------------------------------------------------------------------
# Thermal throttle checker
# ---------------------------------------------------------------------------

def check_thermal_throttle(dmesg_output: str) -> list:
    """Return list of throttle-related dmesg lines."""
    lines = []
    for line in dmesg_output.splitlines():
        if re.search(r"throttl|thermal.*limit|cpu.*freq.*drop", line, re.IGNORECASE):
            lines.append(line.strip())
    return lines


# ---------------------------------------------------------------------------
# IPMI helpers (promoted from tests/bmc/test_bmc_connectivity.py)
# ---------------------------------------------------------------------------

def ipmitool_cmd(config: dict, cmd: str) -> str:
    """Build an ipmitool lanplus command string for the configured BMC."""
    bmc = config["bmc"]
    return (
        f"ipmitool -I lanplus -H {bmc['ip']} -U {bmc['username']} "
        f"-P {bmc['password']} {cmd} 2>&1"
    )


def redact_password(cmd: str) -> str:
    """Replace credential tokens with *** for safe logging.

    Handles four common patterns:
      - ipmitool -P <password>                → -P ***
      - curl -u user:password                 → -u user:***
      - echo '<password>' | sudo -S           → echo '***' | sudo -S
      - printf '%s\\n' <quoted_pw> | sudo -S  → printf '%s\\n' *** | sudo -S
    """
    # ipmitool / any tool using -P <password>
    cmd = re.sub(r"(-P\s+)\S+", r"\1***", cmd)
    # curl basic-auth  -u user:password  or  --user user:password
    cmd = re.sub(r"(-u\s+|--user\s+)(\S+?):(\S+)", r"\1\2:***", cmd)
    # echo 'password' | sudo -S  (old form)
    cmd = re.sub(r"echo\s+'[^']*'(\s*\|)", r"echo '***'\1", cmd)
    # printf '%s\n' 'password' | sudo -S  (new shlex-quoted form)
    cmd = re.sub(r"(printf\s+'%s\\n'\s+)\S+(\s*\|)", r"\1***\2", cmd)
    return cmd


# ---------------------------------------------------------------------------
# Redfish helper
# ---------------------------------------------------------------------------

def redfish_get(ssh, config: dict, path: str) -> dict:
    """Issue a Redfish GET via curl over the SSH session; return parsed JSON dict.

    path: e.g. "/redfish/v1/UpdateService/FirmwareInventory/CPLD_MB"
    Returns the parsed JSON dict, or raises RuntimeError on failure.

    base_url is taken from redfish.base_url when set; otherwise it is derived
    from bmc.ip and bmc.redfish_port (default 443) so the BMC IP has a single
    source of truth in the bmc: block.
    """
    import json
    rf = config.get("redfish", {})
    if not rf.get("enabled", False):
        raise RuntimeError("Redfish is not enabled in config (redfish.enabled: false)")
    if rf.get("base_url"):
        base_url = rf["base_url"].rstrip("/")
    else:
        bmc = config.get("bmc", {})
        bmc_ip = bmc.get("ip")
        if not bmc_ip:
            raise RuntimeError(
                "Redfish base_url not set and bmc.ip is missing — "
                "set redfish.base_url or bmc.ip in server_config"
            )
        port = bmc.get("redfish_port", 443)
        base_url = f"https://{bmc_ip}:{port}" if port != 443 else f"https://{bmc_ip}"
    user = rf.get("username") or config.get("bmc", {}).get("username", "")
    pw = rf.get("password") or config.get("bmc", {}).get("password", "")
    cmd = (
        f"curl -s -k -u {user}:{pw} "
        f"-H 'Content-type: application/json' -X GET {base_url}{path}"
    )
    rc, out, _ = ssh.run_command(cmd, timeout=30)
    if rc != 0:
        raise RuntimeError(f"curl failed (rc={rc}): {out[:200]}")
    try:
        return json.loads(out)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"Redfish response not valid JSON: {e} — raw: {out[:200]}")


# ---------------------------------------------------------------------------
# NVMe parsers
# ---------------------------------------------------------------------------

def parse_nvme_list_json(json_text: str) -> list:
    """Parse 'nvme list -o json' output.

    Returns list of dicts with keys: DevicePath, ModelNumber, SerialNumber, Firmware.
    Returns [] on parse error.
    """
    import json
    try:
        data = json.loads(json_text)
        return data.get("Devices", [])
    except Exception:
        return []


def parse_nvme_smart_fields(smart_output: str) -> dict:
    """Parse 'nvme smart-log <dev>' text output.

    Returns dict of {field: value_string} for lines like 'available_spare : 100%'.
    """
    result = {}
    for line in smart_output.splitlines():
        if ":" in line:
            k, _, v = line.partition(":")
            result[k.strip().lower().replace(" ", "_")] = v.strip()
    return result


# ---------------------------------------------------------------------------
# DIMM parser
# ---------------------------------------------------------------------------

def parse_dimm_info(dmidecode_output: str) -> list:
    """Parse 'dmidecode -t memory' output.

    Returns list of dicts for populated DIMM slots (Size != 'No Module Installed').
    Keys: Locator, Size, PartNumber, Speed, ConfiguredSpeed.
    """
    dimms = []
    current: dict = {}
    for line in dmidecode_output.splitlines():
        line = line.strip()
        if line.startswith("Memory Device"):
            if current:
                dimms.append(current)
            current = {}
        elif ":" in line:
            k, _, v = line.partition(":")
            current[k.strip()] = v.strip()
    if current:
        dimms.append(current)
    # Filter out empty slots
    return [d for d in dimms if d.get("Size", "No Module Installed") not in
            ("No Module Installed", "Unknown", "")]


# ---------------------------------------------------------------------------
# FRU parser
# ---------------------------------------------------------------------------

def parse_ipmitool_fru(fru_output: str) -> dict:
    """Parse 'ipmitool fru print' output.

    Returns dict of {key: value} e.g. {'Board Mfg': '<vendor>', 'Product Part Number': '...'}.
    """
    result = {}
    for line in fru_output.splitlines():
        if ":" in line:
            k, _, v = line.partition(":")
            result[k.strip()] = v.strip()
    return result


# ---------------------------------------------------------------------------
# Firmware/version comparison
# ---------------------------------------------------------------------------

def parse_version_tuple(version: str):
    """Parse a dotted firmware/version string into a tuple of ints for comparison.

    Handles formats like '05.02', '06.00', '0.09', '0.5.0', '0.2.20'. Leading
    zeros are irrelevant (numeric compare), so '0.10' > '0.9' and '06.00' > '05.02'.
    Any non-numeric leading run is dropped (e.g. 'v1.2' -> (1, 2)); a component with
    no digits contributes 0. Returns () if no numeric component can be parsed.
    """
    import re as _re
    parts = []
    for chunk in str(version).strip().split("."):
        m = _re.search(r"\d+", chunk)
        parts.append(int(m.group()) if m else 0)
    # Trim a single trailing nothing; keep at least what we parsed
    return tuple(parts) if any(parts) or parts else ()


def version_at_least(actual: str, expected: str) -> bool:
    """Return True if `actual` version is >= `expected` (numeric, component-wise).

    Used for factory golden firmware checks where a NEWER version than the
    configured baseline is acceptable (an upgrade) and only an OLDER/downgraded
    version should fail. Shorter tuples are zero-padded for comparison so
    '06.00' >= '6' and '0.5' >= '0.5.0' both hold.
    """
    a = parse_version_tuple(actual)
    e = parse_version_tuple(expected)
    if not a or not e:
        # Fall back to exact string match when either side is unparseable
        return str(actual).strip() == str(expected).strip()
    length = max(len(a), len(e))
    a += (0,) * (length - len(a))
    e += (0,) * (length - len(e))
    return a >= e