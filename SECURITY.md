# Security Policy — aic-validation-suite

## Overview

The **aic-validation-suite** is a Qualcomm Technologies, Inc. project that provides automated validation testing for server hardware and firmware, including BMC/Redfish interfaces, BIOS configuration, PCIe topology, storage, network, CPU, NUMA, security hardening, and LLM performance benchmarks. Because the suite interacts directly with server management interfaces (Redfish, SSH, IPMI) and handles potentially sensitive system credentials and configuration data, we take security seriously and appreciate responsible disclosure of any vulnerabilities.

---

## Supported Versions

The following versions of the aic-validation-suite receive active security support:

| Version | Supported          |
| ------- | ------------------ |
| Latest (`main` branch) | :white_check_mark: |
| Prior release tags     | :x: (upgrade recommended) |

> **Maintainer action before publication:** Identify the maintained SFT release tags or branches. Do not identify `main` as the sole supported version unless that matches the factory deployment model.

---

## How to Report a Potential Vulnerability

### Public Issues (Released CVEs)

If you would like to report a publicly known issue (for example, one with a released CVE number affecting a dependency such as `paramiko`, `requests`, or `pytest`), please report it as a GitHub issue at https://github.com/qualcomm/aic-validation-suite/issues using the **Security** label. If you have a patch ready, submit it following the same procedure as any other patch as described in [CONTRIBUTING.md](CONTRIBUTING.md).

### Private / Unreleased Vulnerabilities

If you are dealing with a not-yet-released or urgent security issue — particularly one involving:

- Credential exposure or insecure handling of BMC/SSH credentials in configuration files
- Authentication bypass in Redfish client interactions
- Arbitrary command execution via SSH client utilities
- Sensitive data leakage in test logs or generated reports
- Dependency vulnerabilities with active exploits

Please **do not** open a public GitHub issue. Instead, contact us via our Product Security team or use GitHub's private vulnerability reporting feature at https://github.com/qualcomm/aic-validation-suite/security/advisories/new.

Please include the following details when reporting a vulnerability:

- **Description** of the vulnerability and the affected component (e.g., `framework/ssh_client.py`, `framework/redfish_client.py`, configuration handling)
- **Steps to reproduce** the issue
- **Affected versions** or branches
- **Potential impact** (e.g., credential exposure, unauthorized server access, data leakage)
- **Any relevant logs, screenshots, or proof-of-concept code** (redact sensitive credentials before sharing)

---

## Coordinated Disclosure

Security reports will be handled through the approved Qualcomm vulnerability-management process. This document does not promise project-specific acknowledgement, update, or remediation service levels.

> **Maintainer action before publication:** Confirm the confidential reporting channel, monitoring ownership, and whether GitHub Private Vulnerability Reporting is enabled. Replace generic references to a Product Security team with the approved contact path.

---

## Security Best Practices for Framework Users

When deploying and using the aic-validation-suite, follow these security guidelines:

### Credential Management
- **Never** commit credentials (BMC passwords, SSH keys, API tokens) directly into `config/server_config.yaml` or any configuration file tracked by version control.
- Use environment variables or a secrets manager to supply credentials at runtime.
- Rotate BMC and SSH credentials regularly, especially after validation runs on shared lab infrastructure.

### Network Security
- Run the framework only on isolated, trusted lab networks. The Redfish and SSH clients communicate with server management interfaces that should not be exposed to untrusted networks.
- Use HTTPS (TLS) for all Redfish API connections. Do not disable TLS certificate verification in production environments.
- Restrict SSH access to the minimum required user accounts with least-privilege permissions.

### Log and Report Handling
- Test logs (`logs/`) and generated reports (`reports/`) may contain sensitive system information (firmware versions, hardware identifiers, network topology). Treat these files as confidential and do not share them publicly.
- Apply appropriate file system permissions to the `logs/` and `reports/` directories.

### Dependency Management
- Regularly audit and update Python dependencies listed in `requirements.txt` using tools such as `pip-audit` or `safety`.
- Pin dependency versions in production deployments to avoid unintended upgrades that may introduce vulnerabilities.

---

## Scope

This security policy applies to the aic-validation-suite source code (under `AI200/SFT/`), including:

- `framework/` — core SSH, Redfish, and utility modules
- `tests/` — all test modules (BIOS, BMC, boot, compliance, CPU, KVM, LLM performance, network, NUMA, OS, PCIe, reset, security, storage)
- `scripts/` — benchmark and monitoring scripts
- `config/` — configuration file templates
- `tools/` — developer tooling

Third-party dependencies are governed by their respective security policies. Please report dependency vulnerabilities directly to the upstream maintainers and also notify us so we can update our `requirements.txt` accordingly.

---

## Contact

For security-related inquiries:

- **GitHub Security Advisories** (preferred): https://github.com/qualcomm/aic-validation-suite/security/advisories/new
- **GitHub Issues** (public CVEs only): https://github.com/qualcomm/aic-validation-suite/issues

Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.

