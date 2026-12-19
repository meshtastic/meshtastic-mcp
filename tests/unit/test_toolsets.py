# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Toolset grouping, default core scoping, and per-caller narrowing."""

from __future__ import annotations

import ast
import asyncio
import importlib.util
from pathlib import Path

import pytest

from meshtastic_mcp import toolsets

# Compact default core set (<25 tools). Any ungrouped tool lands here and fails this allowlist.
_CORE = frozenset(
    {
        "check_environment",
        "control_device_power",
        "diff_config",
        "export_recorder",
        "get_config",
        "get_device_info",
        "get_recorder_status",
        "list_devices",
        "list_nodes",
        "manage_recorder",
        "mark_recorder_event",
        "query_events",
        "query_logs",
        "query_packets",
        "query_telemetry",
        "save_config_snapshot",
        "send_text",
        "set_config",
    }
)


@pytest.fixture(scope="module")
def server():
    from meshtastic_mcp import server as server_mod

    return server_mod


def _is_tool_decorator(node: ast.expr) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr == "tool" and isinstance(func.value, ast.Name) and func.value.id == "app"
    return isinstance(func, ast.Name) and func.id.endswith("_tool")


def _defined_tools() -> set[str]:
    spec = importlib.util.find_spec("meshtastic_mcp.server")
    assert spec is not None and spec.origin is not None
    server_py = Path(spec.origin)
    sources = [server_py, *sorted((server_py.parent / "tools").glob("*.py"))]
    return {
        node.name
        for source in sources
        for node in ast.parse(source.read_text(encoding="utf-8")).body
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        and any(_is_tool_decorator(d) for d in node.decorator_list)
    }


def test_tool_discovery_sees_gated_and_registered_tools(server) -> None:
    defined = _defined_tools()
    assert {t.name for t in asyncio.run(server.app.list_tools())} <= defined
    assert {
        "build_firmware",
        "boot_ios_simulator",
        "scan_rf_spectrum",
        "get_sdk_status",
        "start_screenshot_set",
    } <= defined


def test_core_is_exactly_the_compact_default_set() -> None:
    core = {name for name in _defined_tools() if toolsets.toolset_of(name) == toolsets.CORE}
    assert core - _CORE == set(), "tools that fell into core; assign each a group"
    assert _CORE - core == set(), "allowlisted core tools that are gone or moved"
    assert len(core) < 25


def test_unset_defaults_to_all_and_core_is_opt_in() -> None:
    assert toolsets.parse_toolsets(None) is None
    assert toolsets.parse_toolsets("") is None
    assert toolsets.parse_toolsets("ALL") is None
    assert toolsets.parse_toolsets("core") == frozenset({toolsets.CORE})


def test_named_groups_parse_and_unknown_names_are_rejected() -> None:
    assert toolsets.parse_toolsets("core, Firmware") == {"core", "firmware"}
    with pytest.raises(toolsets.ToolsetError, match="nope"):
        toolsets.parse_toolsets("core,nope")


def test_classification_of_known_tools() -> None:
    assert toolsets.toolset_of("get_device_info") == "core"
    assert toolsets.toolset_of("capture_device_display") == "display"
    assert toolsets.toolset_of("build_firmware") == "firmware"
    assert toolsets.toolset_of("run_vendor_tool") == "hardware"
    assert toolsets.toolset_of("backup_nrf52_firmware") == "hardware"
    assert toolsets.toolset_of("interact_android_ui") == "android"
    assert toolsets.toolset_of("start_atak_fleet") == "android"
    assert toolsets.toolset_of("search_discord_messages") == "discord"
    assert toolsets.toolset_of("start_cot_relay") == "replay"
    assert toolsets.toolset_of("preview_vanity_identity") == "rf"
    assert toolsets.toolset_of("confirm_rf_tx") == "rf"
    assert toolsets.toolset_of("inspect_image_locally") == "local-model"
    assert toolsets.toolset_of("boot_ios_simulator") == "apple"
    assert toolsets.toolset_of("start_screenshot_set") == "apple"
    assert toolsets.toolset_of("send_sdk_text") == "sdk"
    assert toolsets.toolset_of("open_serial_session") == "hardware"


