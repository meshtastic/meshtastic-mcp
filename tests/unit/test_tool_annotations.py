# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Guard strict MCP tool annotations (read-only vs non-destructive write vs destructive)."""

from __future__ import annotations

import asyncio

import pytest


@pytest.fixture(scope="module")
def server():
    from meshtastic_mcp import server as server_mod

    return server_mod


def _tools(server, *, all_toolsets: bool = True):
    t = server._TOOLSET_TRANSFORM
    saved = (t._env_explicit, t._env_toolsets, t._env_read_only)
    if all_toolsets:
        t._env_explicit = True
        t._env_toolsets = None
        t._env_read_only = False
    try:
        return {tool.name: tool for tool in asyncio.run(server.app.list_tools())}
    finally:
        t._env_explicit, t._env_toolsets, t._env_read_only = saved


def test_every_registered_tool_is_annotated(server):
    tools = _tools(server)
    assert tools
    for name, tool in tools.items():
        assert tool.annotations is not None, f"{name} missing annotations"
        assert tool.annotations.title, f"{name} annotation missing a title"


def test_destructive_core_tools_carry_destructive_hint(server):
    tools = _tools(server)
    for name in ("control_device_power", "export_recorder"):
        assert name in tools
        ann = tools[name].annotations
        assert ann.destructive_hint is True
        assert ann.read_only_hint is False


def test_non_destructive_writes_are_not_marked_destructive(server):
    tools = _tools(server)
    for name in (
        "set_config",
        "save_config_snapshot",
        "manage_recorder",
        "mark_recorder_event",
        "send_text",
    ):
        assert name in tools
        ann = tools[name].annotations
        assert ann.read_only_hint is False
        assert ann.destructive_hint is False


def test_read_only_core_tools_carry_read_only_hint(server):
    tools = _tools(server)
    for name in ("list_devices", "get_device_info", "list_nodes"):
        assert name in tools
        ann = tools[name].annotations
        assert ann.read_only_hint is True
        assert ann.destructive_hint is False


def test_annotation_sets_are_mutually_exclusive(server):
    assert not (server._READ_ONLY & server._NON_DESTRUCTIVE_WRITES)
    assert not (server._READ_ONLY & server._DESTRUCTIVE)
    assert not (server._NON_DESTRUCTIVE_WRITES & server._DESTRUCTIVE)


def test_idempotent_writes_are_write_tools(server):
    writes = server._NON_DESTRUCTIVE_WRITES | server._DESTRUCTIVE
    assert not (server._IDEMPOTENT_WRITES - writes)


def test_applied_annotations_match_classification_maps(server):
    for name, tool in _tools(server).items():
        ann = tool.annotations
        assert ann.read_only_hint == (name in server._READ_ONLY), f"{name}: readOnlyHint mismatch"
        assert ann.destructive_hint == (name in server._DESTRUCTIVE), (
            f"{name}: destructiveHint mismatch"
        )
        assert ann.open_world_hint == (name in server._OPEN_WORLD), (
            f"{name}: openWorldHint mismatch"
        )
        expected_idempotent = (name in server._READ_ONLY) or (name in server._IDEMPOTENT_WRITES)
        assert ann.idempotent_hint == expected_idempotent, f"{name}: idempotentHint mismatch"


def test_no_unannotated_tools(server):
    all_classified = server._READ_ONLY | server._NON_DESTRUCTIVE_WRITES | server._DESTRUCTIVE
    for name in _tools(server):
        assert name in all_classified, f"{name} is unclassified in server.py"


def test_set_config_is_idempotent_non_destructive_write(server):
    tools = _tools(server)
    ann = tools["set_config"].annotations
    assert ann.idempotent_hint is True
    assert ann.destructive_hint is False
    assert ann.read_only_hint is False


def test_query_logs_and_packets_are_open_world(server):
    for name in ("query_logs", "query_packets"):
        assert name in server._OPEN_WORLD


def test_destructive_hint_survives_to_the_wire(server):
    from fastmcp import Client

    async def go():
        async with Client(server.app) as c:
            return {t.name: t.annotations for t in await c.list_tools()}

    ann = asyncio.run(go())
    assert ann["control_device_power"].destructive_hint is True
    assert ann["list_devices"].read_only_hint is True
