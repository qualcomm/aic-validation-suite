<!--
  Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.

  SPDX-License-Identifier: BSD-3-Clause-Clear
-->
# AI200 Server Sanity Test Framework

A pytest-based hardware validation framework that connects to an AI200 server
(the **Device Under Test**, or DUT) over SSH from a controller machine and
runs server sanity checks across BIOS, BMC/IPMI, boot, CPU, KVM
availability, LLM performance, network interfaces, NUMA, OS, PCIe, reset,
security, and NVMe storage.

Test execution does not install software on the DUT. Required packages are installed
separately during the one-time provisioning step using `setup_environment.py`. The
framework then executes standard Linux tools (`lspci`, `dmidecode`, `ipmitool`,
`nvme`, `fio`, `sysbench`, etc.) remotely over SSH, parses the output, and compares
it against thresholds and expected platform-specific values in the configuration files.

**Target DUT OS:** Ubuntu 22.04 or 24.04. **Controller:** any Linux/macOS/Windows
host with Python 3.9+ and SSH access to the DUT.

---

## Table of Contents

1. [Overview](#1-overview)
2. [Prerequisites](#2-prerequisites)
3. [Installation](#3-installation)
4. [DUT provisioning (`setup_environment.py`)](#4-dut-provisioning-setup_environmentpy)
5. [Running the tests](#5-running-the-tests)
6. [Configuration](#6-configuration)
7. [Reports](#7-reports)
8. [Troubleshooting](#8-troubleshooting)

---

## 1. Overview

### Data flow

```
+-----------------------+        SSH        +------------------------+
|  Controller           |  ---------------> |  DUT (AI200 server)    |
|                       |                   |                        |
|  pytest tests/        |  <--------------- |  runs Linux tools:     |
|  parses output        |      stdout       |    lspci, dmidecode,   |
|  writes HTML report   |                   |    ipmitool, fio, ...  |
+-----------------------+                   +------------------------+
```

The framework:

1. Loads `config/server_config.yaml` (per-unit values: IPs, credentials,
   expected platform-specific values) merged over `config/common_config.yaml`
   (shared AI200 baseline thresholds).
2. Opens a single SSH session to the DUT (optionally through a jump host).
3. Runs the collected tests. Each test executes a small number of shell
   commands on the DUT, parses the output, and asserts against a threshold
   or expected value from config.
4. Emits a self-contained, timestamped HTML report at
   `reports/SFT_<YYYYMMDD_HHMMSS>_SN<mb_serial>.html` and a per-test
   `commands.log` under `reports/logs/run_<timestamp>/`.

### Test categories

| Category | Marker | Coverage |
|---|---|---|
| BIOS | `bios` | Boot, CPU, DIMM, memory, and conditional Redfish checks |
| BMC | `bmc` | IPMI connectivity, FRU, sensors, power control, and conditional Redfish checks |
| Boot | `boot` | UEFI boot entries and boot order |
| Compliance | `compliance` | Standards checks |
| CPU | `cpu` | Information, frequency, sysbench, and stress checks |
| KVM | `kvm` | Installation and availability checks; no VMs are launched |
| LLM performance | `performance` | Runs a pre-compiled QPC on AI200 when configured |
| Network | `network` | Interface state, MAC address, and MTU |
| NUMA | `numa` | Topology and policies |
| OS | `os` | Filesystem, packages, services, time, and USB |
| PCIe | `pcie` | Devices, switch topology, and QAIC health |
| Reset | `reset` | FLR, system reboot, and BMC reboot; disruptive |
| Security | `security` | AMD SEV, Secure Boot, and `mokutil` checks |
| Storage | `storage` | NVMe information and `fio` IOPS/bandwidth checks |

Redfish-dependent checks run only when Redfish is enabled and correctly configured
for the target BMC.

---

## 2. Prerequisites

**Controller machine:**

- Python 3.9 or newer
- SSH client
- Network reachability to the DUT (directly or through a jump host)

**DUT (Ubuntu 22.04 or 24.04):**

- SSH server enabled
- Passwordless sudo, or a sudo password set in `server_config.yaml`
- AI200 platform software installed under `/opt/qti-aic/` (provides
  `qaic-util` and the QAIC dev libs used by the LLM benchmark)

**Internet access on the DUT is required *only* at initial provisioning time**
— `setup_environment.py` installs packages and downloads Python wheels via
`apt` and `pip`. After provisioning, the DUT can be disconnected from the
network and the test suite runs fully offline.

---

## 3. Installation

**1. Clone the repository:**

```bash
git clone https://github.com/qualcomm/aic-validation-suite
cd aic-validation-suite/AI200/SFT
```

**2. Install controller-side Python dependencies:**

```bash
python3 -m pip install -r requirements.txt
```

**3. Edit `config/server_config.yaml`** with your DUT's connection details.
The shipped file uses placeholders (`<set-dut-ip>`, etc.) — see section 6 for
the fields you need to fill in.

**4. Verify test collection:**

```bash
python3 -m pytest --collect-only -q
```

The collected tests depend on the enabled configuration and any parametrized devices.

---

## 4. DUT provisioning (`setup_environment.py`)

Run this **once**, from the controller, while the DUT has internet access:

```bash
python3 setup_environment.py
```

What it does (in order):

1. Installs controller-side Python packages from `requirements.txt`
2. Opens an SSH session to the DUT
3. Installs required `apt` packages on the DUT (`fio`, `sysbench`, `ipmitool`,
   `nvme-cli`, `smartmontools`, `lm-sensors`, `rasdaemon`, `mokutil`,
   `efibootmgr`, and other hardware/diagnostics tools)
4. Installs the kernel-specific `linux-tools-<kernel>` package for `cpupower`
5. Post-install configuration (lm-sensors detection, CPU governor,
   `rasdaemon` service)
6. **Stages the LLM benchmark wheel cache** — downloads `numpy`, `protobuf`,
   and `pip` wheels into `/opt/qaic-benchmark-wheels/` on the DUT and
   validates them by installing offline into a scratch venv. This lets the
   LLM benchmark test run later without any network access on the DUT.
7. Verifies every critical tool is functional (runs `--version` on each)
8. Emits a summary report

CLI options:

```bash
python3 setup_environment.py --skip-apt      # apt packages already installed
python3 setup_environment.py --skip-pip      # skip local pip install
python3 setup_environment.py --only-pip      # install controller deps only, no SSH
python3 setup_environment.py --config path/to/server_config.yaml
python3 setup_environment.py --log-level DEBUG
```

**Once setup is complete, the DUT no longer needs internet access.** After initial provisioning completes, the DUT can run the test suite without
internet access.

---

## 5. Running the tests

### Full server sanity suite

```bash
python3 -m pytest -m server_sanity -v
```

Reboot/reset tests (`test_ai200_flr.py`, `test_bmc_reboot.py`,
`test_system_reboot.py`) are automatically reordered to run last so they
don't interrupt the non-disruptive tests.

### Skip disruptive tests

If you don't want any resets or reboots:

```bash
python3 -m pytest -m "server_sanity and not reset and not reboot" -v
```

### Run one category or one file

```bash
python3 -m pytest tests/pcie/ -v
python3 -m pytest tests/storage/test_storage_iops.py -v
```

### Run a single test by ID

Every test carries a stable `@pytest.mark.tc_id("CATEGORY-NNN")` marker
(visible in the HTML report). To rerun one or more:

```bash
python3 -m pytest --tc CPU-002                    # single ID
python3 -m pytest --tc CPU-002,STORAGE-015        # comma list
python3 -m pytest --tc CPU-001..CPU-010           # range
python3 -m pytest tests/cpu/ --tc 2,3,10          # bare numbers + category from path
```

### LLM benchmark

The LLM benchmark test (`tests/llm_performance/test_llm_benchmarks.py`)
runs a pre-compiled QPC on the AI200 for inference-throughput measurement.
It does **not** compile a QPC.

The framework does not distribute model artifacts, QPCs, the QAIC SDK, or
PowerStress. Provide compatible artifacts and software separately.

Provide the pre-compiled QPC path in `config/server_config.yaml`:

```yaml
llm_benchmark:
  qpc_path: "/path/to/precompiled/qpc"    # null (default) => step 2 skipped
  powerstress_path: "/path/to/PowerStress" # set to the PowerStress path for the installed SDK; null => step 3 skipped
```

The PowerStress installation path is SDK-dependent and must not be assumed to be
`/opt/qti-aic/tools/PowerStress`. Set `llm_benchmark.powerstress_path` to the
actual PowerStress location provided by the SDK installed on the DUT.

If `qpc_path` is unset or the file is absent, the LLM step is skipped
gracefully — the test still runs Step 1 (QID<->QID bandwidth measurement)
which uses only the DUT's system Python.

---

## 6. Configuration

Two files, merged in order **`common_config.yaml` <- `server_config.yaml`**:

- **`config/common_config.yaml`** — shared AI200 baseline: CPU/memory/storage/
  network thresholds, benchmark parameters. Rarely edited.
- **`config/server_config.yaml`** — per-unit values. This is what you edit
  when onboarding a new server.

Minimum fields to fill in `server_config.yaml`:

```yaml
server:
  ip: "<set-dut-ip>"
  ssh_user: "user"
  ssh_password: null           # or set ssh_key_file
  sudo_password: null          # or configure NOPASSWD sudo on the DUT
  # For DUTs reachable only through a bastion host:
  jump_host: null
  jump_user: null
  jump_password: null

bmc:
  ip: "<set-bmc-ip>"
  username: "root"
  password: null

network:
  interfaces:
    - "<set-nic-name>"         # e.g. enx00e04c534798 — from `ip link` on the DUT
```

Expected platform-specific values, such as CPU stepping, DIMM count and part
number, NVMe models, firmware versions, MAC addresses, and CPLD versions, live
under `factory:` in `server_config.yaml` and must match the system under test.
Tests that depend on this block **fail** rather than skip when a required value
is missing, ensuring that platform-specific validation values are explicitly defined.

### Multi-server profiles

Add named environment blocks under `environments:` and select at run time:

```yaml
environments:
  example-unit:
    server:
      ip: "10.0.0.10"
      ssh_password: "..."
    bmc:
      ip: "10.0.0.11"
      password: "..."
```

```bash
python3 -m pytest --env example-unit -v
```

The `SERVER_CONFIG` and `COMMON_CONFIG` environment variables override
config paths for CI.

---

## 7. Reports

Each run produces:

- **`reports/SFT_<timestamp>_SN<mb_serial>.html`** — self-contained HTML
  report with pass/fail badges, per-test criteria, DUT info panel (OS,
  CPU, memory, motherboard/PCIe-switch/DC-SCM serials, NVMe inventory),
  and captured command output.
- **`reports/logs/run_<timestamp>/<test>/commands.log`** — full SSH
  command transcript per test.

Optional email delivery:

```bash
python3 -m pytest -m server_sanity --email you@example.com
```

SMTP settings live under `notifications.email` in `server_config.yaml`.

> **Data handling:** Generated reports and logs may contain system identifiers,
> serial numbers, IP addresses, firmware versions, inventory details, and command
> output. Review and sanitize these files before sharing them publicly.

---

## 8. Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `SSH connection failed` | Wrong IP/credentials, or DUT not reachable | Verify with `ssh <user>@<ip>` manually; if using a jump host, also verify jump reachability |
| Tests SKIP with "sudo required" | `sudo_password` not set and DUT has no `NOPASSWD` sudoers rule | Set `server.sudo_password` in config, or configure `NOPASSWD` on the DUT |
| Platform-specific validation fails with "golden not set" | The `factory:` block is missing required values for this system | Populate `factory.mac`, `factory.firmware`, `factory.storage`, and related fields using values from `ipmitool fru`, `nvme list`, `dmidecode`, and other supported tools |
| LLM benchmark FAILS with "wheel cache not found" | `setup_environment.py` never ran on this DUT with internet, or the wheel-cache download failed | Reconnect the DUT to the internet, run `python3 setup_environment.py --skip-apt` |
| LLM benchmark SKIPS step 2 | `llm_benchmark.qpc_path` is unset or the file is absent on the DUT | Set `qpc_path` to a valid path to a pre-compiled QPC on the DUT |
| Reset tests hang or timeout | Slow POST or degraded MHI recovery | Increase `tests.system_reboot.poll_timeout_seconds` (default 2400s / 40 min) and `tests.ai200_pf_flr.mhi_recovery_timeout_seconds` (default 90s) in config |
| HTML report opens but charts are blank | LLM benchmark report uses Chart.js from a CDN; the machine viewing the report has no internet | Tabular data remains readable offline. To view charts, open the report on an internet-connected machine |
