# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Strict unknown-argument rejection and scoped response-size guards for MCP tool calls.

- Unknown arguments are rejected before any tool handler or hardware backend is touched.
- Oversized responses from non-self-limiting tools are capped to `MAX_RESPONSE_BYTES`
  (configurable via `MESHTASTIC_MCP_MAX_RESPONSE_BYTES`, `0` to disable, or `>= 256`), while
  preserving critical operational fields (`job_id`, `status`, `exit_code`, `restore_errors`, etc.)
  and retaining the trailing end of `*_tail` diagnostic fields.
- Responses already within budget are returned untouched (never stripping semantic `None`
  fields such as `tx_confirmed: null` or `measured_avg_dbm: null`).
- Tools that are unbounded by design (`list_nodes`, `list_sdk_nodes`), implement their own
  `total_matched`/`dropped` overflow protocol (`query_logs`, `query_packets`, `query_events`,
  `query_telemetry`), or return raw binary image data (`capture_screen_camera`) are exempted
  from response capping.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from typing import Any

from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools import ToolResult
from mcp import types as mt

MAX_RESPONSE_BYTES_ENV = "MESHTASTIC_MCP_MAX_RESPONSE_BYTES"
MIN_RESPONSE_BYTES = 256
MAX_RESPONSE_BYTES = 24_000
_MAX_STRING_BYTES = 8_000

# Tools that already own their overflow/pagination contract or return binary image data.
SELF_LIMITING_TOOLS: frozenset[str] = frozenset(
    {
        # Unbounded by design (caller controls `limit` / `format="table"`).
        "list_nodes",
        "list_sdk_nodes",
        # Windowed recorder queries with `total_matched` / `dropped` bisection protocol.
        "query_logs",
        "query_packets",
        "query_events",
        "query_telemetry",
        # Base64-encoded PNG image payload; truncating corrupts the image.
        "capture_screen_camera",
    }
)

# Operational identifiers, terminal states, and safety diagnostics kept outside truncation.
_PROTECTED_KEYS: frozenset[str] = frozenset(
    {
        "ok",
        "status",
        "job_id",
        "build_id",
        "session_id",
        "id",
        "exit_code",
        "error",
        "worker_error",
        "config_restored",
        "restore_errors",
        "silent_steps_dbm",
        "tx_confirmed",
        "tx_unconfirmed_reason",
        "path",
        "pcap_path",
        "log_path",
        "out_dir",
        "outdir",
    }
)


def configured_max_response_bytes(env: Mapping[str, str] | None = None) -> int | None:
    """Resolve `MESHTASTIC_MCP_MAX_RESPONSE_BYTES` (`0` disables; else `>= MIN_RESPONSE_BYTES`)."""
    env = os.environ if env is None else env
    raw = (env.get(MAX_RESPONSE_BYTES_ENV) or "").strip()
    if not raw:
        return MAX_RESPONSE_BYTES
    try:
        parsed = int(raw)
    except ValueError as exc:
        raise ValueError(
            f"{MAX_RESPONSE_BYTES_ENV} must be 0 or an integer >= {MIN_RESPONSE_BYTES}, got {raw!r}"
        ) from exc
    if parsed == 0:
        return None
    if parsed < MIN_RESPONSE_BYTES:
        raise ValueError(
            f"{MAX_RESPONSE_BYTES_ENV} must be 0 or >= {MIN_RESPONSE_BYTES}, got {parsed}"
        )
    return parsed


def _json_bytes(value: Any) -> bytes:
    return json.dumps(value, separators=(",", ":"), default=str).encode("utf-8")


def _truncate_utf8(text: str, max_bytes: int) -> str:
    """Truncate `text` from the end to at most `max_bytes` UTF-8 bytes cleanly."""
    if max_bytes <= 0:
        return ""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    return raw[:max_bytes].decode("utf-8", errors="ignore")


