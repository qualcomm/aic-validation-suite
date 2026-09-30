#!/usr/bin/env python3
# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""Rewrite the legacy "Confidential and Proprietary" file header to the
public SPDX BSD-3-Clause-Clear form across the repository.

Handles two comment styles:

  * ``#`` line comments (Python, YAML, .gitignore, pytest.ini, requirements.txt).
    Detects an optional ``#!/usr/bin/env`` (or ``#!``) shebang on line 1 and
    preserves it.

  * ``<!-- ... -->`` block comments (README.md, USER_GUIDE.html).

Idempotent — a file already carrying the new header is left untouched.

Usage:
    python tools/rewrite_license_header.py            # apply rewrite in-place
    python tools/rewrite_license_header.py --check    # exit 1 if any file
                                                      # still carries the old
                                                      # header (CI guard)
"""
import argparse
import os
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKIP_DIRS = {".git", "__pycache__", "reports", ".venv", "venv"}

OLD_HASH = (
    "# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.\n"
    "# All rights reserved.\n"
    "# Confidential and Proprietary - Qualcomm Technologies, Inc.\n"
)
NEW_HASH = (
    "# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.\n"
    "#\n"
    "# SPDX-License-Identifier: BSD-3-Clause-Clear\n"
)

OLD_HTML = (
    "<!--\n"
    "  Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.\n"
    "  All rights reserved.\n"
    "  Confidential and Proprietary - Qualcomm Technologies, Inc.\n"
    "-->\n"
)
NEW_HTML = (
    "<!--\n"
    "  Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.\n"
    "\n"
    "  SPDX-License-Identifier: BSD-3-Clause-Clear\n"
    "-->\n"
)

def _rewrite_hash(text: str) -> str:
    """Replace the 3-line ``#``-comment header, preserving a shebang if any."""
    shebang = ""
    body = text
    if body.startswith("#!"):
        nl = body.find("\n")
        if nl != -1:
            shebang = body[: nl + 1]
            body = body[nl + 1 :]
    if body.startswith(OLD_HASH):
        return shebang + NEW_HASH + body[len(OLD_HASH) :]
    return None


def _rewrite_html(text: str) -> str:
    """Replace the 5-line ``<!-- ... -->`` header block. Handles an optional
    leading ``<!DOCTYPE ...>`` line (which precedes the comment in HTML files
    like USER_GUIDE.html)."""
    doctype = ""
    body = text
    if body.lower().startswith("<!doctype"):
        nl = body.find("\n")
        if nl != -1:
            doctype = body[: nl + 1]
            body = body[nl + 1 :]
    if body.startswith(OLD_HTML):
        return doctype + NEW_HTML + body[len(OLD_HTML) :]
    return None


def _pick_style(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    if ext in {".html", ".md"}:
        return "html"
    return "hash"


def _iter_files(root: str):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            yield os.path.join(dirpath, name)


def _process(path: str, check_only: bool) -> tuple:
    """Return (changed, still_old). ``changed`` reports a rewrite (or would
    have, in check mode); ``still_old`` reports a file whose text starts with
    ``#`` or ``<!--`` and contains the old fingerprint but did not begin with
    the expected 3/5-line header block (so this script did not touch it)."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            text = fh.read()
    except (UnicodeDecodeError, OSError):
        return False, False

    style = _pick_style(path)
    rewriter = _rewrite_html if style == "html" else _rewrite_hash
    new_text = rewriter(text)
    if new_text is None:
        # The rewriter did not recognize the file as starting with the old
        # header. It might still contain the phrase in its own body (e.g. this
        # script's own constants); flag only if it starts with a comment marker
        # AND contains the fingerprint in the leading region.
        head = text[:400]
        if ("Confidential and Proprietary - Qualcomm Technologies, Inc." in head
                and (head.startswith("#") or head.startswith("<!--"))):
            return False, True
        return False, False
    if new_text == text:
        return False, False
    if not check_only:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(new_text)
    return True, False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--check",
        action="store_true",
        help="report files still carrying the old header; do not modify anything",
    )
    parser.add_argument(
        "--root",
        default=REPO_ROOT,
        help="repository root to walk (default: parent of this script)",
    )
    args = parser.parse_args()

    changed = []
    still_old = []
    for path in _iter_files(args.root):
        did_change, unrecognized = _process(path, check_only=args.check)
        rel = os.path.relpath(path, args.root)
        if did_change:
            changed.append(rel)
        if unrecognized:
            still_old.append(rel)

    if args.check:
        # In --check mode: anything with the old fingerprint that we could
        # rewrite is a failure, plus any file whose header we didn't recognize.
        pending = changed + still_old
        if pending:
            print("Files still carrying the old license header:")
            for p in sorted(pending):
                print(f"  {p}")
            print(f"\n{len(pending)} file(s) need rewriting.")
            return 1
        print("All files carry the SPDX BSD-3-Clause-Clear header.")
        return 0

    for p in sorted(changed):
        print(f"rewrote: {p}")
    for p in sorted(still_old):
        print(f"WARNING: unrecognized header format, left unchanged: {p}")
    print(f"\n{len(changed)} file(s) rewritten, {len(still_old)} unrecognized.")
    return 1 if still_old else 0


if __name__ == "__main__":
    raise SystemExit(main())
