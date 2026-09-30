#!/usr/bin/env python3
# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""CI guard for stable test-case IDs (@pytest.mark.tc_id).

Verifies, by static AST analysis of the tests/ tree (no DUT, no pytest run):

  1. PRESENCE  — every test_* function has exactly one tc_id marker.
  2. UNIQUENESS — no tc_id value is used by more than one test.
  3. FORMAT    — every tc_id matches CATEGORY-NNN with a known CATEGORY prefix
                 and a zero-padded 3-digit number.
  4. CATEGORY  — the tc_id prefix matches the test's directory-derived category
                 (e.g. tests/cpu/* must use CPU-### ), so IDs stay meaningful.

Exit 0 if all checks pass, 1 otherwise (suitable for CI / pre-commit).

Usage:
    python tools/check_tc_ids.py
"""
import ast
import os
import re
import sys
from collections import defaultdict

TESTS_ROOT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tests")

_PREFIX_ALIASES = {"llm_performance": "LLM"}
_PAD = 3
_ID_RE = re.compile(r'^([A-Z]+)-(\d{%d,})$' % _PAD)


def _prefix_for(path: str) -> str:
    rel = os.path.relpath(path, TESTS_ROOT)
    top = rel.split(os.sep)[0]
    return _PREFIX_ALIASES.get(top, top.upper())


def _tc_id_of(decorators):
    """Return the tc_id string for a function, or None. Multiple -> raise via sentinel."""
    found = []
    for d in decorators:
        target = d.func if isinstance(d, ast.Call) else d
        if isinstance(target, ast.Attribute) and target.attr == "tc_id":
            if isinstance(d, ast.Call) and d.args and isinstance(d.args[0], ast.Constant):
                found.append(d.args[0].value)
            else:
                found.append("<malformed>")
    return found  # list: 0, 1, or >1 entries


def _test_functions(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            for sub in node.body:
                if isinstance(sub, ast.FunctionDef) and sub.name.startswith("test_"):
                    yield sub
        elif isinstance(node, ast.FunctionDef) and node.name.startswith("test_"):
            parent_is_class = any(
                node in getattr(p, "body", []) for p in ast.walk(tree)
                if isinstance(p, ast.ClassDef)
            )
            if not parent_is_class:
                yield node


def main():
    errors = []
    id_owners = defaultdict(list)   # tc_id -> [ "path::func", ... ]
    total = 0

    test_files = []
    for root, _dirs, files in os.walk(TESTS_ROOT):
        if "__pycache__" in root:
            continue
        for f in sorted(files):
            if f.startswith("test_") and f.endswith(".py"):
                test_files.append(os.path.join(root, f))
    test_files.sort()

    for path in test_files:
        rel = os.path.relpath(path, os.path.dirname(TESTS_ROOT))
        expected_pfx = _prefix_for(path)
        try:
            tree = ast.parse(open(path, encoding="utf-8").read())
        except SyntaxError as exc:
            errors.append(f"{rel}: parse error: {exc}")
            continue

        for fn in _test_functions(tree):
            total += 1
            where = f"{rel}::{fn.name}"
            ids = _tc_id_of(fn.decorator_list)
            if len(ids) == 0:
                errors.append(f"{where}: missing @pytest.mark.tc_id(...)")
                continue
            if len(ids) > 1:
                errors.append(f"{where}: has {len(ids)} tc_id markers (expected 1): {ids}")
                continue
            tc = ids[0]
            if tc == "<malformed>":
                errors.append(f"{where}: tc_id marker has no string literal argument")
                continue
            id_owners[tc].append(where)
            m = _ID_RE.match(tc)
            if not m:
                errors.append(
                    f"{where}: tc_id '{tc}' is not CATEGORY-NNN with a {_PAD}-digit number"
                )
                continue
            if m.group(1) != expected_pfx:
                errors.append(
                    f"{where}: tc_id prefix '{m.group(1)}' does not match the test's "
                    f"category '{expected_pfx}' (from directory)"
                )

    # Uniqueness
    for tc, owners in sorted(id_owners.items()):
        if len(owners) > 1:
            errors.append(f"DUPLICATE tc_id '{tc}' used by {len(owners)} tests: "
                          + ", ".join(owners))

    print(f"Scanned {len(test_files)} files, {total} test functions, "
          f"{len(id_owners)} distinct tc_id(s).")
    if errors:
        print(f"\nFAILED — {len(errors)} issue(s):")
        for e in errors:
            print(f"  ✗ {e}")
        return 1
    print("OK — all tests have unique, well-formed, category-matched tc_id markers.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
