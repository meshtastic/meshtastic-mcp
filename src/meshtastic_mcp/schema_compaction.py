# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Compact MCP `tools/list` schemas to reduce token overhead without changing tool contracts.

- Strips `outputSchema` from `tools/list` wire payloads (preserving Python return types and
  `structuredContent` validation on `call_tool`).
- Unwraps Pydantic's optional `anyOf`/`oneOf: [<T>, {"type": "null"}]` into `<T>` and removes
  redundant `"default": null` entries.
- Strips auto-generated JSON Schema `title` keys recursively from `inputSchema`.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from fastmcp.server.transforms import GetToolNext, Transform
from fastmcp.tools import Tool
from fastmcp.utilities.versions import VersionSpec

MAX_DESCRIPTION_CHARS = 250


def compact_input_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Return a compact JSON Schema object with no optional-null `anyOf` or auto-`title` noise."""
    out: dict[str, Any] = {
        "type": "object",
        "additionalProperties": schema.get("additionalProperties", False),
    }

    raw_props = schema.get("properties")
    props: dict[str, Any] = {}
    if isinstance(raw_props, dict):
        for key, prop in raw_props.items():
            if isinstance(prop, dict):
                props[key] = _compact_schema_node(prop)
    out["properties"] = props

    required = schema.get("required")
    if isinstance(required, list) and required:
        out["required"] = [r for r in required if r in props]

    defs = schema.get("$defs")
    if isinstance(defs, dict) and defs:
        out["$defs"] = {k: _compact_schema_node(v) for k, v in defs.items() if isinstance(v, dict)}
    return out


def _compact_schema_node(node: dict[str, Any]) -> dict[str, Any]:
    cleaned = dict(node)
    cleaned.pop("title", None)

    for union_key in ("anyOf", "oneOf"):
        variants = cleaned.get(union_key)
        if isinstance(variants, list):
            non_null = [v for v in variants if v != {"type": "null"}]
            if len(non_null) == 1 and isinstance(non_null[0], dict):
                cleaned.pop(union_key)
                merged = _compact_schema_node(non_null[0])
                for k, v in cleaned.items():
                    if k not in merged:
                        merged[k] = v
                cleaned = merged
            elif len(non_null) < len(variants):
                cleaned[union_key] = [
                    _compact_schema_node(v) if isinstance(v, dict) else v for v in non_null
                ]
            else:
                cleaned[union_key] = [
                    _compact_schema_node(v) if isinstance(v, dict) else v for v in variants
                ]

    if "default" in cleaned and cleaned["default"] is None:
        cleaned.pop("default")

    if isinstance(cleaned.get("items"), dict):
        cleaned["items"] = _compact_schema_node(cleaned["items"])
    if isinstance(cleaned.get("additionalProperties"), dict):
        cleaned["additionalProperties"] = _compact_schema_node(cleaned["additionalProperties"])
    if isinstance(cleaned.get("properties"), dict):
        cleaned["properties"] = {
            k: _compact_schema_node(v) if isinstance(v, dict) else v
            for k, v in cleaned["properties"].items()
        }
    return cleaned


class SchemaCompactionTransform(Transform):
    """Strip `outputSchema` from `tools/list` and compact `inputSchema` without altering calls."""

    async def list_tools(self, tools: Sequence[Tool]) -> Sequence[Tool]:
        return [
            t.model_copy(
                update={
                    "parameters": compact_input_schema(t.parameters),
                    "output_schema": None,
                }
            )
            for t in tools
        ]

    async def get_tool(
        self, name: str, call_next: GetToolNext, *, version: VersionSpec | None = None
    ) -> Tool | None:
        tool = await call_next(name, version=version)
        if tool is None:
            return None
        # Keep output_schema intact on execution so structured_content and TypedDict validation
        # remain 100% backwards-compatible.
        return tool.model_copy(update={"parameters": compact_input_schema(tool.parameters)})
