# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Unit tests for MCP `tools/list` schema compaction and the reproducible benchmark script."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from meshtastic_mcp.schema_compaction import (
    MAX_DESCRIPTION_CHARS,
    SchemaCompactionTransform,
    compact_input_schema,
)


def _has_null_union(obj: Any) -> bool:
    if isinstance(obj, dict):
        for key in ("anyOf", "oneOf"):
            variants = obj.get(key)
            if isinstance(variants, list) and any(v == {"type": "null"} for v in variants):
                return True
        return any(_has_null_union(v) for v in obj.values())
    if isinstance(obj, list):
        return any(_has_null_union(v) for v in obj)
    return False


def _has_title(obj: Any) -> bool:
    if isinstance(obj, dict):
        if "title" in obj:
            return True
        return any(_has_title(v) for v in obj.values())
    if isinstance(obj, list):
        return any(_has_title(v) for v in obj)
    return False


def test_compact_input_schema_unwraps_nullable_unions_and_titles() -> None:
    raw = {
        "title": "DemoInput",
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "port": {
                "title": "Port",
                "anyOf": [{"type": "string"}, {"type": "null"}],
                "default": None,
                "description": "Serial port",
            },
            "reversed_null": {
                "title": "Rev",
                "anyOf": [{"type": "null"}, {"type": "integer", "minimum": 1}],
                "default": None,
            },
            "multi": {
                "title": "Multi",
                "anyOf": [{"type": "integer"}, {"type": "string"}, {"type": "null"}],
                "default": None,
            },
            "zero_default": {
                "title": "Zero",
                "type": "integer",
                "default": 0,
            },
            "false_default": {
                "title": "Flag",
                "type": "boolean",
                "default": False,
            },
            "steps": {
                "title": "Steps",
                "type": "array",
                "items": {
                    "title": "Step",
                    "type": "object",
                    "properties": {
                        "label": {
                            "title": "Label",
                            "anyOf": [{"type": "string"}, {"type": "null"}],
                            "default": None,
                        }
                    },
                },
            },
        },
        "required": ["zero_default", "nonexistent"],
        "$defs": {
            "Nested": {
                "title": "Nested",
                "type": "object",
                "properties": {
                    "x": {"title": "X", "oneOf": [{"type": "number"}, {"type": "null"}]}
                },
            }
        },
    }

    out = compact_input_schema(raw)
    assert out["type"] == "object"
    assert out["additionalProperties"] is False
    assert out["required"] == ["zero_default"]
    assert not _has_title(out)
    assert not _has_null_union(out)

    assert out["properties"]["port"] == {"type": "string", "description": "Serial port"}
    assert out["properties"]["reversed_null"] == {"type": "integer", "minimum": 1}
    assert out["properties"]["multi"] == {"anyOf": [{"type": "integer"}, {"type": "string"}]}
    # Falsy non-None defaults must be preserved.
    assert out["properties"]["zero_default"]["default"] == 0
    assert out["properties"]["false_default"]["default"] is False
    assert out["properties"]["steps"]["items"]["properties"]["label"] == {"type": "string"}
    assert out["$defs"]["Nested"]["properties"]["x"] == {"type": "number"}


def test_live_server_tools_list_is_compacted_and_preserves_null_calls() -> None:
    from fastmcp import Client

    from meshtastic_mcp import server

    async def run():
        async with Client(server.app) as client:
            tools = await client.list_tools()
            assert tools
            for tool in tools:
                wire = tool.model_dump(by_alias=True, exclude_none=True)
                assert "outputSchema" not in wire, f"{tool.name} advertised outputSchema"
                assert not _has_null_union(wire["inputSchema"]), f"{tool.name} has nullable anyOf"
                assert not _has_title(wire["inputSchema"]), f"{tool.name} has inputSchema title"
                desc = wire.get("description") or ""
                assert 0 < len(desc) < MAX_DESCRIPTION_CHARS, f"{tool.name} desc={len(desc)}"

            # Explicit null for an optional parameter whose anyOf:[str,null] was unwrapped
            # must still succeed cleanly at call time.
            res = await client.call_tool(
                "get_replay_status", {"session_id": None}, raise_on_error=False
            )
            assert res.is_error is False, res.content

    asyncio.run(run())


