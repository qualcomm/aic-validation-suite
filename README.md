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

## Prerequisites

- Linux-based operating system (Ubuntu 20.04+ or RHEL 8+ recommended)
- Python 3.8 or later
- `git` installed
- Access to a Qualcomm QAIC-equipped server (AI200, AI250, AI300, or compatible platform)
- QAIC SDK installed and configured

## Getting Started

### Clone the Repository

```bash
git clone https://github.com/quic/aic-validation-suite
cd aic-validation-suite
```

### Install Dependencies

```bash
pip install -r requirements.txt
```

### Set Up the Environment

```bash
python setup_environment.py
```

## Quick Start

Run all system functional tests for the AI200 platform:

```bash
cd AI200/SFT
python run_tests.py
```

Run a specific test category:

```bash
python run_tests.py --category hardware
python run_tests.py --category firmware
python run_tests.py --category network
python run_tests.py --category ai_accelerator
```

## Configuration

Test configuration is managed through YAML configuration files located in the `config/` directory
of each platform subdirectory. Edit the configuration file appropriate for your platform before
running tests:

```bash
# Example for AI200
vi AI200/SFT/config/test_config.yaml
```

Key configuration options:

| Option             | Description                              | Default     |
|--------------------|------------------------------------------|-------------|
| `server_ip`        | IP address of the server under test      | `127.0.0.1` |
| `bmc_ip`           | BMC/iDRAC IP address                     | Required    |
| `ssh_user`         | SSH username for server access           | `root`      |
| `qaic_device_ids`  | List of QAIC device IDs to test          | `[0]`       |
| `report_dir`       | Directory for test reports               | `./reports` |

## Running Tests

### Full Validation Suite

```bash
python run_tests.py --all
```

### Selective Test Execution

```bash
# Run only hardware tests
python run_tests.py --category hardware

# Run only LLM performance benchmarks
python run_tests.py --category llm_performance

# Run tests and generate an HTML report
python run_tests.py --all --report html
```

### Test Output

Test results are written to the `reports/` directory. Supported formats include:
- JSON (`reports/results.json`)
- HTML (`reports/report.html`)
- JUnit XML (`reports/junit.xml`)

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
1. Confirm the server IP in the configuration file is correct.
2. Verify SSH service is running on the target server: `systemctl status sshd`
3. Confirm the SSH user credentials and key-based authentication is configured.
4. Check firewall rules: `sudo firewall-cmd --list-all` or `sudo ufw status`

### BMC/Redfish API Errors

**Symptom**: Firmware or BMC tests fail with `Redfish API error` or HTTP 4xx/5xx responses.

**Resolution**:
1. Confirm the BMC IP address and credentials in the configuration file.
2. Test BMC connectivity: `ping <bmc_ip>`
3. Verify the Redfish endpoint: `curl -k https://<bmc_ip>/redfish/v1`
4. Ensure the BMC firmware is at a supported version.

### Python Dependency Errors

**Symptom**: `ModuleNotFoundError` or `ImportError` when running tests.

**Resolution**:
1. Ensure you are using Python 3.8 or later: `python --version`
2. Reinstall dependencies: `pip install --force-reinstall -r requirements.txt`
3. Consider using a virtual environment:
   ```bash
   python -m venv venv
   source venv/bin/activate
   pip install -r requirements.txt
   ```

### Permission Denied Errors

**Symptom**: Tests fail with `Permission denied` when accessing hardware interfaces.

**Resolution**:
1. Run tests with appropriate privileges: `sudo python run_tests.py`
2. Add your user to the required groups: `sudo usermod -aG dialout,video $USER`
3. Verify udev rules are configured for QAIC devices.

### Test Report Not Generated

**Symptom**: Tests complete but no report file is found in `reports/`.

**Resolution**:
1. Verify the `report_dir` path in the configuration file.
2. Ensure the directory exists and is writable: `mkdir -p reports && chmod 755 reports`
3. Check for errors in the test runner log: `cat logs/test_runner.log`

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

SPDX-License-Identifier: BSD 3-Clause Clear License

Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.