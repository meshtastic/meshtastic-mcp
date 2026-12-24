# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Toolset grouping and the transform that hides tools outside the requested groups."""

from __future__ import annotations

import ast
import asyncio
import importlib.util
from pathlib import Path

import pytest

from meshtastic_mcp import toolsets

# The portable device set: tools that need only the base install and a radio over serial or
# TCP. A new tool that matches no group lands here, so this list fails until it is placed.
_CORE = frozenset(
    {
        "admin",
        "claim",
        "config_diff",
        "config_snapshot",
        "config_snapshots_list",
        "configure",
        "devices",
        "doctor",
        "inject_frame",
        "inspect",
        "job",
        "mark_event",
        "query",
        "recorder_export",
        "release",
        "reset",
        "recorder_pause",
        "recorder_resume",
        "recorder_status",
        "send",
        "set_channel_url",
        "wait_for",
    }
)


@pytest.fixture(scope="module")
def server():
    # Deferred: importing `server` starts the recorder (see test_tool_annotations).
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
    """Every tool `server.py` and `tools/` define, whether or not this host registers it."""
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
    assert {"build", "ios_boot", "rf_scan", "sdk_status", "screenshot_set_start"} <= defined


def test_core_is_exactly_the_portable_device_set() -> None:
    core = {name for name in _defined_tools() if toolsets.toolset_of(name) == toolsets.CORE}
    assert core - _CORE == set(), "tools that fell into core; give each a group"
    assert _CORE - core == set(), "allowlisted core tools that are gone or grouped"


def test_unset_is_the_focused_default_and_all_adds_the_specialist_groups() -> None:
    assert toolsets.parse_toolsets(None) == {"core", "app", "hardware", "replay"}
    assert toolsets.parse_toolsets("") == toolsets.parse_toolsets(None)
    assert toolsets.parse_toolsets("ALL") == toolsets.known_toolsets() - {"legacy"}


def test_named_groups_parse_and_unknown_names_are_rejected() -> None:
    assert toolsets.parse_toolsets("core, Firmware") == {"core", "firmware"}
    with pytest.raises(toolsets.ToolsetError, match="nope"):
        toolsets.parse_toolsets("core,nope")


def test_legacy_comes_only_when_named() -> None:
    assert toolsets.parse_toolsets("all,legacy") == toolsets.known_toolsets()
    assert toolsets.parse_toolsets("core,legacy") == {"core", "legacy"}


def test_a_minus_entry_drops_a_group() -> None:
    assert toolsets.parse_toolsets("-hardware") == toolsets.default_toolsets() - {"hardware"}
    assert toolsets.parse_toolsets("all,-android") == toolsets.known_toolsets() - {
        "legacy",
        "android",
    }
    assert toolsets.parse_toolsets("core,legacy,-legacy") == {"core"}
    with pytest.raises(toolsets.ToolsetError, match="nope"):
        toolsets.parse_toolsets("-nope")


def test_the_old_device_reads_are_hidden_unless_legacy_is_named(server) -> None:
    names = _listed(server, {})
    assert "inspect" in names and "device_info" not in names and "get_config" not in names
    assert "device_info" in _listed(server, {toolsets.TOOLSETS_ENV: "all,legacy"})


def test_classification_of_known_tools() -> None:
    assert toolsets.toolset_of("inspect") == "core"
    assert toolsets.toolset_of("device_info") == "legacy"
    assert toolsets.toolset_of("build") == "firmware"
    assert toolsets.toolset_of("build_start") == "legacy"
    assert toolsets.toolset_of("vendor") == "hardware"
    assert toolsets.toolset_of("esptool_raw") == "legacy"
    assert toolsets.toolset_of("nrf52_flash_uf2") == "legacy"
    assert toolsets.toolset_of("nrf52_backup_firmware") == "hardware"
    assert toolsets.toolset_of("android_tap") == "legacy"
    assert toolsets.toolset_of("android_docs_search") == "android"
    assert toolsets.toolset_of("atak_fleet_up") == "tak"
    assert toolsets.toolset_of("app") == "app"
    assert toolsets.toolset_of("app_view") == "app"
    assert toolsets.toolset_of("cot_relay_start") == "tak"
    assert toolsets.toolset_of("vanity_preview") == "rf"
    assert toolsets.toolset_of("rf_confirm_tx") == "rf"
    assert toolsets.toolset_of("ios_boot") == "legacy"
    assert toolsets.toolset_of("ios_screenshot") == "apple"
    assert toolsets.toolset_of("screenshot_set_start") == "apple"
    assert toolsets.toolset_of("sdk_send_text") == "legacy"
    assert toolsets.toolset_of("logs_window") == "legacy"
    assert toolsets.toolset_of("serial_open") == "hardware"
    assert toolsets.toolset_of("capture_screen") == "display"


def test_firmware_group_matches_the_servers_firmware_gate(server) -> None:
    firmware = {n for n in server.GATED["firmware"] if toolsets.toolset_of(n) == "firmware"}
    assert firmware == toolsets._GROUPS["firmware"]
    assert {toolsets.toolset_of(n) for n in server.GATED["firmware"]} == {"firmware", "legacy"}


def test_android_group_covers_the_servers_android_gate(server) -> None:
    assert {
        n
        for n in server.GATED["android"]
        if toolsets.toolset_of(n) not in {"android", "tak", "legacy"}
    } == set()


def test_apple_group_covers_the_servers_apple_gate(server) -> None:
    assert {
        n for n in server.GATED["apple"] if toolsets.toolset_of(n) not in {"apple", "legacy"}
    } == set()


