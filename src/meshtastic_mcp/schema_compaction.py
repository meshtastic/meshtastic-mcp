# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Compact the input schemas in `tools/list` without changing what a call accepts.

Pydantic writes an optional argument as `anyOf: [<T>, {"type": "null"}]` with `"default": null`,
and a `title` for every field. A model needs none of it: the argument is already missing from
`required`. A call that passes an explicit null still works, because the tool's own signature
validates it. Output schemas stay as they are; clients that call tools from code read them.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from fastmcp.server.transforms import GetToolNext, Transform
from fastmcp.tools import Tool
from fastmcp.utilities.versions import VersionSpec

_NULL = {"type": "null"}


def compact_schema(node: dict[str, Any]) -> dict[str, Any]:
    """`node` without generated titles, null defaults and the null half of an optional union."""
    out = {k: v for k, v in node.items() if k != "title"}

    # A non-null default means null is a value of its own there, so the union stays.
    if out.get("default") is None:
        out.pop("default", None)
        for key in ("anyOf", "oneOf"):
            variants = out.get(key)
            if not isinstance(variants, list) or _NULL not in variants:
                continue
            rest = [v for v in variants if v != _NULL]
            if len(rest) == 1 and isinstance(rest[0], dict):
                del out[key]
                out = {**rest[0], **out}
                out.pop("title", None)
            elif rest:
                out[key] = rest

    for key in ("anyOf", "oneOf"):
        if isinstance(out.get(key), list):
            out[key] = [compact_schema(v) if isinstance(v, dict) else v for v in out[key]]
    for key in ("items", "additionalProperties"):
        if isinstance(out.get(key), dict):
            out[key] = compact_schema(out[key])
    for key in ("properties", "$defs"):  # maps of name to schema: `title` is a name here
        if isinstance(out.get(key), dict):
            out[key] = {
                name: compact_schema(v) if isinstance(v, dict) else v
                for name, v in out[key].items()
            }
    return out


class SchemaCompactionTransform(Transform):
    """Compact every tool's input schema wherever the server lists or resolves it."""

    async def list_tools(self, tools: Sequence[Tool]) -> Sequence[Tool]:
        return [t.model_copy(update={"parameters": compact_schema(t.parameters)}) for t in tools]

    async def get_tool(
        self, name: str, call_next: GetToolNext, *, version: VersionSpec | None = None
    ) -> Tool | None:
        tool = await call_next(name, version=version)
        if tool is None:
            return None
        return tool.model_copy(update={"parameters": compact_schema(tool.parameters)})
