#!/usr/bin/env python3
# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""Bootstrap stable per-test ``@pytest.mark.tc_id("CATEGORY-NNN")`` markers.

One-time (idempotent) helper that walks the ``tests/`` tree and assigns each
test function a stable test-case ID derived from the test's **directory**
(which is the canonical category), zero-padded to three digits, sequenced in
source order within that category across files (files visited in sorted path
order, tests in definition order).

The ID is injected as a decorator immediately above the test function (above
any existing markers), matching the indentation of the ``def``.  Tests that
already carry a ``tc_id`` marker are left untouched, so re-running this script
only fills in newly-added tests — existing IDs never shift.

Usage:
    python tools/assign_tc_ids.py            # apply in place
    python tools/assign_tc_ids.py --dry-run  # show what would change, write nothing

Category → prefix mapping is the uppercased directory name, with one alias:
    llm_performance -> LLM
"""
import argparse
import ast
import os
import sys

TESTS_ROOT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tests")

# Directory name -> TC prefix. Default is the uppercased directory; override here.
_PREFIX_ALIASES = {
    "llm_performance": "LLM",
}

_PAD = 3  # zero-pad width: CPU-007


def _prefix_for(path: str) -> str:
    """Return the TC prefix for a test file based on its first dir under tests/."""
    rel = os.path.relpath(path, TESTS_ROOT)
    top = rel.split(os.sep)[0]
    return _PREFIX_ALIASES.get(top, top.upper())


def _has_tc_id(decorators) -> bool:
    """True if any decorator is pytest.mark.tc_id(...)."""
    for d in decorators:
        # Match @pytest.mark.tc_id("...") -> Call(func=Attribute(attr='tc_id'))
        target = d.func if isinstance(d, ast.Call) else d
        if isinstance(target, ast.Attribute) and target.attr == "tc_id":
            return True
    return False


def _test_functions(tree: ast.AST):
    """Yield test_* FunctionDef nodes (top-level and inside classes), in source order."""
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            for sub in node.body:
                if isinstance(sub, ast.FunctionDef) and sub.name.startswith("test_"):
                    yield sub
        elif isinstance(node, ast.FunctionDef) and node.name.startswith("test_"):
            # top-level test function not nested in a class
            parent_is_class = any(
                node in getattr(p, "body", []) for p in ast.walk(tree)
                if isinstance(p, ast.ClassDef)
            )
            if not parent_is_class:
                yield node


def process_file(path: str, counters: dict, dry_run: bool) -> list:
    """Inject tc_id markers into one file. Returns list of (id, func) added."""
    src = open(path, encoding="utf-8").read()
    lines = src.splitlines(keepends=True)
    try:
        tree = ast.parse(src)
    except SyntaxError as exc:
        print(f"  SKIP (parse error): {path}: {exc}")
        return []

    prefix = _prefix_for(path)
    # Collect insertions as (decorator_line_index, indent, text) without mutating
    # line numbers until we apply bottom-up.
    insertions = []
    added = []
    # Gather test functions in source order (sorted by lineno for determinism)
    funcs = sorted(_test_functions(tree), key=lambda n: n.lineno)
    for fn in funcs:
        if _has_tc_id(fn.decorator_list):
            continue
        counters[prefix] = counters.get(prefix, 0) + 1
        tc = f"{prefix}-{counters[prefix]:0{_PAD}d}"
        # Insertion point: the line of the topmost decorator if any, else the def line.
        if fn.decorator_list:
            anchor_lineno = min(d.lineno for d in fn.decorator_list)
        else:
            anchor_lineno = fn.lineno
        anchor_idx = anchor_lineno - 1  # 0-based
        indent = len(lines[anchor_idx]) - len(lines[anchor_idx].lstrip())
        deco = " " * indent + f'@pytest.mark.tc_id("{tc}")\n'
        insertions.append((anchor_idx, deco))
        added.append((tc, fn.name))

    if not insertions:
        return []

    if not dry_run:
        # Apply bottom-up so earlier indices stay valid.
        for idx, deco in sorted(insertions, key=lambda x: x[0], reverse=True):
            lines.insert(idx, deco)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("".join(lines))
    return added


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true",
                    help="Report what would change without writing files")
    args = ap.parse_args()

    if not os.path.isdir(TESTS_ROOT):
        print(f"tests/ not found at {TESTS_ROOT}", file=sys.stderr)
        return 2

    test_files = []
    for root, _dirs, files in os.walk(TESTS_ROOT):
        if "__pycache__" in root:
            continue
        for f in sorted(files):
            if f.startswith("test_") and f.endswith(".py"):
                test_files.append(os.path.join(root, f))
    test_files.sort()

    counters: dict = {}
    total_added = 0
    for path in test_files:
        added = process_file(path, counters, args.dry_run)
        if added:
            total_added += len(added)
            rel = os.path.relpath(path, os.path.dirname(TESTS_ROOT))
            print(f"{rel}:")
            for tc, name in added:
                print(f"    {tc:<14} {name}")

    verb = "Would assign" if args.dry_run else "Assigned"
    print(f"\n{verb} {total_added} tc_id marker(s) across {len(test_files)} files.")
    if counters:
        print("Per-category counts:")
        for pfx in sorted(counters):
            print(f"    {pfx:<10} {counters[pfx]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
