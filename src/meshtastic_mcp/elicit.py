# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Whether, and how, the calling client can put a question to its user."""

from __future__ import annotations

from fastmcp import Context
from mcp_types.version import MODERN_PROTOCOL_VERSIONS


def can_ask(ctx: Context) -> bool:
    # A background task has no live session to read capabilities from, but it only exists for a
    # client that drives tasks, and tasks carry input requests through their input_required state.
    if ctx.is_background_task:
        return True
    try:
        caps = ctx.session.client_capabilities
    except RuntimeError:
        return False
    return bool(caps and caps.elicitation)


def is_modern(ctx: Context) -> bool:
    """Whether a question goes back as an `input_required` result instead of a request."""
    if ctx.is_background_task:
        return True
    rc = ctx.request_context
    return rc is not None and rc.protocol_version in MODERN_PROTOCOL_VERSIONS