def test_firmware_group_matches_the_servers_firmware_gate(server) -> None:
    assert toolsets._GROUPS["firmware"] == frozenset(server._FIRMWARE_TOOLS)


def test_android_group_covers_the_servers_android_gate(server) -> None:
    assert {n for n in server._ANDROID_TOOLS if toolsets.toolset_of(n) != "android"} == set()


def test_apple_group_covers_the_servers_apple_gate(server) -> None:
    assert {n for n in server._APPLE_TOOLS if toolsets.toolset_of(n) != "apple"} == set()


def test_rf_group_covers_the_servers_sdr_and_sniffer_gates(server) -> None:
    gated = {*server._SDR_TOOLS, *server._BLE_SNIFFER_TOOLS, *server._VANITY_TOOLS}
    assert {n for n in gated if toolsets.toolset_of(n) != "rf"} == set()


def _listed(server, env: dict[str, str]) -> set[str]:
    transform = toolsets.ToolsetTransform(env, lambda: server._READ_ONLY)
    # Grab full registered toolset bypassing the live env transform
    saved = (
        server._TOOLSET_TRANSFORM._env_explicit,
        server._TOOLSET_TRANSFORM._env_toolsets,
        server._TOOLSET_TRANSFORM._env_read_only,
    )
    server._TOOLSET_TRANSFORM._env_explicit = True
    server._TOOLSET_TRANSFORM._env_toolsets = None
    server._TOOLSET_TRANSFORM._env_read_only = False
    try:
        tools = asyncio.run(server.app.list_tools())
    finally:
        (
            server._TOOLSET_TRANSFORM._env_explicit,
            server._TOOLSET_TRANSFORM._env_toolsets,
            server._TOOLSET_TRANSFORM._env_read_only,
        ) = saved
    return {t.name for t in asyncio.run(transform.list_tools(tools))}


def test_default_lists_all_and_core_opt_in_lists_compact_set(server) -> None:
    all_names = _listed(server, {})
    assert all_names >= _CORE
    assert len(all_names) > len(_CORE)

    core_names = _listed(server, {toolsets.TOOLSETS_ENV: "core"})
    assert core_names == _CORE


def test_http_query_narrowing_cannot_widen_explicit_env_ceiling(server) -> None:
    # Unset env defaults to all, so query can narrow to core or read-only
    unrestricted = toolsets.ToolsetTransform({}, lambda: server._READ_ONLY)
    assert unrestricted.effective_scope(query_toolsets="core") == (frozenset({"core"}), False)
    assert unrestricted.effective_scope(query_read_only=True) == (None, True)
    assert unrestricted.effective_scope(query_toolsets="bogus") == (frozenset(), False)

    # Explicit env subset acts as a hard ceiling
    capped = toolsets.ToolsetTransform(
        {toolsets.TOOLSETS_ENV: "core,display"}, lambda: server._READ_ONLY
    )
    assert capped.effective_scope(query_toolsets="all") == (frozenset({"core", "display"}), False)
    assert capped.effective_scope(query_toolsets="core,replay") == (frozenset({"core"}), False)
    assert capped.effective_scope(query_toolsets="replay") == (frozenset(), False)

    # Env read-only cannot be disabled by query
    ro = toolsets.ToolsetTransform({toolsets.READ_ONLY_ENV: "1"}, lambda: server._READ_ONLY)
    assert ro.effective_scope(query_read_only=False) == (None, True)


def test_toolsets_filter_to_the_named_groups(server) -> None:
    names = _listed(server, {toolsets.TOOLSETS_ENV: "core,hardware"})
    assert {toolsets.toolset_of(n) for n in names} == {"core", "hardware"}
    assert "get_device_info" in names and "list_usb_hubs" in names
    assert "start_replay" not in names


def test_read_only_hides_every_mutating_tool(server) -> None:
    names = _listed(server, {toolsets.READ_ONLY_ENV: "1"})
    assert names and names <= set(server._READ_ONLY)
    assert "control_device_power" not in names and "list_devices" in names


