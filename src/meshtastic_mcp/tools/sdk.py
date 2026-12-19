# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""SDK tools: device IO through the experimental Kotlin SDK headless CLI."""

from __future__ import annotations

from typing import Any

from .. import sdk_cli as sdk_cli_mod
from ._app import sdk_tool


@sdk_tool()
def get_sdk_status() -> dict[str, Any]:
    """Check whether the experimental Kotlin SDK headless CLI launcher is available."""
    return sdk_cli_mod.status()


@sdk_tool()
def get_sdk_device_info(transport: str, timeout_ms: int = 15000) -> dict[str, Any]:
    """Read a device snapshot via Kotlin SDK CLI (`tcp:host`, `serial:port`, `ble:name`)."""
    return sdk_cli_mod.device_info(transport, timeout_ms=timeout_ms)


@sdk_tool()
def list_sdk_nodes(transport: str, timeout_ms: int = 15000) -> dict[str, Any]:
    """List the device node database via the Kotlin SDK CLI (read-only)."""
    return sdk_cli_mod.list_nodes(transport, timeout_ms=timeout_ms)


@sdk_tool()
def send_sdk_text(
    transport: str,
    message: str,
    to: str = "BROADCAST",
    channel: int = 0,
    await_ms: int = 30000,
    timeout_ms: int = 15000,
) -> dict[str, Any]:
    """Send a mesh text message via the Kotlin SDK CLI and await delivery status."""
    return sdk_cli_mod.send_text(
        transport, message, to=to, channel=channel, await_ms=await_ms, timeout_ms=timeout_ms
    )
