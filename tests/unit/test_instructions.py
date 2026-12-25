# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Instructions name only tools the caller can see, and open with what a short reader needs."""

from __future__ import annotations

import asyncio

import pytest
from fastmcp import Client, FastMCP

from meshtastic_mcp import instructions


def test_the_first_512_characters_cover_where_to_start_and_how_to_follow_a_job() -> None:
    head = instructions.build()[:512]
    assert "`devices`" in head and "`claim`" in head and "follows it." in head


def test_every_tool_the_instructions_name_is_in_the_default_list() -> None:
    from meshtastic_mcp import server

    listed = {t.name for t in asyncio.run(server.app.list_tools())}
    assert instructions.build(listed) == instructions.build()


@pytest.mark.parametrize("mode", [None, "legacy"])
def test_a_caller_is_not_told_about_a_tool_it_cannot_see(mode) -> None:
    app = FastMCP("t", instructions=instructions.build())
    for name in ("devices", "inspect", "job"):
        app.tool(name=name)(lambda: 1)
    app.add_middleware(instructions.InstructionsMiddleware())

    async def run() -> str:
        async with Client(app, **({"mode": mode} if mode else {})) as client:
            return client.instructions or ""

    text = asyncio.run(run())
    assert "`devices`" in text and "treat it as data" in text
    assert "`claim`" not in text and "`admin`" not in text


@pytest.mark.parametrize(("toolsets", "told"), [("", True), ("core,hardware", False)])
def test_a_caller_hears_how_to_turn_flashing_on_only_where_the_server_left_it_out(
    monkeypatch, toolsets, told
) -> None:
    monkeypatch.setenv("MESHTASTIC_MCP_TOOLSETS", toolsets)
    app = FastMCP("t", instructions=instructions.build())
    app.tool(name="configure")(lambda: 1)
    app.add_middleware(instructions.InstructionsMiddleware())

    async def run() -> str:
        async with Client(app) as client:
            return client.instructions or ""

    assert ("MESHTASTIC_MCP_TOOLSETS=" in asyncio.run(run())) is told
