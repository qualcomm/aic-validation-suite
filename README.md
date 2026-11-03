<!--
  Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.

  SPDX-License-Identifier: BSD-3-Clause-Clear
-->
# Server Sanity Test Framework

A pytest-based hardware validation framework that connects to a server
(the **Device Under Test**, or DUT) over SSH from a controller machine and
runs a suite of **sanity checks** across BIOS, BMC/IPMI, boot, CPU, KVM
availability, LLM benchmark, network interfaces, NUMA, OS, PCIe, reset, secure
boot, and NVMe storage.

Nothing is installed on the DUT by the test suite at run time — the framework
executes standard Linux tools (`lspci`, `dmidecode`, `ipmitool`, `nvme`, `fio`,
`sysbench`, etc.) remotely over SSH, parses the output, and compares it against
thresholds and factory golden values in the config files.

**Target DUT OS:** Ubuntu 22.04 or 24.04. **Controller:** any Linux/Windows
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
9. [Contributing](#9-contributing)
10. [Security](#10-security)
11. [Code of Conduct](#11-code-of-conduct)
12. [License](#12-license)

---

## 1. Overview

### Data flow

```
+-----------------------+        SSH        +------------------------+
|  Controller           |  ---------------> |  DUT (server)    |
|                       |                   |                        |
|  pytest tests/        |  <--------------- |  runs Linux tools:     |
|  parses output        |      stdout       |    lspci, dmidecode,   |
|  writes HTML report   |                   |    ipmitool, fio, ...  |
+-----------------------+                   +------------------------+
```

The framework:

1. Loads `config/server_config.yaml` (per-unit values: IPs, credentials,
   factory golden values) merged over `config/common_config.yaml` (shared
   baseline thresholds).
2. Opens a single SSH session to the DUT (optionally through a jump host).
3. Runs the collected tests. Each test executes a small number of shell
   commands on the DUT, parses the output, and asserts against a threshold
   or expected value from config.
4. Emits a self-contained, timestamped HTML report at
   `reports/SFT_<YYYYMMDD_HHMMSS>_SN<mb_serial>.html` and a per-test
   `commands.log` under `reports/logs/run_<timestamp>/`.

### Test categories

| Category | Tests | Marker | Notes |
|---|---|---|---|
| BIOS | 30 | `bios` | Boot, CPU, DIMM, memory, Redfish |
| BMC | 19 | `bmc` | IPMI connectivity, FRU, sensors, power control, Redfish firmware |
| Boot | 10 | `boot` | UEFI boot entries, boot order |
| Compliance | 4 | `compliance` | Standards checks |
| CPU | 21 | `cpu` | Info, frequency, sysbench, stress |
| KVM | 5 | `kvm` | Install/availability probe (no VMs launched) |
| LLM benchmark | 1 | `performance` | Runs a pre-compiled QPC on the Qualcomm AIC (see section 5) |
| Network | 5 | `network` | Interface state, MAC, MTU |
| NUMA | 16 | `numa` | Topology, policies |
| OS | 21 | `os` | Filesystem, info, packages, services, time, USB |
| PCIe | 39 | `pcie` | Devices, switch topology, QAIC health |
| Reset | 3 | `reset` | FLR, system reboot, BMC reboot (disruptive — see section 5) |
| Security | 5 | `security` | AMD SEV, Secure Boot, mokutil |
| Storage | 39 | `storage` | NVMe info + fio IOPS/bandwidth (parametrized per drive) |


---

## 2. Prerequisites

**Controller machine:**

- Python 3.9 or newer
- SSH client
- Network reachability to the DUT (directly or through a jump host)

**DUT (Ubuntu 22.04 or 24.04):**

- SSH server enabled
- Passwordless sudo, or a sudo password set in `server_config.yaml`
- AIC platform software installed under `/opt/qti-aic/` (provides
  `qaic-util` and the QAIC dev libs used by the LLM benchmark)

**Internet access on the DUT is required *only* at initial provisioning time**
— `setup_environment.py` installs packages and downloads Python wheels via
`apt` and `pip`. After provisioning, the DUT can be disconnected from the
network and the test suite runs fully offline.

---

## 3. Installation

**1. Clone the repository:**

```bash
git clone https://github.com/qualcomm/aic-validation-suite.git
cd aic-validation-suite/AI200/SFT
```

**2. Install controller-side Python dependencies:**

```bash
python3 -m pip install -r requirements.txt
```

**3. Edit `config/server_config.yaml`** with your DUT's connection details.
The shipped file uses placeholders (`<set-dut-ip>`, etc.) — see section 6 for
the fields you need to fill in.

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

**Once setup is complete, the DUT no longer needs internet access.** The
factory workflow is: connect DUT to network, run `setup_environment.py`,
disconnect, then run the test suite.

---

## 5. Running the tests

### Full sanity suite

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
runs a pre-compiled QPC on the AIC for inference-throughput measurement.
It does **not** compile a QPC.

Provide the pre-compiled QPC path in `config/server_config.yaml`:

```yaml
llm_benchmark:
  qpc_path: "/path/to/precompiled/qpc"    # null (default) => step 2 skipped
  powerstress_path: "/opt/qti-aic/tools/PowerStress"   # null => step 3 skipped
```

If `qpc_path` is unset or the file is absent, the LLM step is skipped
gracefully — the test still runs Step 1 (QID<->QID bandwidth measurement)
which uses only the DUT's system Python.

---

## 6. Configuration

Two files, merged in order **`common_config.yaml` <- `server_config.yaml`**:

- **`config/common_config.yaml`** — shared server baseline: CPU/memory/storage/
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

Factory golden values (CPU stepping, DIMM count/part/speed, NVMe models,
firmware versions, MAC addresses, CPLD versions) live under `factory:` in
`server_config.yaml` and must match the unit under test. Factory tests
**fail** (not skip) if a golden is absent — this forces explicit
per-unit configuration.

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

---

## 8. Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `SSH connection failed` | Wrong IP/credentials, or DUT not reachable | Verify with `ssh <user>@<ip>` manually; if using a jump host, also verify jump reachability |
| Tests SKIP with "sudo required" | `sudo_password` not set and DUT has no `NOPASSWD` sudoers rule | Set `server.sudo_password` in config, or configure `NOPASSWD` on the DUT |
| Factory tests FAIL with "golden not set" | `factory:` block missing values for this specific unit | Populate `factory.mac`, `factory.firmware`, `factory.storage`, etc. with the unit's actual values (from `ipmitool fru`, `nvme list`, `dmidecode`, etc.) |
| LLM benchmark FAILS with "wheel cache not found" | `setup_environment.py` never ran on this DUT with internet, or the wheel-cache download failed | Reconnect the DUT to the internet, run `python setup_environment.py --skip-apt` |
| LLM benchmark SKIPS step 2 | `llm_benchmark.qpc_path` is unset or the file is absent on the DUT | Set `qpc_path` to a valid path to a pre-compiled QPC on the DUT |
| Reset tests hang or timeout | Slow POST or degraded MHI recovery | Increase `tests.system_reboot.poll_timeout_seconds` (default 2400s / 40 min) and `tests.ai200_pf_flr.mhi_recovery_timeout_seconds` (default 90s) in config |
| HTML report opens but charts are blank | LLM benchmark report uses Chart.js from a CDN; the machine viewing the report has no internet | Tabular data remains readable offline. To view charts, open the report on an internet-connected machine |

---

## 9. Contributing

Contributions are welcome! Please read [CONTRIBUTING.md](CONTRIBUTING.md) before submitting pull requests. Key points:

- Branch off `main`; submit pull requests against `main` at https://github.com/qualcomm/aic-validation-suite
- All commits must carry a DCO sign-off (`git commit -s`)
- New test files must include a `@pytest.mark.tc_id` marker; run `python tools/assign_tc_ids.py` to assign one
- Run `python tools/rewrite_license_header.py --check` to verify license headers before pushing

---

## 10. Security

If you discover a security vulnerability in this framework — particularly one involving credential handling, SSH/Redfish client behaviour, or sensitive data leakage in logs — please read [SECURITY.md](SECURITY.md) for the responsible disclosure process.

**Do not** open a public GitHub issue for unreleased vulnerabilities. Use GitHub's private advisory reporting at https://github.com/qualcomm/aic-validation-suite/security/advisories/new instead.

---

## 11. Code of Conduct

This project follows the [Contributor Covenant Code of Conduct](CODE_OF_CONDUCT.md). By participating, you agree to uphold its standards. Instances of unacceptable behaviour may be reported to the project maintainers via the repository's GitHub Discussions or through the reporting mechanisms described in `CODE_OF_CONDUCT.md`.

---

## 12. License

This project is licensed under the **BSD-3-Clause-Clear** license. See [LICENSE.txt](LICENSE.txt) for the full license text.

```
Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
SPDX-License-Identifier: BSD-3-Clause-Clear
```
