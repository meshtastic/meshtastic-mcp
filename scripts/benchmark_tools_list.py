#!/usr/bin/env python3
# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Reproducible benchmark and CI gate for MCP `tools/list` schema compaction.

Measures both:
- `all_defined`: every tool defined across `src/meshtastic_mcp/tools/*.py` (capability-gated
  or not), comparing raw uncompacted schemas against `SchemaCompactionTransform`. Deterministic
  across any host or CI runner regardless of installed binaries.
- `host_live`: the actual `server.app.list_tools()` payload advertised on this host.

Usage:
    python scripts/benchmark_tools_list.py           # human-readable table
    python scripts/benchmark_tools_list.py --json    # machine-readable JSON
    python scripts/benchmark_tools_list.py --check   # fail if any compaction invariant regresses
"""

from __future__ import annotations

import argparse
import ast
import asyncio
import importlib
import json
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from fastmcp.tools import Tool

from meshtastic_mcp import schema_compaction, server, toolsets


def _is_tool_decorator(node: ast.expr) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr == "tool" and isinstance(func.value, ast.Name) and func.value.id == "app"
    return isinstance(func, ast.Name) and func.id.endswith("_tool")


def discover_all_tool_functions() -> dict[str, Callable[..., Any]]:
    """Return every tool function defined under `meshtastic_mcp.tools`, gated or not."""
    tools_dir = Path(server.__file__).parent / "tools"
    found: dict[str, Callable[..., Any]] = {}
    for source in sorted(tools_dir.glob("*.py")):
        module = importlib.import_module(f"meshtastic_mcp.tools.{source.stem}")
        for node in ast.parse(source.read_text(encoding="utf-8")).body:
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and any(
                _is_tool_decorator(d) for d in node.decorator_list
            ):
                found[node.name] = getattr(module, node.name)
    return found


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


def _has_schema_title(obj: Any) -> bool:
    if isinstance(obj, dict):
        if "title" in obj:
            return True
        return any(_has_schema_title(v) for v in obj.values())
    if isinstance(obj, list):
        return any(_has_schema_title(v) for v in obj)
    return False


def measure_tools(tools: Sequence[Tool]) -> dict[str, Any]:
    """Compute wire size, approximate token count (bytes/4), and schema-hygiene metrics."""
    wire = [t.to_mcp_tool().model_dump(by_alias=True, exclude_none=True) for t in tools]
    serialized = json.dumps(wire, separators=(",", ":"))
    json_bytes = len(serialized.encode("utf-8"))
    desc_lengths = [len(w.get("description") or "") for w in wire]
    over_limit = [
        (w["name"], len(w.get("description") or ""))
        for w in wire
        if len(w.get("description") or "") >= schema_compaction.MAX_DESCRIPTION_CHARS
    ]
    empty_desc = [w["name"] for w in wire if not (w.get("description") or "").strip()]
    output_schema_tools = [w["name"] for w in wire if "outputSchema" in w]
    null_union_tools = [w["name"] for w in wire if _has_null_union(w.get("inputSchema", {}))]
    title_tools = [w["name"] for w in wire if _has_schema_title(w.get("inputSchema", {}))]

    return {
        "tool_count": len(wire),
        "json_bytes": json_bytes,
        "est_tokens_bytes_div_4": json_bytes // 4,
        "avg_description_chars": round(sum(desc_lengths) / len(desc_lengths), 1)
        if desc_lengths
        else 0.0,
        "max_description_chars": max(desc_lengths, default=0),
        "descriptions_over_limit": over_limit,
        "empty_descriptions": empty_desc,
        "with_output_schema": len(output_schema_tools),
        "with_null_anyof": len(null_union_tools),
        "with_input_schema_title": len(title_tools),
        "output_schema_tools": output_schema_tools,
        "null_anyof_tools": null_union_tools,
        "input_schema_title_tools": title_tools,
    }


def run_benchmark() -> dict[str, Any]:
    """Run the reproducible benchmark over all defined tools and the live host server."""
    all_fns = discover_all_tool_functions()
    raw_tools = [
        Tool.from_function(fn).model_copy(update={"annotations": server._annotations_for(name)})
        for name, fn in all_fns.items()
    ]
    compactor = schema_compaction.SchemaCompactionTransform()
    compacted_all = asyncio.run(compactor.list_tools(raw_tools))
    core_only = [t for t in compacted_all if toolsets.toolset_of(t.name) == toolsets.CORE]
    live_tools = asyncio.run(server.app.list_tools())

    raw_metrics = measure_tools(raw_tools)
    compacted_metrics = measure_tools(compacted_all)
    core_metrics = measure_tools(core_only)
    live_metrics = measure_tools(live_tools)

    saved_bytes = raw_metrics["json_bytes"] - compacted_metrics["json_bytes"]
    saved_pct = (
        round(100.0 * saved_bytes / raw_metrics["json_bytes"], 1)
        if raw_metrics["json_bytes"]
        else 0.0
    )

    return {
        "max_description_chars_limit": schema_compaction.MAX_DESCRIPTION_CHARS,
        "all_defined_uncompacted": raw_metrics,
        "all_defined_compacted": compacted_metrics,
        "core_toolset_opt_in": core_metrics,
        "compaction_savings_bytes": saved_bytes,
        "compaction_savings_pct": saved_pct,
        "host_live": live_metrics,
    }


def check_invariants(report: dict[str, Any]) -> list[str]:
    """Return a list of invariant violations (empty means pass)."""
    errors: list[str] = []
    for label in ("all_defined_compacted", "host_live"):
        m = report[label]
        if m["with_output_schema"]:
            errors.append(
                f"{label}: {m['with_output_schema']} tool(s) still advertise outputSchema: "
                f"{m['output_schema_tools'][:5]}"
            )
        if m["with_null_anyof"]:
            errors.append(
                f"{label}: {m['with_null_anyof']} tool(s) still have nullable anyOf/oneOf: "
                f"{m['null_anyof_tools'][:5]}"
            )
        if m["with_input_schema_title"]:
            errors.append(
                f"{label}: {m['with_input_schema_title']} tool(s) still have inputSchema title: "
                f"{m['input_schema_title_tools'][:5]}"
            )
        if m["empty_descriptions"]:
            errors.append(f"{label}: empty descriptions on {m['empty_descriptions'][:5]}")
        if m["descriptions_over_limit"]:
            errors.append(
                f"{label}: {len(m['descriptions_over_limit'])} tool(s) >= "
                f"{report['max_description_chars_limit']} chars: "
                f"{m['descriptions_over_limit'][:5]}"
            )
    return errors


def _format_table(report: dict[str, Any]) -> str:
    rows = [
        ("all defined (uncompacted)", report["all_defined_uncompacted"]),
        ("all defined (compacted)", report["all_defined_compacted"]),
        ("core toolset (`MESHTASTIC_MCP_TOOLSETS=core`)", report["core_toolset_opt_in"]),
        ("host live (`tools/list`)", report["host_live"]),
    ]
    lines = [
        "| Surface | Tools | JSON bytes | ~Tokens (bytes/4) | Avg desc | Max desc "
        "| outputSchema | anyOf null | inputSchema title |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for name, m in rows:
        lines.append(
            f"| {name} | {m['tool_count']} | {m['json_bytes']:,} | "
            f"{m['est_tokens_bytes_div_4']:,} | {m['avg_description_chars']} | "
            f"{m['max_description_chars']} | {m['with_output_schema']} | "
            f"{m['with_null_anyof']} | {m['with_input_schema_title']} |"
        )
    lines.append(
        f"\nSchema compaction savings (all {report['all_defined_compacted']['tool_count']} tools): "
        f"-{report['compaction_savings_bytes']:,} bytes (-{report['compaction_savings_pct']}%)"
    )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="Emit JSON instead of a Markdown table")
    parser.add_argument(
        "--check",
        action="store_true",
        help="Exit non-zero if any schema compaction or description-length invariant fails",
    )
    args = parser.parse_args(argv)

    report = run_benchmark()
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(_format_table(report))

    if args.check:
        errors = check_invariants(report)
        if errors:
            for err in errors:
                print(f"FAIL: {err}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
