# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Guards for the MCP surface: tools, resources, and prompts stay registered and annotated."""

from __future__ import annotations

import asyncio

import pytest


@pytest.fixture
def server():
    from meshtastic_mcp import server as server_mod

    return server_mod


def _registered_tools(server) -> dict[str, object]:
    t = server._TOOLSET_TRANSFORM
    saved = (t._env_explicit, t._env_toolsets, t._env_read_only)
    t._env_explicit = True
    t._env_toolsets = None
    t._env_read_only = False
    try:
        return {tool.name: tool for tool in asyncio.run(server.app.list_tools())}
    finally:
        t._env_explicit, t._env_toolsets, t._env_read_only = saved


def _component_uris(app, kind: str) -> set[str]:
    if kind == "resource":
        return {str(r.uri) for r in asyncio.run(app.list_resources())}
    if kind == "template":
        return {t.uri_template for t in asyncio.run(app.list_resource_templates())}
    if kind == "prompt":
        return {p.name for p in asyncio.run(app.list_prompts())}
    raise ValueError(kind)


def test_android_docs_tools_registered_and_readonly(server) -> None:
    if not server.CAPS.android:
        pytest.skip("android capability inactive")
    tools = _registered_tools(server)
    for name in ("search_android_docs", "fetch_android_doc"):
        assert name in tools
        ann = tools[name].annotations
        assert ann is not None and ann.read_only_hint and ann.open_world_hint


def test_android_driving_tools_registered(server) -> None:
    if not server.CAPS.android:
        pytest.skip("android capability inactive")
    tools = _registered_tools(server)
    for name in ("dump_android_ui", "find_android_text", "read_android_logcat"):
        assert tools[name].annotations.read_only_hint
    assert tools["clear_android_logcat"].annotations.destructive_hint
    assert not tools["interact_android_ui"].annotations.read_only_hint
    assert not tools["interact_android_ui"].annotations.destructive_hint


@pytest.mark.parametrize("bad", ["../escape", "/abs/path", "a/b", "..", ".", "", "x\x00y"])
def test_cot_relay_rejects_unsafe_session_names(server, bad) -> None:
    with pytest.raises(ValueError, match="invalid session"):
        server._safe_session_name(bad)


def test_cot_relay_accepts_plain_session_name(server) -> None:
    assert server._safe_session_name("run-2026-08-20") == "run-2026-08-20"


def test_interact_android_ui_type_passes_raw(server, monkeypatch) -> None:
    calls = []
    monkeypatch.setattr(
        "meshtastic_mcp.emulator.avd.type_text",
        lambda text, serial=None: calls.append(text),
    )
    server.interact_android_ui("type", text="hello world", serial="emulator-5554")
    assert calls == ["hello world"]


def test_find_android_text_rejects_bad_timeout_and_interval(server) -> None:
    with pytest.raises(ValueError, match="timeout_s"):
        server.find_android_text("marker", timeout_s=-1)
    with pytest.raises(ValueError, match="timeout_s"):
        server.find_android_text("marker", timeout_s=float("inf"))
    with pytest.raises(ValueError, match="interval_s"):
        server.find_android_text("marker", interval_s=0)
    with pytest.raises(ValueError, match="interval_s"):
        server.find_android_text("marker", interval_s=-0.5)


def test_resources_registered(server) -> None:
    resources = _component_uris(server.app, "resource")
    templates = _component_uris(server.app, "template")
    assert "meshtastic://doctor" in resources
    assert "meshtastic://capabilities" in resources
    assert "meshtastic://e2e/{loop}" in templates


def test_prompts_registered(server) -> None:
    names = _component_uris(server.app, "prompt")
    assert {"triage_e2e_failure", "bringup_device", "inbound_loop"} <= names


def test_e2e_resource_serves_bundled_docs_and_rejects_traversal(server) -> None:
    assert "# Loop: inbound" in server._resource_e2e_loop("loop-inbound")
    out = server._resource_e2e_loop("../../../../etc/passwd")
    assert "unknown loop" in out and "root:" not in out
