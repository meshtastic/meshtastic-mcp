# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Compact input schemas say the same thing in fewer bytes, and calls accept what they did."""

from __future__ import annotations

import asyncio
from typing import Any

from fastmcp import Client, FastMCP

from meshtastic_mcp.schema_compaction import SchemaCompactionTransform, compact_schema

_NULL = {"type": "null"}


def test_an_optional_argument_loses_its_null_and_keeps_its_meaning() -> None:
    out = compact_schema(
        {
            "title": "DemoInput",
            "type": "object",
            "additionalProperties": False,
            "description": "kept",
            "properties": {
                "port": {
                    "title": "Port",
                    "anyOf": [{"type": "string"}, _NULL],
                    "default": None,
                    "description": "Serial port",
                },
                "many": {
                    "anyOf": [{"title": "N", "type": "integer"}, {"type": "string"}, _NULL],
                    "default": None,
                },
                "zero": {"title": "Zero", "type": "integer", "default": 0},
                "steps": {
                    "type": "array",
                    "items": {"properties": {"label": {"anyOf": [_NULL, {"type": "string"}]}}},
                },
            },
            "required": ["zero"],
            "$defs": {"Nested": {"title": "Nested", "oneOf": [{"type": "number"}, _NULL]}},
        }
    )
    assert out == {
        "type": "object",
        "additionalProperties": False,
        "description": "kept",
        "properties": {
            "port": {"type": "string", "description": "Serial port"},
            "many": {"anyOf": [{"type": "integer"}, {"type": "string"}]},
            "zero": {"type": "integer", "default": 0},
            "steps": {"type": "array", "items": {"properties": {"label": {"type": "string"}}}},
        },
        "required": ["zero"],
        "$defs": {"Nested": {"type": "number"}},
    }


def test_an_argument_called_title_survives() -> None:
    schema = {"properties": {"title": {"title": "Title", "type": "string"}}}
    assert compact_schema(schema) == {"properties": {"title": {"type": "string"}}}


def test_null_stays_when_it_differs_from_the_default() -> None:
    schema = {"anyOf": [{"type": "integer"}, _NULL], "default": 5}
    assert compact_schema(schema) == schema


def test_an_explicit_null_still_calls_the_tool_and_the_output_schema_stays() -> None:
    app = FastMCP("t")

    @app.tool()
    def sample(name: str | None = None) -> dict[str, Any]:
        return {"name": name}

    app.add_transform(SchemaCompactionTransform())

    async def run():
        async with Client(app) as client:
            (tool,) = await client.list_tools()
            return tool, await client.call_tool("sample", {"name": None})

    tool, result = asyncio.run(run())
    assert tool.input_schema["properties"]["name"] == {"type": "string"}
    assert tool.output_schema
    assert result.structured_content == {"name": None}


def test_every_listed_tool_is_compact_the_lease_argument_included() -> None:
    from meshtastic_mcp import server

    tools = asyncio.run(server.app.list_tools())
    assert any("lease" in t.parameters["properties"] for t in tools)
    for tool in tools:
        assert compact_schema(tool.parameters) == tool.parameters, tool.name
