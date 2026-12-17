# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""MCP schema compaction, strict input safety, dynamic instructions, and response guards."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.server.transforms import GetToolNext, Transform
from fastmcp.tools import Tool, ToolResult
from fastmcp.utilities.versions import VersionSpec
from mcp import types as mt

from . import toolsets

MAX_RESPONSE_BYTES = 24_000
_MAX_STRING_CHARS = 8_000


# ---------------------------------------------------------------------------
# Schema compaction (flat strict object, no root anyOf/oneOf, no null bloat)
# ---------------------------------------------------------------------------


def compact_input_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Return a flat strict JSON Schema object with minimal token overhead.

    - Guarantees `type: "object"`, `additionalProperties: False`, and no root `anyOf`/`oneOf`.
    - Simplifies Pydantic's optional `{"anyOf": [<T>, {"type": "null"}]}` into `<T>`.
    - Strips redundant auto-generated property `title` keys and `"default": null` noise.
    """
    out: dict[str, Any] = {
        "type": "object",
        "additionalProperties": False,
    }
    raw_props = schema.get("properties")
    props: dict[str, Any] = {}
    if isinstance(raw_props, dict):
        for key, prop in raw_props.items():
            if isinstance(prop, dict):
                props[key] = _compact_prop(prop)
    out["properties"] = props

    required = schema.get("required")
    if isinstance(required, list) and required:
        out["required"] = [r for r in required if r in props]

    defs = schema.get("$defs")
    if isinstance(defs, dict) and defs:
        out["$defs"] = {k: _compact_prop(v) for k, v in defs.items() if isinstance(v, dict)}
    return out


def _compact_prop(prop: dict[str, Any]) -> dict[str, Any]:
    cleaned = dict(prop)
    cleaned.pop("title", None)

    # Collapse `anyOf: [non_null, {"type": "null"}]` (Pydantic Optional[T]) into non_null.
    for union_key in ("anyOf", "oneOf"):
        variants = cleaned.get(union_key)
        if isinstance(variants, list):
            non_null = [v for v in variants if v != {"type": "null"}]
            if len(non_null) == 1 and isinstance(non_null[0], dict):
                cleaned.pop(union_key)
                merged = _compact_prop(non_null[0])
                for k, v in cleaned.items():
                    if k not in merged:
                        merged[k] = v
                cleaned = merged
            elif len(non_null) < len(variants):
                cleaned[union_key] = [
                    _compact_prop(v) if isinstance(v, dict) else v for v in non_null
                ]

    if "default" in cleaned and cleaned["default"] is None:
        cleaned.pop("default")

    if isinstance(cleaned.get("items"), dict):
        cleaned["items"] = _compact_prop(cleaned["items"])
    if isinstance(cleaned.get("properties"), dict):
        cleaned["properties"] = {
            k: _compact_prop(v) if isinstance(v, dict) else v
            for k, v in cleaned["properties"].items()
        }
    return cleaned


class SchemaCompactionTransform(Transform):
    """Normalize tool schemas on `tools/list` and `get_tool` for token efficiency and strictness."""

    def _transform_tool(self, tool: Tool) -> Tool:
        compact_params = compact_input_schema(tool.parameters)
        # Drop output_schema from the wire listing to save thousands of tokens (MCP clients
        # do not display outputSchema to LLMs and generic dict stubs add pure overhead).
        return tool.model_copy(
            update={
                "parameters": compact_params,
                "output_schema": None,
                "meta": None,
                "tags": set(),
            }
        )

    async def list_tools(self, tools: Sequence[Tool]) -> Sequence[Tool]:
        return [self._transform_tool(t) for t in tools]

    async def get_tool(
        self, name: str, call_next: GetToolNext, *, version: VersionSpec | None = None
    ) -> Tool | None:
        tool = await call_next(name, version=version)
        if tool is None:
            return None
        return self._transform_tool(tool)


# ---------------------------------------------------------------------------
# Response sanitization & payload capping
# ---------------------------------------------------------------------------

_PRESERVE_RAW_KEYS = frozenset({"data"})


def _json_bytes(value: Any) -> bytes:
    return json.dumps(value, separators=(",", ":"), default=str).encode("utf-8")


def _truncate_utf8(text: str, max_bytes: int) -> str:
    """Truncate `text` cleanly to at most `max_bytes` UTF-8 bytes without splitting codepoints."""
    if max_bytes <= 0:
        return ""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    return raw[:max_bytes].decode("utf-8", errors="ignore")


def _fit_json_preview(raw_text: str, max_bytes: int) -> dict[str, Any]:
    """Build a truncated preview dict whose final JSON-encoded length is <= `max_bytes`."""
    base: dict[str, Any] = {
        "truncated": True,
        "max_bytes": max_bytes,
        "preview": "",
        "hint": "Response exceeded size cap; narrow query window or filters.",
    }
    overhead = len(_json_bytes(base))
    if overhead >= max_bytes:
        return {"truncated": True, "max_bytes": max_bytes}

    # Binary search on raw_text prefix length so JSON escaping (e.g. backslashes/quotes)
    # is measured on the FINAL serialized payload and can never exceed `max_bytes`.
    lo, hi = 0, min(len(raw_text), max_bytes - overhead)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        candidate = {**base, "preview": raw_text[:mid]}
        if len(_json_bytes(candidate)) <= max_bytes:
            lo = mid
        else:
            hi = mid - 1
    return {**base, "preview": raw_text[:lo]}


def strip_nulls(value: Any, *, preserve_top_keys: frozenset[str] = frozenset()) -> Any:
    """Recursively remove `None` values from dicts while preserving semantic falsy values,
    explicit empty dicts (such as diff maps), and caller-owned `data` payloads.
    """
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            if k in _PRESERVE_RAW_KEYS:
                if v is not None:
                    out[k] = v
                continue
            if v is None and k not in preserve_top_keys:
                continue
            out[k] = strip_nulls(v)
        return out
    if isinstance(value, list):
        return [strip_nulls(item) for item in value]
    return value


def cap_payload(value: Any, *, max_bytes: int = MAX_RESPONSE_BYTES) -> Any:
    """Ensure the final serialized payload stays strictly within `max_bytes` UTF-8 bytes.

    Trims large lists or long strings gracefully and marks truncation with counts so an
    agent knows to narrow filters instead of blowing up context.
    """
    cleaned = strip_nulls(value)
    if isinstance(cleaned, str):
        if len(cleaned.encode("utf-8")) <= max_bytes:
            return cleaned
        suffix = f"\n...[truncated to {max_bytes} bytes; narrow filters]"
        budget = max(0, max_bytes - len(suffix.encode("utf-8")))
        return _truncate_utf8(cleaned, budget) + suffix

    if len(_json_bytes(cleaned)) <= max_bytes:
        return cleaned

    if isinstance(cleaned, list):
        envelope_overhead = len(
            _json_bytes(
                {
                    "items": [],
                    "truncated": True,
                    "returned_count": len(cleaned),
                    "total_count": len(cleaned),
                    "omitted_count": len(cleaned),
                    "hint": "Payload capped for context efficiency; narrow filters or lower limit.",
                }
            )
        )
        kept, omitted = _trim_list(cleaned, max(0, max_bytes - envelope_overhead))
        res: dict[str, Any] = {
            "items": kept,
            "truncated": True,
            "returned_count": len(kept),
            "total_count": len(cleaned),
            "omitted_count": omitted,
            "hint": "Payload capped for context efficiency; narrow filters or lower limit.",
        }
        if len(_json_bytes(res)) <= max_bytes:
            return res
        return _fit_json_preview(_json_bytes(cleaned).decode("utf-8"), max_bytes)

    if isinstance(cleaned, dict):
        trimmed = dict(cleaned)
        for key in sorted(
            trimmed.keys(),
            key=lambda k: len(_json_bytes(trimmed[k])),
            reverse=True,
        ):
            val = trimmed[key]
            if isinstance(val, list) and val:
                budget = max(0, min(max_bytes // 2, max_bytes - 512))
                kept, omitted = _trim_list(val, budget)
                if omitted > 0:
                    trimmed[key] = kept
                    trimmed["truncated"] = True
                    trimmed[f"{key}_total"] = len(val)
                    trimmed[f"{key}_omitted"] = omitted
            elif isinstance(val, str) and len(val.encode("utf-8")) > _MAX_STRING_CHARS:
                trimmed[key] = _truncate_utf8(val, _MAX_STRING_CHARS) + "...[truncated]"
                trimmed["truncated"] = True
            if len(_json_bytes(trimmed)) <= max_bytes:
                return trimmed

        return _fit_json_preview(_json_bytes(trimmed).decode("utf-8"), max_bytes)

    return cleaned


def _trim_list(items: list[Any], budget_bytes: int) -> tuple[list[Any], int]:
    kept: list[Any] = []
    used = 2  # []
    for item in items:
        item_bytes = len(_json_bytes(item)) + (1 if kept else 0)
        if used + item_bytes > budget_bytes:
            break
        kept.append(item)
        used += item_bytes
    return kept, len(items) - len(kept)


def _sanitize_tool_result(result: ToolResult, *, max_bytes: int = MAX_RESPONSE_BYTES) -> ToolResult:
    """Apply null stripping and payload capping to a FastMCP `ToolResult`."""
    if result.is_error:
        return result

    if result.structured_content is not None:
        raw = result.structured_content
        # Unwrap FastMCP's `{"result": ...}` envelope for primitive/list returns if present.
        if isinstance(raw, dict) and list(raw.keys()) == ["result"]:
            capped = cap_payload(raw["result"], max_bytes=max_bytes)
            text = (
                capped
                if isinstance(capped, str)
                else json.dumps(capped, separators=(",", ":"), default=str)
            )
            structured = capped if isinstance(capped, dict) else None
            return ToolResult(
                content=[mt.TextContent(type="text", text=text)],
                structured_content=structured,
                meta=result.meta,
                is_error=False,
            )
        capped = cap_payload(raw, max_bytes=max_bytes)
        text = json.dumps(capped, separators=(",", ":"), default=str)
        return ToolResult(
            content=[mt.TextContent(type="text", text=text)],
            structured_content=capped if isinstance(capped, dict) else None,
            meta=result.meta,
            is_error=False,
        )

    # Plain TextContent path (e.g. tools returning str or list without structured_content).
    if (
        result.content
        and len(result.content) == 1
        and isinstance(result.content[0], mt.TextContent)
    ):
        raw_text = result.content[0].text
        try:
            parsed = json.loads(raw_text)
        except (ValueError, TypeError):
            capped_text = cap_payload(raw_text, max_bytes=max_bytes)
            if capped_text != raw_text:
                return ToolResult(
                    content=[mt.TextContent(type="text", text=str(capped_text))],
                    meta=result.meta,
                    is_error=False,
                )
            return result
        capped = cap_payload(parsed, max_bytes=max_bytes)
        new_text = (
            capped
            if isinstance(capped, str)
            else json.dumps(capped, separators=(",", ":"), default=str)
        )
        return ToolResult(
            content=[mt.TextContent(type="text", text=new_text)],
            structured_content=capped if isinstance(capped, dict) else None,
            meta=result.meta,
            is_error=False,
        )

    return result


# ---------------------------------------------------------------------------
# Middleware: dynamic instructions + strict unknown-arg rejection + response cap
# ---------------------------------------------------------------------------


class ServerGuardMiddleware(Middleware):
    """Enforce per-caller instructions, strict unknown-key rejection, and response capping."""

    def __init__(self, *, max_response_bytes: int = MAX_RESPONSE_BYTES) -> None:
        self._max_response_bytes = max_response_bytes

    async def on_initialize(
        self,
        context: MiddlewareContext[mt.InitializeRequest],
        call_next: CallNext[mt.InitializeRequest, mt.InitializeResult | None],
    ) -> mt.InitializeResult | None:
        result = await call_next(context)
        if result is None or context.fastmcp_context is None:
            return result
        visible = await context.fastmcp_context.fastmcp.list_tools()
        instructions = toolsets.build_instructions(visible)
        return result.model_copy(update={"instructions": instructions})

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        # Validate unknown keys BEFORE invoking the tool handler or touching any backend.
        args = context.message.arguments or {}
        if isinstance(args, dict) and args and context.fastmcp_context is not None:
            tool = await context.fastmcp_context.fastmcp.get_tool(context.message.name)
            if tool is not None:
                allowed = set((tool.parameters.get("properties") or {}).keys())
                unknown = sorted(set(args.keys()) - allowed)
                if unknown:
                    raise ToolError(
                        f"Unknown argument(s) for `{context.message.name}`: "
                        f"{', '.join(unknown)}. Allowed: {', '.join(sorted(allowed)) or '(none)'}"
                    )

        result = await call_next(context)
        return _sanitize_tool_result(result, max_bytes=self._max_response_bytes)
