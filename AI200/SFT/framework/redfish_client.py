# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""Redfish API client helpers (thin wrapper around SSH + curl)."""
from framework.utils import redfish_get, redact_password

__all__ = ["redfish_get", "redact_password"]
