# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only
"""Lease checks that a differently shaped call used to slip past, and the keys behind them."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from fastmcp.exceptions import ResourceError, ToolError

from meshtastic_mcp import leases

MINE = "tcp://bench-a:4403"
THEIRS = "tcp://bench-b:4403"


@pytest.fixture(scope="module")
def server():
    from meshtastic_mcp import server as server_mod

    return server_mod


@pytest.fixture(autouse=True)
def store(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setenv("MESHTASTIC_MCP_DATA_DIR", str(tmp_path))
    return tmp_path


@pytest.fixture
def forwarded(monkeypatch) -> list[dict[str, Any]]:
    """Replace the tool the lease transform wraps, so nothing reaches a device."""
    calls: list[dict[str, Any]] = []

    async def fake_forward(**kwargs: Any) -> str:
        calls.append(kwargs)
        return "ran"

    monkeypatch.setattr("fastmcp.tools.tool_transform.forward", fake_forward)
    return calls


def _run(server, tool: str, lease: str | None, kwargs: dict[str, Any]) -> Any:
    return asyncio.run(server._with_lease_for(tool, lease, kwargs))


def test_vendor_args_naming_another_leased_port_are_refused_though_port_is_free(
    server, forwarded
) -> None:
    leases.claim(THEIRS, holder="eval run")
    with pytest.raises(ToolError, match="leased to eval run"):
        _run(
            server,
            "vendor",
            None,
            {"tool": "esptool", "port": MINE, "args": ["--port", THEIRS, "chip_id"]},
        )
    assert forwarded == []


def test_vendor_args_naming_a_second_port_are_refused_even_when_both_are_mine(
    server, forwarded
) -> None:
    held = leases.claim(THEIRS, holder="eval run")
    with pytest.raises(ToolError, match="leased to eval run"):
        _run(
            server,
            "vendor",
            None,
            {"tool": "esptool", "port": MINE, "args": ["-p", THEIRS, "chip_id"]},
        )
    _run(
        server, "vendor", held["lease"], {"tool": "esptool", "port": THEIRS, "args": ["-p", THEIRS]}
    )
    assert len(forwarded) == 1


def test_vendor_args_naming_a_leased_port_in_the_attached_short_form_are_refused(
    server, forwarded
) -> None:
    leases.claim(THEIRS, holder="eval run")
    with pytest.raises(ToolError, match="leased to eval run"):
        _run(
            server,
            "vendor",
            None,
            {"tool": "esptool", "port": MINE, "args": ["-p" + THEIRS, "flash_id"]},
        )
    assert forwarded == []


def test_wait_for_checks_its_port_when_fastmcp_fills_node_with_none(server, forwarded) -> None:
    leases.claim(MINE, holder="eval run")
    with pytest.raises(ToolError, match="leased to eval run"):
        _run(server, "wait_for", None, {"stream": "events", "node": None, "port": MINE})
    assert forwarded == []


def test_app_declares_its_port_is_not_a_device() -> None:
    from meshtastic_mcp import tool_meta
    from meshtastic_mcp.tools import app_drive  # noqa: F401  (registers the @meta)

    assert tool_meta.of("app").port == "not_device"


def test_a_non_string_port_does_not_crash_the_lease_transform(server, forwarded) -> None:
    assert _run(server, "app", None, {"platform": "ios", "port": 4403}) == "ran"
    assert forwarded == [{"platform": "ios", "port": 4403}]


# -- keys ---------------------------------------------------------------------------------


def test_loopback_spellings_of_one_tcp_endpoint_share_a_lease_key() -> None:
    assert leases.device_key("tcp://localhost:4403") == leases.device_key("tcp://127.0.0.1:4403")


def test_a_name_that_is_not_a_filesystem_path_keeps_its_own_key(monkeypatch, tmp_path) -> None:
    monkeypatch.chdir(tmp_path)
    assert leases.device_key("COM3") == "dev:COM3"


def test_a_ble_radio_cannot_be_claimed() -> None:
    with pytest.raises(leases.LeaseError, match="BLE"):
        leases.claim("ble:Meshtastic_18c5")
    assert leases.active() == []


def test_the_device_resources_refuse_a_leased_radio(server, monkeypatch) -> None:
    from meshtastic_mcp import backends

    monkeypatch.setattr(server.connection, "resolve_port", lambda port: MINE)
    reads: list[object] = []
    monkeypatch.setattr(
        backends, "for_target", lambda target: reads.append(target) or pytest.fail("read")
    )
    leases.claim(MINE, holder="eval run")
    for resource in (server._resource_device_info, server._resource_device_nodes):
        with pytest.raises(ResourceError, match="leased to eval run"):
            resource()
    assert reads == []