def _truncate_utf8_tail(text: str, max_bytes: int) -> str:
    """Keep the trailing `max_bytes` UTF-8 bytes of `text` without splitting codepoints."""
    if max_bytes <= 0:
        return ""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    tail = raw[-max_bytes:]
    # Skip any leading UTF-8 continuation bytes (10xxxxxx) before decoding.
    i = 0
    while i < len(tail) and (tail[i] & 0xC0) == 0x80:
        i += 1
    return tail[i:].decode("utf-8", errors="ignore")


def _trim_list(
    items: list[Any], budget_bytes: int, *, keep_tail: bool = False
) -> tuple[list[Any], int]:
    """Keep a prefix (or suffix when `keep_tail=True`) of `items` fitting within `budget_bytes`."""
    kept: list[Any] = []
    used = 2  # []
    ordered = reversed(items) if keep_tail else iter(items)
    for item in ordered:
        item_bytes = len(_json_bytes(item)) + (1 if kept else 0)
        if used + item_bytes > budget_bytes:
            break
        kept.append(item)
        used += item_bytes
    if keep_tail:
        kept.reverse()
    return kept, len(items) - len(kept)


def _fit_json_preview(
    raw_text: str,
    max_bytes: int,
    *,
    preserved: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a truncated fallback dict whose final JSON-encoded size is strictly `<= max_bytes`.

    Reserves protected operational/recovery fields FIRST, then adds generic hint and preview
    only from whatever byte budget remains.
    """
    base: dict[str, Any] = {"truncated": True}
    with_max = {**base, "max_bytes": max_bytes}
    if len(_json_bytes(with_max)) <= max_bytes:
        base = with_max

    if preserved:
        for k, v in sorted(preserved.items(), key=lambda kv: len(_json_bytes(kv[1]))):
            if k in base:
                continue
            candidate = {**base, k: v}
            if len(_json_bytes(candidate)) <= max_bytes:
                base[k] = v

    hint_candidate = {
        **base,
        "hint": "Response exceeded size cap; narrow query or filters.",
    }
    if len(_json_bytes(hint_candidate)) <= max_bytes:
        base = hint_candidate

    preview_base = {**base, "preview": ""}
    overhead = len(_json_bytes(preview_base))
    if overhead > max_bytes:
        return base

    # Binary search on raw_text prefix length so JSON escaping (quotes, backslashes, UTF-8)
    # is measured on the FINAL serialized payload and never exceeds `max_bytes`.
    lo, hi = 0, min(len(raw_text), max_bytes - overhead)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        candidate = {**base, "preview": raw_text[:mid]}
        if len(_json_bytes(candidate)) <= max_bytes:
            lo = mid
        else:
            hi = mid - 1
    return {**base, "preview": raw_text[:lo]}


def cap_payload(value: Any, *, max_bytes: int = MAX_RESPONSE_BYTES) -> Any:
    """Cap an oversized payload strictly within `max_bytes` UTF-8 bytes.

    Values already within `max_bytes` are returned completely untouched.
    """
    if isinstance(value, str):
        if len(value.encode("utf-8")) <= max_bytes:
            return value
        suffix = f"\n...[truncated to {max_bytes} bytes; narrow filters]"
        suffix_bytes = len(suffix.encode("utf-8"))
        if suffix_bytes >= max_bytes:
            return _truncate_utf8(value, max_bytes)
        return _truncate_utf8(value, max_bytes - suffix_bytes) + suffix

    if len(_json_bytes(value)) <= max_bytes:
        return value

    if isinstance(value, list):
        hint = "Payload capped for context efficiency; narrow filters or lower limit."
        envelope_overhead = len(
            _json_bytes(
                {
                    "items": [],
                    "truncated": True,
                    "returned_count": len(value),
                    "total_count": len(value),
                    "omitted_count": len(value),
                    "hint": hint,
                }
            )
        )
        kept, omitted = _trim_list(value, max(0, max_bytes - envelope_overhead))
        res: dict[str, Any] = {
            "items": kept,
            "truncated": True,
            "returned_count": len(kept),
            "total_count": len(value),
            "omitted_count": omitted,
            "hint": hint,
        }
        if len(_json_bytes(res)) <= max_bytes:
            return res
        return _fit_json_preview(_json_bytes(value).decode("utf-8"), max_bytes)

    if isinstance(value, dict):
        trimmed = dict(value)
        preserved = {k: value[k] for k in value if k in _PROTECTED_KEYS}
        str_cap = min(_MAX_STRING_BYTES, max(256, max_bytes // 3))

        # Trim non-protected largest fields first so identifiers and status survive intact.
        # Fields ending in `_tail` (log_tail, stdout_tail, stderr_tail) keep their trailing end.
        candidate_keys = [k for k in trimmed if k not in _PROTECTED_KEYS]
        for key in sorted(candidate_keys, key=lambda k: len(_json_bytes(trimmed[k])), reverse=True):
            val = trimmed[key]
            keep_tail = key.endswith("_tail")
            if isinstance(val, list) and val:
                budget = max(0, min(max_bytes // 2, max_bytes - 512))
                kept, omitted = _trim_list(val, budget, keep_tail=keep_tail)
                if omitted > 0:
                    trimmed[key] = kept
                    trimmed["truncated"] = True
                    trimmed[f"{key}_total"] = len(val)
                    trimmed[f"{key}_omitted"] = omitted
            elif isinstance(val, str) and len(val.encode("utf-8")) > str_cap:
                if keep_tail:
                    trimmed[key] = "...[truncated]\n" + _truncate_utf8_tail(val, str_cap)
                else:
                    trimmed[key] = _truncate_utf8(val, str_cap) + "...[truncated]"
                trimmed["truncated"] = True
            if len(_json_bytes(trimmed)) <= max_bytes:
                return trimmed

        return _fit_json_preview(
            _json_bytes(trimmed).decode("utf-8"), max_bytes, preserved=preserved
        )

    return value


def guard_tool_result(
    result: ToolResult,
    *,
    tool_name: str,
    max_bytes: int | None = MAX_RESPONSE_BYTES,
    exempt_tools: frozenset[str] = SELF_LIMITING_TOOLS,
) -> ToolResult:
    """Cap oversized `ToolResult` payloads for non-exempt tools; pass small/exempt results as-is."""
    if result.is_error or max_bytes is None or tool_name in exempt_tools:
        return result

    if result.structured_content is not None:
        raw = result.structured_content
        unwrapped = (
            raw["result"] if isinstance(raw, dict) and list(raw.keys()) == ["result"] else raw
        )
        raw_size = (
            len(unwrapped.encode("utf-8"))
            if isinstance(unwrapped, str)
            else len(_json_bytes(unwrapped))
        )
        if raw_size <= max_bytes:
            return result
        capped = cap_payload(unwrapped, max_bytes=max_bytes)
        text = (
            capped
            if isinstance(capped, str)
            else json.dumps(capped, separators=(",", ":"), default=str)
        )
        return ToolResult(
            content=[mt.TextContent(type="text", text=text)],
            structured_content=capped if isinstance(capped, dict) else None,
            meta=result.meta,
            is_error=False,
        )

    if (
        result.content
        and len(result.content) == 1
        and isinstance(result.content[0], mt.TextContent)
    ):
        raw_text = result.content[0].text
        if len(raw_text.encode("utf-8")) <= max_bytes:
            return result
        try:
            parsed = json.loads(raw_text)
        except (ValueError, TypeError):
            capped_text = cap_payload(raw_text, max_bytes=max_bytes)
            return ToolResult(
                content=[mt.TextContent(type="text", text=str(capped_text))],
                meta=result.meta,
                is_error=False,
            )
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


class ResponseGuardMiddleware(Middleware):
    """Reject unknown tool arguments early and cap oversized responses on non-exempt tools."""

    def __init__(
        self,
        *,
        max_response_bytes: int | None = MAX_RESPONSE_BYTES,
        exempt_tools: frozenset[str] = SELF_LIMITING_TOOLS,
    ) -> None:
        self._max_response_bytes = max_response_bytes
        self._exempt_tools = exempt_tools

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        # Reject unknown keys BEFORE invoking the tool handler or touching any backend.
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
        return guard_tool_result(
            result,
            tool_name=context.message.name,
            max_bytes=self._max_response_bytes,
            exempt_tools=self._exempt_tools,
        )
