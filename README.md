# AIC Validation Suite

A comprehensive validation and testing framework for Qualcomm AI Compute (QAIC) server platforms
(AI200, AI250, AI300, and future platforms).

## Overview

The AIC Validation Suite provides a structured approach to validating Qualcomm QAIC server
platform hardware and software stacks. It includes automated test cases for hardware components,
firmware, operating system configuration, network interfaces, and AI accelerator functionality.

## Features

- **Hardware Validation**: CPU, memory, storage, and PCIe device verification
- **Firmware Testing**: BIOS/UEFI and BMC firmware validation
- **OS Validation**: Operating system configuration and compliance checks
- **Network Testing**: Interface configuration and connectivity validation
- **AI Accelerator Tests**: QAIC device detection, initialization, and performance benchmarks
- **LLM Performance**: Large Language Model inference benchmarks and validation
- **Security Checks**: Basic security configuration validation

## Repository Structure

```
aic-validation-suite/
├── AI200/                    # Platform-specific test cases (AI200)
│   └── SFT/                  # System Functional Tests
├── CODE_OF_CONDUCT.md        # Community guidelines
├── CONTRIBUTING.md           # Contribution guidelines
├── LICENSE.txt               # License information
├── README.md                 # This file
└── SECURITY.md               # Security policy
```

For full setup and usage documentation, see **[AI200/SFT/README.md](AI200/SFT/README.md)**.

## Prerequisites

- Linux-based operating system (Ubuntu 22.04 or 24.04 recommended)
- Python 3.9 or later
- `git` installed
- Access to a Qualcomm QAIC-equipped server (AI200, AI250, AI300, or compatible platform)
- QAIC SDK installed and configured under `/opt/qti-aic/` on the DUT

## Getting Started

### Clone the Repository

```bash
git clone https://github.com/qualcomm/aic-validation-suite
cd aic-validation-suite/AI200/SFT
```

### Install Dependencies

```bash
pip install -r requirements.txt
```

### Configure the DUT

Edit `config/server_config.yaml` with your server's connection details:

```yaml
server:
  ip: "<set-dut-ip>"
  ssh_user: "user"
  ssh_password: null        # or set ssh_key_file
  sudo_password: null       # or configure NOPASSWD sudo on the DUT

bmc:
  ip: "<set-bmc-ip>"
  username: "root"
  password: null

network:
  interfaces:
    - "<set-nic-name>"      # e.g. enx00e04c534798 — from `ip link` on the DUT
```

### Set Up the DUT Environment

Run once from the controller while the DUT has internet access:

```bash
python3 setup_environment.py
```

## Quick Start

Run all 218 system functional tests for the AI200 platform:

```bash
python3 -m pytest -m server_sanity -v
```

Skip disruptive reset/reboot tests:

```bash
python3 -m pytest -m "server_sanity and not reset and not reboot" -v
```

Run a specific test category using pytest markers:

```bash
python3 -m pytest -m cpu -v
python3 -m pytest -m bmc -v
python3 -m pytest -m storage -v
python3 -m pytest -m pcie -v
```

## Configuration

Test configuration is managed through two YAML files in `AI200/SFT/config/`:

- **`common_config.yaml`** — shared AI200 baseline thresholds and benchmark parameters.
  Rarely edited.
- **`server_config.yaml`** — per-unit values: server IPs, credentials, and factory golden
  values. Edit this file when onboarding a new server.

Key configuration options in `server_config.yaml`:

| Option                  | Description                                      | Default     |
|-------------------------|--------------------------------------------------|-------------|
| `server.ip`             | IP address of the server under test              | Required    |
| `bmc.ip`                | BMC IP address                                   | Required    |
| `server.ssh_user`       | SSH username for server access                   | `user`      |
| `server.sudo_password`  | Sudo password (or configure NOPASSWD on the DUT) | `null`      |
| `network.interfaces`    | List of NIC names to test (from `ip link`)       | Required    |

## Running Tests

### Full Validation Suite

```bash
python3 -m pytest -m server_sanity -v
```

### Selective Test Execution