def test_hidden_tool_cannot_be_resolved(server) -> None:
    transform = toolsets.ToolsetTransform({toolsets.READ_ONLY_ENV: "1"}, lambda: server._READ_ONLY)

    async def call_next(name, *, version=None):
        return object()

    assert asyncio.run(transform.get_tool("control_device_power", call_next)) is None
    assert asyncio.run(transform.get_tool("list_devices", call_next)) is not None


def test_bearer_token_scopes_enforce_monotonic_ceiling(server) -> None:
    t = toolsets.ToolsetTransform({}, lambda: server._READ_ONLY)

    # Read-only core token cannot be widened by query params
    assert t.effective_scope(token_scopes=["read_only", "toolset:core"], query_toolsets="all") == (
        frozenset({"core"}),
        True,
    )
    assert t.effective_scope(
        token_scopes=["read_only", "toolset:core"], query_toolsets="replay"
    ) == (frozenset(), True)
    assert t.effective_scope(token_scopes=["read-only", "toolset:core"], query_read_only=False) == (
        frozenset({"core"}),
        True,
    )

    # Multi-toolset token can be narrowed by query params, never widened
    assert t.effective_scope(
        token_scopes=["toolset:core", "toolset:replay"], query_toolsets="core"
    ) == (frozenset({"core"}), False)
    assert t.effective_scope(
        token_scopes=["toolset:core", "toolset:replay"], query_toolsets="core,hardware"
    ) == (frozenset({"core"}), False)
    assert t.effective_scope(token_scopes=["toolset:core"], query_read_only=True) == (
        frozenset({"core"}),
        True,
    )

    # Unknown toolset-only token fails closed (empty set)
    assert t.effective_scope(token_scopes=["toolset:nonexistent"]) == (frozenset(), False)

    # Read-only-only token keeps all server-permitted toolsets, read-only
    assert t.effective_scope(token_scopes=["read_only"]) == (None, True)

    # Env ceiling intersects with token ceiling (neither can widen the other)
    env_capped = toolsets.ToolsetTransform(
        {toolsets.TOOLSETS_ENV: "core,display"}, lambda: server._READ_ONLY
    )
    assert env_capped.effective_scope(token_scopes=["toolset:all"]) == (
        frozenset({"core", "display"}),
        False,
    )
    assert env_capped.effective_scope(token_scopes=["toolset:core", "toolset:replay"]) == (
        frozenset({"core"}),
        False,
    )

    env_ro = toolsets.ToolsetTransform({toolsets.READ_ONLY_ENV: "1"}, lambda: server._READ_ONLY)
    assert env_ro.effective_scope(token_scopes=["toolset:all"]) == (None, True)


def test_scoped_token_filters_list_call_and_dynamic_instructions(server, monkeypatch) -> None:
    from fastmcp import Client
    from fastmcp.exceptions import ToolError
    from fastmcp.server.auth import AccessToken

    ro_token = AccessToken(
        token="t" * 40,
        client_id="observer",
        scopes=["read_only", "toolset:core"],
    )
    monkeypatch.setattr(toolsets, "get_access_token", lambda: ro_token)

    async def _run():
        async with Client(server.app) as client:
            listed = await client.list_tools()
            names = {tool.name for tool in listed}
            # Every listed tool must be read-only and in core
            assert names
            assert names <= (_CORE & set(server._READ_ONLY))
            assert "list_devices" in names
            assert "control_device_power" not in names
            assert "start_replay" not in names

            # Calling a mutating or out-of-scope tool is rejected before running its handler
            with pytest.raises(ToolError):
                await client.call_tool("control_device_power", {"action": "reboot"})
            with pytest.raises(ToolError):
                await client.call_tool("start_replay", {})

            # Dynamic instructions reflect only the scoped token's visible tools
            instructions = client.instructions
            assert instructions
            assert "start_replay" not in instructions
            assert "control_device_power" not in instructions

    asyncio.run(_run())
