<!--
SPDX-FileCopyrightText: Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
SPDX-License-Identifier: BSD 3-Clause Clear License
-->

# Contributing to AIC Validation Suite

Thank you for your interest in contributing to the AIC Validation Suite! This document provides
guidelines for contributing to this project.

## Table of Contents

- [Code of Conduct](#code-of-conduct)
- [How to Contribute](#how-to-contribute)
  - [Reporting Bugs](#reporting-bugs)
  - [Suggesting Enhancements](#suggesting-enhancements)
  - [Submitting Pull Requests](#submitting-pull-requests)
- [Development Guidelines](#development-guidelines)
  - [Coding Standards](#coding-standards)
  - [License Headers](#license-headers)
  - [Commit Message Format](#commit-message-format)
  - [Testing Requirements](#testing-requirements)
- [License](#license)

## Code of Conduct

This project adheres to the [Contributor Covenant Code of Conduct](CODE_OF_CONDUCT.md). By
participating, you are expected to uphold this code. Please report unacceptable behavior to the
project maintainers.

## How to Contribute

### Reporting Bugs

Before submitting a bug report:

1. Check the [issue tracker](https://github.com/quic/aic-validation-suite/issues) to see if the
   issue has already been reported.
2. If not, open a new issue with a clear title and description.
3. Include the following information:
   - Platform (e.g., AI200, AI250, AI300)
   - Operating system and version
   - QAIC SDK version
   - Steps to reproduce the issue
   - Expected versus actual behavior
   - Relevant log output or error messages

### Suggesting Enhancements

Enhancement suggestions are tracked as GitHub issues. When creating an enhancement request:

1. Use a clear, descriptive title.
2. Describe the proposed enhancement and the motivation for it.
3. Explain the current behavior and how the enhancement would improve it.
4. Note which platforms (AI200, AI250, AI300, or future) the enhancement applies to.

### Submitting Pull Requests

1. **Fork** the repository and create a feature branch from `main`:
   ```bash
   git checkout -b feature/your-feature-name
   ```

2. **Make your changes**, following the [Development Guidelines](#development-guidelines).

3. **Write or update tests** for any new functionality.

4. **Ensure all tests pass**:
   ```bash
   python run_tests.py --all
   ```

5. **Commit your changes** with a descriptive commit message (see
   [Commit Message Format](#commit-message-format)).

6. **Push** your branch to your fork:
   ```bash
   git push origin feature/your-feature-name
   ```

7. **Open a Pull Request** against the `main` branch of the upstream repository.

8. Respond to any code review feedback promptly.

## Development Guidelines

### Coding Standards

- Follow [PEP 8](https://www.python.org/dev/peps/pep-0008/) for Python code.
- Use descriptive variable and function names.
- Add docstrings to all public functions, classes, and modules.
- Keep functions focused and concise (prefer small, reusable functions).
- Avoid hard-coding platform-specific values (AI200, AI250, etc.) in shared code; use
  configuration files or parameters instead to ensure the suite scales to future platforms.

### License Headers

All new source files must include an SPDX license header at the top of the file:

**Python files:**
```python
# SPDX-FileCopyrightText: Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD 3-Clause Clear License
```

**Shell scripts:**
```bash
# SPDX-FileCopyrightText: Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD 3-Clause Clear License
```

**YAML files:**
```yaml
# SPDX-FileCopyrightText: Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD 3-Clause Clear License
```

### Commit Message Format

Use a clear, descriptive commit message:

```
<type>: <short summary> (50 characters or less)

<optional longer description explaining WHY the change was made,
not WHAT was changed (that is visible in the diff). Wrap at 72
characters.>
```

Accepted `<type>` values:

| Type       | Description                                              |
|------------|----------------------------------------------------------|
| `feat`     | A new feature or test case                               |
| `fix`      | A bug fix                                                |
| `docs`     | Documentation-only changes                               |
| `refactor` | Code restructuring without behavioral change             |
| `test`     | Adding or updating tests                                 |
| `chore`    | Maintenance tasks (dependency updates, CI changes, etc.) |

Example:

```
feat: add PCIe bandwidth validation test for AI300

Add a new test case that measures PCIe Gen5 x16 bandwidth using the
standard loopback DMA pattern. Validates against the minimum
specification threshold defined in the platform test plan.
```

### Testing Requirements

- New test cases must include:
  - A clear test description (docstring or comment)
  - Pass/fail criteria
  - Cleanup logic to restore system state after test execution
- All tests must be idempotent (safe to run multiple times).
- Platform-specific tests should be placed in the appropriate platform subdirectory
  (e.g., `AI200/SFT/` for AI200-specific tests).
- Tests that apply to all platforms should be placed in a shared directory.

## License

By contributing to this project, you agree to license your contributions under the
BSD 3-Clause Clear License. **Contributors retain copyright ownership of their own contributions.**

The copyright notice for new contributions from external contributors should reflect the
contributor's own copyright (e.g., their employer or themselves), not Qualcomm Technologies.

This project is licensed under the BSD 3-Clause Clear License. See [LICENSE.txt](LICENSE.txt)
for the full license text.

SPDX-License-Identifier: BSD 3-Clause Clear License