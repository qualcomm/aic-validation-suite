# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""
framework/config_loader.py — Shared configuration loader for the AI200 validation framework.

Two-file merge order:
    common_config.yaml   (shared AI200 baseline — thresholds, benchmark params)
  ← server_config.yaml  (per-unit values — IPs, credentials, factory goldens, environments)
  ← --env <name>        (optional named profile from server_config.yaml environments: block)

Environment-variable overrides:
    SERVER_CONFIG  — path to server_config.yaml  (default: config/server_config.yaml)
    COMMON_CONFIG  — path to common_config.yaml  (default: <server_config dir>/common_config.yaml)
    ENV            — fallback for --env (used when the CLI option is not passed)

Usage (from conftest.py, setup_environment.py, etc.):
    from framework.config_loader import load_config

    cfg = load_config()                 # no env override
    cfg = load_config(env="lab2")       # apply a named profile
"""

import os
import yaml

DEFAULT_SERVER_CONFIG = "config/server_config.yaml"


# ---------------------------------------------------------------------------
# Deep-merge helper (identical semantics to the inline _merge in conftest.py)
# ---------------------------------------------------------------------------

def _merge(base: dict, override: dict) -> dict:
    """Recursively merge *override* into *base*, returning a new dict.

    Nested dicts are merged key-by-key; scalars and lists are replaced wholesale
    (e.g. ``network.interfaces`` is fully replaced by the override list, not appended).
    """
    result = base.copy()
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(result.get(k), dict):
            result[k] = _merge(result[k], v)
        else:
            result[k] = v
    return result


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def load_config(
    env: str = None,
    server_path: str = None,
    common_path: str = None,
) -> dict:
    """Load and merge the two-file configuration, then apply an optional env profile.

    Args:
        env:         Named environment from ``server_config.yaml``'s ``environments:``
                     block (equivalent to ``--env`` on the CLI).  If *None*, the
                     ``ENV`` environment variable is checked as a fallback.
        server_path: Override path to ``server_config.yaml``.  Falls back to the
                     ``SERVER_CONFIG`` environment variable, then
                     ``config/server_config.yaml`` relative to the current directory.
        common_path: Override path to ``common_config.yaml``.  Falls back to the
                     ``COMMON_CONFIG`` environment variable, then
                     ``common_config.yaml`` in the same directory as *server_path*.

    Returns:
        Fully merged configuration dict (common ← server ← env profile).

    Raises:
        ValueError:  When *env* is given but the named profile does not exist in the
                     ``environments:`` block.
        FileNotFoundError / OSError:  When *server_path* (resolved or explicit) cannot
                     be opened.  A missing *common_path* is silently skipped (the
                     server file alone is still valid for backward-compat bootstrapping).
    """
    # ── Resolve paths ────────────────────────────────────────────────────────
    server_path = server_path or os.environ.get("SERVER_CONFIG", DEFAULT_SERVER_CONFIG)

    if common_path is None:
        common_path = os.environ.get(
            "COMMON_CONFIG",
            os.path.join(os.path.dirname(server_path) or ".", "common_config.yaml"),
        )

    # ── Load common baseline (optional — skipped gracefully if not found) ───
    cfg: dict = {}
    if os.path.exists(common_path):
        with open(common_path, "r", encoding="utf-8") as fh:
            loaded = yaml.safe_load(fh)
        if isinstance(loaded, dict):
            cfg = loaded

    # ── Load per-unit server config (required) ───────────────────────────────
    with open(server_path, "r", encoding="utf-8") as fh:
        unit = yaml.safe_load(fh)
    if isinstance(unit, dict):
        cfg = _merge(cfg, unit)

    # ── Apply --env profile ──────────────────────────────────────────────────
    env = env or os.environ.get("ENV")
    if env:
        environments = cfg.get("environments", {})
        if env not in environments:
            raise ValueError(
                f"--env '{env}' not found in {server_path}. "
                f"Available: {list(environments.keys())}"
            )
        cfg = _merge(cfg, environments[env])

    return cfg