```bash
# Run only CPU tests
python3 -m pytest -m cpu -v

# Run only LLM performance benchmarks
python3 -m pytest tests/llm_performance/ -v

# Run tests and generate a self-contained HTML report
python3 -m pytest -m server_sanity --html=reports/report.html --self-contained-html -v
```

### Run by Stable Test ID

Every test carries a `@pytest.mark.tc_id("CATEGORY-NNN")` marker:

```bash
python3 -m pytest --tc CPU-002                 # single test
python3 -m pytest --tc CPU-002,STORAGE-015     # comma list
python3 -m pytest --tc CPU-001..CPU-010        # range
```

### Test Output

Test results are written to the `reports/` directory as a self-contained HTML report:

- `reports/SFT_<YYYYMMDD_HHMMSS>_SN<mb_serial>.html` — full report with pass/fail badges,
  DUT info panel, per-test criteria, and captured command output
- `reports/logs/run_<timestamp>/<test>/commands.log` — full SSH command transcript per test

## Troubleshooting

### QAIC Device Not Detected

**Symptom**: Tests fail with `QAIC device not found` or `No QAIC devices enumerated`.

**Resolution**:
1. Verify the QAIC card is physically seated and powered.
2. Check PCIe enumeration: `lspci | grep -i qualcomm`
3. Confirm the QAIC driver is loaded: `lsmod | grep qaic`
4. Reload the driver if necessary: `sudo modprobe -r qaic && sudo modprobe qaic`
5. Review dmesg output: `dmesg | grep -i qaic`

### SSH Connection Failures

**Symptom**: Tests fail with `SSH connection refused` or `Authentication failed`.

**Resolution**:
1. Confirm the server IP in `config/server_config.yaml` is correct.
2. Verify SSH service is running on the target server: `systemctl status sshd`
3. Confirm the SSH user credentials or key-based authentication is configured.
4. Check firewall rules: `sudo ufw status`

### BMC/Redfish API Errors

**Symptom**: Firmware or BMC tests fail with `Redfish API error` or HTTP 4xx/5xx responses.

**Resolution**:
1. Confirm the BMC IP address and credentials in `config/server_config.yaml`.
2. Test BMC connectivity: `ping <bmc_ip>`
3. Verify the Redfish endpoint: `curl -k https://<bmc_ip>/redfish/v1`
4. Ensure the BMC firmware is at a supported version.

### Python Dependency Errors

**Symptom**: `ModuleNotFoundError` or `ImportError` when running tests.

**Resolution**:
1. Ensure you are using Python 3.9 or later: `python3 --version`
2. Reinstall dependencies: `pip install --force-reinstall -r requirements.txt`
3. Consider using a virtual environment:
   ```bash
   python3 -m venv venv
   source venv/bin/activate
   pip install -r requirements.txt
   ```

### Permission Denied on DUT

**Symptom**: Tests fail with `Permission denied` when accessing hardware interfaces on the DUT.

**Resolution**:
1. Set `server.sudo_password` in `config/server_config.yaml`, or configure `NOPASSWD` sudo
   for the SSH user on the DUT. The test runner itself does not need to be run with sudo —
   privilege escalation is handled over SSH using the configured sudo password.

### Test Report Not Generated

**Symptom**: Tests complete but no report file is found in `reports/`.

**Resolution**:
1. Pass `--html=reports/report.html --self-contained-html` on the pytest command line.
2. Ensure the `reports/` directory exists and is writable: `mkdir -p reports`

## Contributing

We welcome contributions! Please read [CONTRIBUTING.md](CONTRIBUTING.md) for guidelines on how to
submit bug reports, feature requests, and pull requests.

## Code of Conduct

This project follows the [Contributor Covenant Code of Conduct](CODE_OF_CONDUCT.md). By
participating, you are expected to uphold this code.

## Security

For information about reporting security vulnerabilities, see [SECURITY.md](SECURITY.md).

## License

This project is licensed under the BSD 3-Clause Clear License.
See [LICENSE.txt](LICENSE.txt) for the full license text.

SPDX-License-Identifier: BSD-3-Clause-Clear

Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