def test_rf_group_covers_the_servers_sdr_and_sniffer_gates(server) -> None:
    gated = {*server.GATED["sdr"], *server.GATED["ble_sniffer"], *server.GATED["mvgrind"]}
    assert {n for n in gated if toolsets.toolset_of(n) not in {"rf", "legacy"}} == set()


def _listed(server, env: dict[str, str]) -> set[str]:
    transform = toolsets.ToolsetTransform(env, server.tool_meta.read_only_names)
    tools = asyncio.run(server.app.list_tools())
    return {t.name for t in asyncio.run(transform.list_tools(tools))}


def test_default_lists_the_focused_groups_and_all_adds_every_group_but_legacy(server) -> None:
    everything = {t.name for t in asyncio.run(server.app.list_tools())}
    legacy = {n for n in everything if toolsets.toolset_of(n) == "legacy"}
    default = {n for n in everything if toolsets.toolset_of(n) in toolsets.default_toolsets()}
    assert legacy and _listed(server, {}) == default
    assert _listed(server, {toolsets.TOOLSETS_ENV: "all"}) == everything - legacy


def test_toolsets_filter_to_the_named_groups(server) -> None:
    names = _listed(server, {toolsets.TOOLSETS_ENV: "core"})
    assert names
    assert {toolsets.toolset_of(n) for n in names} == {"core"}
    assert "inspect" in names


def test_the_nrf52_bootloader_tools_come_with_hardware_not_core(server) -> None:
    nrf52 = {
        t.name
        for t in asyncio.run(server.app.list_tools())
        if t.name.startswith("nrf52_") and toolsets.toolset_of(t.name) != "legacy"
    }
    assert nrf52
    assert not nrf52 & _listed(server, {toolsets.TOOLSETS_ENV: "core"})
    assert nrf52 <= _listed(server, {toolsets.TOOLSETS_ENV: "hardware"})


def test_read_only_hides_every_mutating_tool(server) -> None:
    names = _listed(server, {toolsets.READ_ONLY_ENV: "1"})
    assert names and names <= server.tool_meta.read_only_names()
    assert "admin" not in names and "devices" in names
    assert {"claim", "release"} <= names


def test_hidden_tool_cannot_be_resolved(server) -> None:
    transform = toolsets.ToolsetTransform(
        {toolsets.READ_ONLY_ENV: "1"}, server.tool_meta.read_only_names
    )

    async def call_next(name, *, version=None):
        return object()

    assert asyncio.run(transform.get_tool("factory_reset", call_next)) is None
    assert asyncio.run(transform.get_tool("devices", call_next)) is not None


@pytest.mark.parametrize("name", ["discord", "local-model", "-discord"])
def test_a_retired_group_warns_instead_of_stopping_the_server(name, caplog) -> None:
    with caplog.at_level("WARNING", logger="meshtastic_mcp.toolsets"):
        groups = toolsets.parse_toolsets(f"core,{name}")
    assert groups == frozenset({"core"})
    assert name.lstrip("-") in caplog.text


def test_naming_only_a_retired_group_exposes_nothing() -> None:
    assert toolsets.parse_toolsets("discord") == frozenset()


@pytest.fixture
def as_caller(monkeypatch):
    """Make the transform see an HTTP request with these token scopes and URL parameters."""
    from types import SimpleNamespace

    def _as(scopes=(), **params) -> None:
        monkeypatch.setattr(
            toolsets, "get_access_token", lambda: SimpleNamespace(scopes=list(scopes))
        )
        monkeypatch.setattr(
            toolsets, "get_http_request", lambda: SimpleNamespace(query_params=params)
        )

    return _as


@pytest.mark.parametrize(
    ("scopes", "params", "want"),
    [
        ([], {}, ({"core", "app"}, False)),
        (["read_only"], {}, ({"core", "app"}, True)),
        (["toolset:core"], {}, ({"core"}, False)),
        (["toolset:all"], {}, ({"core", "app"}, False)),
        # Neither a scope nor the URL shows a group the server does not expose.
        (["toolset:core", "toolset:hardware"], {}, ({"core"}, False)),
        ([], {"toolsets": "all"}, ({"core", "app"}, False)),
        # Nor does the URL undo a scope.
        (["read_only", "toolset:core"], {"toolsets": "all", "read_only": "0"}, ({"core"}, True)),
        ([], {"toolsets": "app", "read_only": "1"}, ({"app"}, True)),
        ([], {"toolsets": "nonsense"}, (set(), False)),
    ],
)
def test_a_callers_scopes_and_url_only_ever_narrow(as_caller, scopes, params, want) -> None:
    as_caller(scopes, **params)
    transform = toolsets.ToolsetTransform({toolsets.TOOLSETS_ENV: "core,app"}, lambda: ())
    assert transform.scope() == want


def test_a_scoped_caller_cannot_call_what_it_cannot_list(server, as_caller) -> None:
    from fastmcp import Client

    as_caller(["read_only", "toolset:core"])

    async def run():
        async with Client(server.app) as client:
            names = {t.name for t in await client.list_tools()}
            refused = [
                await client.call_tool(name, args, raise_on_error=False)
                for name, args in (("admin", {"action": "reboot"}), ("sim_status", {}))
            ]
            return names, refused, client.instructions or ""

    names, refused, told = asyncio.run(run())
    assert names and names <= _CORE & server.tool_meta.read_only_names()
    assert all(r.is_error and "Unknown tool" in r.content[0].text for r in refused)
    assert "`devices`" in told and "`admin`" not in told