def test_transform_preserves_structured_content_on_call_tool() -> None:
    from fastmcp import Client, FastMCP

    demo_app = FastMCP("compaction-test")

    @demo_app.tool()
    def sample(name: str | None = None) -> dict[str, Any]:
        """Return a sample dict."""
        return {"ok": True, "name": name}

    demo_app.add_transform(SchemaCompactionTransform())

    async def run():
        async with Client(demo_app) as client:
            tools = await client.list_tools()
            assert len(tools) == 1
            wire = tools[0].model_dump(by_alias=True, exclude_none=True)
            assert "outputSchema" not in wire
            assert wire["inputSchema"]["properties"]["name"] == {"type": "string"}

            res = await client.call_tool("sample", {"name": None})
            assert res.is_error is False
            assert res.structured_content == {"ok": True, "name": None}

    asyncio.run(run())


def test_benchmark_script_check_and_json() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    script = repo_root / "scripts" / "benchmark_tools_list.py"
    src_dir = str(repo_root / "src")
    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{existing}" if existing else src_dir
    proc = subprocess.run(
        [sys.executable, str(script), "--check", "--json"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    data = json.loads(proc.stdout)
    assert data["all_defined_compacted"]["with_output_schema"] == 0
    assert data["all_defined_compacted"]["with_null_anyof"] == 0
    assert data["all_defined_compacted"]["with_input_schema_title"] == 0
    assert data["all_defined_compacted"]["max_description_chars"] < MAX_DESCRIPTION_CHARS
    assert data["compaction_savings_bytes"] > 0
    assert data["compaction_savings_pct"] > 0
    assert data["host_live"]["with_output_schema"] == 0
    assert data["host_live"]["with_null_anyof"] == 0
    assert data["host_live"]["with_input_schema_title"] == 0


@pytest.mark.parametrize(
    ("override", "expected_substr"),
    [
        ({"with_output_schema": 1, "output_schema_tools": ["demo"]}, "outputSchema"),
        ({"with_null_anyof": 1, "null_anyof_tools": ["demo"]}, "anyOf"),
        ({"with_input_schema_title": 1, "input_schema_title_tools": ["demo"]}, "title"),
        ({"empty_descriptions": ["demo"]}, "empty"),
        ({"descriptions_over_limit": [("demo", MAX_DESCRIPTION_CHARS)]}, "250"),
    ],
)
def test_benchmark_check_catches_regressions(
    override: dict[str, Any], expected_substr: str
) -> None:
    import importlib.util

    script = Path(__file__).resolve().parents[2] / "scripts" / "benchmark_tools_list.py"
    spec = importlib.util.spec_from_file_location("benchmark_tools_list", script)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    clean_entry: dict[str, Any] = {
        "with_output_schema": 0,
        "output_schema_tools": [],
        "with_null_anyof": 0,
        "null_anyof_tools": [],
        "with_input_schema_title": 0,
        "input_schema_title_tools": [],
        "empty_descriptions": [],
        "descriptions_over_limit": [],
    }
    assert (
        mod.check_invariants(
            {
                "max_description_chars_limit": MAX_DESCRIPTION_CHARS,
                "all_defined_compacted": clean_entry,
                "host_live": clean_entry,
            }
        )
        == []
    )

    bad_entry = {**clean_entry, **override}
    report = {
        "max_description_chars_limit": MAX_DESCRIPTION_CHARS,
        "all_defined_compacted": bad_entry,
        "host_live": bad_entry,
    }
    errors = mod.check_invariants(report)
    assert len(errors) == 2
    assert any("all_defined_compacted" in e and expected_substr in e for e in errors)
    assert any("host_live" in e and expected_substr in e for e in errors)
