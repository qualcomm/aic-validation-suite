# Contributing to the Server Validation Framework

Hi there! We're thrilled that you'd like to contribute to this project. Your help is essential for keeping the AI200 Server Validation Framework great and for making it better.

This document covers everything you need to know to contribute effectively: setting up your development environment, branching strategy, commit conventions, pull request process, code review expectations, and testing requirements.

---

## Table of Contents

1. [Code of Conduct](#1-code-of-conduct)
2. [License](#2-license)
3. [Development Environment Setup](#3-development-environment-setup)
4. [Branching Strategy](#4-branching-strategy)
5. [Submitting a Pull Request](#5-submitting-a-pull-request)
6. [Commit Message Conventions](#6-commit-message-conventions)
7. [Code Style and Quality](#7-code-style-and-quality)
8. [Testing Requirements](#8-testing-requirements)
9. [Adding or Modifying Tests](#9-adding-or-modifying-tests)
10. [Security Analysis of Pull Requests](#10-security-analysis-of-pull-requests)
11. [Code Review Expectations](#11-code-review-expectations)

---

## 1. Code of Conduct

Please read and follow our [Code of Conduct](CODE_OF_CONDUCT.md). By participating in this project, you agree to abide by its terms.

---

## 2. License

By contributing to this project, you agree that your contributions will be licensed under the [Apache License 2.0](LICENSE.txt) as used by this project. Please read the license before submitting your first contribution.

All source files must carry the standard Qualcomm copyright and SPDX license header:

```python
# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: Apache-2.0
```

Use the provided tool to apply or verify license headers across the codebase:

```bash
python tools/rewrite_license_header.py --check   # verify headers
python tools/rewrite_license_header.py           # apply missing headers
```

---

## 3. Development Environment Setup

### Prerequisites

- Python 3.9 or newer
- Git
- SSH access to an AI200 DUT (Device Under Test) for integration testing
- Network reachability to the DUT's BMC (for Redfish/IPMI tests)

### Steps

**1. Fork and clone the repository:**

```bash
git clone https://github.com/<username>/aic-validation-suite.git
cd aic-validation-suite/AI200/SFT
```

**2. Create and activate a virtual environment:**

```bash
python3 -m venv .venv
source .venv/bin/activate        # Linux / macOS
.venv\Scripts\activate           # Windows
```

**3. Install controller-side Python dependencies:**

```bash
pip install -r requirements.txt
```

**4. Install development and linting dependencies:**

```bash
pip install -r requirements/lint.txt    # if present, otherwise:
pip install pre-commit flake8 black isort pytest
```

**5. Install and enable pre-commit hooks** (formatting, lint, license headers, and DCO sign-off):

```bash
pre-commit install
```

**6. Add the upstream remote** to make it easier to keep your branches up-to-date:

```bash
git remote add upstream https://github.com/qualcomm/aic-validation-suite.git
```

**7. Verify test collection** (no DUT required for collection):

```bash
python -m pytest --collect-only -q
```

Expected result: test collection completes without errors. Do not enforce a fixed test count in this guide.

**8. Configure a DUT for integration testing** by editing `config/server_config.yaml` with your server's connection details. See the [README](README.md) for full configuration instructions.

---

## 4. Branching Strategy

In general, contributors should develop on branches based off of `main` and pull requests should be made against `main`.

- **`main`** — default integration branch, subject to the configured branch-protection and release process.
- **Feature branches** — named `feature/<short-description>` (e.g., `feature/add-nvme-wear-test`).
- **Bug fix branches** — named `fix/<short-description>` (e.g., `fix/redfish-timeout-handling`).
- **Test category branches** — named `tests/<category>/<description>` (e.g., `tests/pcie/add-bifurcation-check`).
- **Documentation branches** — named `docs/<description>` (e.g., `docs/update-contributing-guide`).

Create a new branch based on `main`:

```bash
git checkout -b feature/<my-branch-name> main
```

Keep your branch up-to-date with upstream:

```bash
git pull --rebase upstream main
```

---

## 5. Submitting a Pull Request

1. **Read** our [Code of Conduct](CODE_OF_CONDUCT.md) and [License](LICENSE.txt).

2. **Fork and clone** the repository (see [Section 3](#3-development-environment-setup)).

3. **Create a new branch** based on `main`:

   ```bash
   git checkout -b feature/<my-branch-name> main
   ```

   > **Note:** The server validation framework lives under `AI200/SFT/` within the `aic-validation-suite` monorepo. All paths in this guide are relative to that subdirectory.

4. **Make your changes**, add tests, and ensure all tests pass (see [Section 8](#8-testing-requirements)).

5. **Verify license headers** on any new files you created:

   ```bash
   python tools/rewrite_license_header.py --check
   ```

6. **Verify test case IDs** are correctly assigned if you added new test functions:

   ```bash
   python tools/check_tc_ids.py
   python tools/assign_tc_ids.py   # auto-assign missing IDs if needed
   ```

7. **Commit your changes** using the DCO sign-off (see [Section 6](#6-commit-message-conventions)):

   ```bash
   git commit -s -m "tests(pcie): add bifurcation mode validation test"
   ```

8. **Sync with upstream** before pushing:

   ```bash
   git pull --rebase upstream main
   ```

9. **Push to your fork:**

   ```bash
   git push -u origin feature/<my-branch-name>
   ```

10. **Open a pull request** from your branch to `main` at https://github.com/qualcomm/aic-validation-suite. Fill in the PR template, including:
    - A clear description of what the change does and why
    - The test category and test IDs affected (if applicable)
    - Whether the change requires a live DUT to validate
    - Any configuration changes required in `server_config.yaml` or `common_config.yaml`

11. **Respond to review feedback** promptly and update your branch as needed.

---

## 6. Commit Message Conventions

We use a structured commit message format to keep the project history readable and to support automated changelog generation.

### Format

```
<type>(<scope>): <short summary>

[optional body]

[optional footer(s)]
Signed-off-by: Your Name <your.email@example.com>
```

### Types

| Type | When to use |
|------|-------------|
| `feat` | A new test, feature, or capability |
| `fix` | A bug fix in framework code or a test |
| `tests` | Changes to test logic without adding new tests |
| `refactor` | Code restructuring with no behavior change |
| `docs` | Documentation changes only |
| `config` | Changes to `server_config.yaml` or `common_config.yaml` templates |
| `ci` | CI/CD pipeline changes |
| `chore` | Maintenance tasks (dependency updates, license headers, etc.) |

### Scopes

Use the test category or module name as the scope: `bios`, `bmc`, `boot`, `compliance`, `cpu`, `kvm`, `llm`, `network`, `numa`, `os`, `pcie`, `reset`, `security`, `storage`, `framework`, `scripts`, `tools`, `config`, `docs`.

### Examples

```
feat(storage): add NVMe wear-level threshold validation

Adds TC STORAGE-040 to check NVMe percentage-used against the
configured wear threshold in common_config.yaml.

Signed-off-by: Jane Doe <jane.doe@example.com>
```

```
fix(framework): handle SSH connection timeout on slow BMC reboot

Increases the default reconnect retry window and adds exponential
backoff to ssh_client.py to prevent false failures during BMC reboot
tests.

Fixes #42
Signed-off-by: John Smith <john.smith@example.com>
```

### DCO Sign-Off

All commits must be signed off using the Developer Certificate of Origin (DCO). You can attest to the DCO by committing with the `-s` or `--signoff` option:

```bash
git commit -s -m "feat(cpu): add CPU governor validation test"
```

This appends `Signed-off-by: Your Name <your.email@example.com>` to the commit message, certifying that you have the right to submit the contribution under the project's license.

---

## 7. Code Style and Quality

### Python Style

- Follow **PEP 8** for all Python code.
- Use **`black`** for code formatting (line length: 100 characters).
- Use **`isort`** for import ordering.
- Use **`flake8`** for linting.

Run all formatters and linters before committing:

```bash
black --line-length 100 .
isort .
flake8 --max-line-length 100 .
```

Pre-commit hooks will enforce these automatically if installed (see [Section 3](#3-development-environment-setup)).

### Framework Code (`framework/`)

- Keep `ssh_client.py`, `redfish_client.py`, `config_loader.py`, and `utils.py` free of test-specific logic.
- All SSH commands executed on the DUT must go through `SSHClient.run_command()` — do not open raw subprocess calls from test files.
- Handle connection errors and command timeouts gracefully; raise descriptive exceptions rather than returning `None`.
- Do not hardcode IP addresses, credentials, or hardware-specific values in framework code. All such values must come from the config system.

### Test Code (`tests/`)

- Each test function must have a `@pytest.mark.tc_id("CATEGORY-NNN")` marker with a unique, stable ID.
- Each test function must have a `@pytest.mark.server_sanity` marker (or the appropriate category marker) to be included in the standard suite.
- Test functions must be deterministic and idempotent — running the same test twice on the same DUT must produce the same result.
- Avoid side effects that persist beyond the test function (e.g., do not leave modified BIOS settings, changed network configurations, or running processes on the DUT).
- Disruptive tests (resets, reboots, power cycles) must be placed in `tests/reset/` and marked with `@pytest.mark.reset` so they can be excluded with `-m "not reset"`.

### Configuration

- Do not add new required fields to `server_config.yaml` without providing a sensible default in `common_config.yaml` or documenting the field clearly in the README.
- Factory golden values (MAC addresses, firmware versions, serial numbers) belong under the `factory:` key in `server_config.yaml` and must never be hardcoded in test files.

---

## 8. Testing Requirements

### Before Submitting a PR

All pull requests must satisfy the following requirements:

#### 1. Test Collection Passes

```bash
python -m pytest --collect-only -q
```

Test collection must complete without errors. Test counts may change as tests are added, removed, split, or consolidated.

#### 2. License Headers Present

```bash
python tools/rewrite_license_header.py --check
```

All Python source files must carry the Qualcomm copyright and SPDX header.

#### 3. Test Case IDs Are Valid

```bash
python tools/check_tc_ids.py
```

No duplicate or missing `tc_id` markers are permitted.

#### 4. Linting Passes

```bash
flake8 --max-line-length 100 framework/ tests/ scripts/ tools/
```

#### 5. Framework Unit Tests Pass (if applicable)

If your change modifies `framework/` code, run any available unit tests:

```bash
python -m pytest tests/ -m "not server_sanity" -v
```

#### 6. Integration Tests on a Live DUT (for test changes)

If your PR adds or modifies test logic in `tests/`, you are expected to run the affected test category against a live AI200 DUT and include the results (pass/fail summary) in the PR description. At minimum, run:

```bash
python -m pytest tests/<category>/ -v
```

If you do not have access to a DUT, clearly state this in the PR description. A maintainer with DUT access will validate the change before merging.

### Running the Full Suite

```bash
python -m pytest -m server_sanity -v
```

To skip disruptive reset/reboot tests:

```bash
python -m pytest -m "server_sanity and not reset" -v
```

---

## 9. Adding or Modifying Tests

### Adding a New Test

1. Place the test file in the appropriate category directory under `tests/` (e.g., `tests/storage/test_nvme_wear.py`).
2. Add the `__init__.py` file to the directory if it does not already exist.
3. Decorate each test function with:
   ```python
   @pytest.mark.tc_id("CATEGORY-NNN")
   @pytest.mark.server_sanity
   @pytest.mark.<category>
   ```
4. Run `python tools/assign_tc_ids.py` to auto-assign the next available ID in the category sequence.
5. Add the corresponding threshold or expected value to `config/common_config.yaml` (shared baseline) or document it as a per-unit factory value in `config/server_config.yaml`.
6. Update the test category table in `README.md` with the new test count.

### Adding a New Test Category

1. Create a new directory under `tests/` (e.g., `tests/thermal/`).
2. Add `__init__.py` to the new directory.
3. Choose a new category prefix (e.g., `THERMAL`) and register it in `tools/assign_tc_ids.py`.
4. Add a new pytest marker for the category in `pytest.ini`.
5. Document the new category in `README.md`.

### Modifying Existing Tests

- If a test's assertion logic changes (e.g., a new threshold), update the corresponding value in `common_config.yaml` rather than hardcoding it.
- If a test's `tc_id` must change (rare), update `tools/assign_tc_ids.py` and run `python tools/check_tc_ids.py` to verify no conflicts.
- Do not remove `tc_id` markers from existing tests — this breaks traceability in generated HTML reports.

---

## 10. Security Analysis of Pull Requests

To maintain the security and integrity of this project, pull requests are scanned using the security checks configured and enabled for the repository to detect insecure coding patterns and potential security flaws.

- **Static Analysis with Semgrep**: We use Semgrep to perform lightweight, fast static analysis on every PR. This helps identify risky code patterns — such as hardcoded credentials, insecure SSH options, or unsafe subprocess usage — early in the development process.
- **Contributor Responsibility**: If any issues are flagged, contributors are expected to resolve them before the PR can be merged.
- **Continuous Improvement**: Our Semgrep ruleset evolves over time to reflect best practices and emerging security concerns specific to server management tooling.

By submitting a PR, you agree to participate in this process and help us keep the project secure for everyone.

---

## 11. Code Review Expectations

Here are a few things you can do that will increase the likelihood of your pull request being accepted:

- **Follow the existing style** where possible (PEP 8, `black` formatting, existing test patterns).
- **Write tests** for any new framework functionality. New test categories must include at least one passing test against a real DUT.
- **Keep your change as focused as possible.** If you want to make multiple independent changes, please consider submitting them as separate pull requests.
- **Write a good commit message** following the conventions in [Section 6](#6-commit-message-conventions).
- **Arrange a discussion** with other developers before starting large features, new test categories, architecture changes, or modifications to the core framework (`framework/`). Open a GitHub issue or discussion thread first. PR reviews will go much faster when there are no surprises.
- **Be responsive** to review comments. PRs that are not updated within 30 days of review feedback may be closed.
- **Do not force-push** to a branch that has an open PR unless explicitly asked to do so by a reviewer.

Review timing depends on maintainer availability and project priorities. This guide does not promise a fixed review SLA.

---

Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
