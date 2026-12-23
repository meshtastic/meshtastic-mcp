#!/usr/bin/env python3
# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only
"""Measure what `tools/list` costs a client, and hold its input schemas to a budget.

`every tool` covers each function registered under `tools/` but the `legacy` ones, whether or not
its capability is present, so it is the same on every host. `default list` is what this host
advertises with no `MESHTASTIC_MCP_TOOLSETS` set.

    uv run python scripts/benchmark_tools_list.py           # a table
    uv run python scripts/benchmark_tools_list.py --check   # exit 1 over budget
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import logging
import os
import pkgutil
import sys
from collections.abc import Sequence
from typing import Any

# Codex compacts an input schema larger than this, dropping descriptions.
MAX_INPUT_SCHEMA_BYTES = 5000


def _size(value: Any) -> int:
    return len(json.dumps(value, separators=(",", ":")).encode())


def _wire(tools: Sequence[Any]) -> list[dict[str, Any]]:
    return [t.to_mcp_tool().model_dump(by_alias=True, exclude_none=True) for t in tools]


def every_tool() -> list[Any]:
    """Every tool function but the `legacy` ones, compacted as the server lists it."""
    from fastmcp.tools import Tool

    from meshtastic_mcp import tool_meta, tools, toolsets
    from meshtastic_mcp.schema_compaction import SchemaCompactionTransform

    found = {}
    for info in pkgutil.iter_modules(tools.__path__):
        module = importlib.import_module(f"{tools.__name__}.{info.name}")
        for name in tool_meta.META.keys() & vars(module).keys():
            fn = getattr(module, name)
            if getattr(fn, "__module__", None) == module.__name__:  # not `app`, the server
                found[name] = Tool.from_function(fn)
    # The hidden pre-1.0 names go in 1.1.
    ordered = [found[n] for n in sorted(found) if toolsets.toolset_of(n) != toolsets.LEGACY]
    return list(asyncio.run(SchemaCompactionTransform().list_tools(ordered)))


def default_list() -> list[Any]:
    from meshtastic_mcp import server

    return list(asyncio.run(server.app.list_tools()))


def over_budget(wire: Sequence[dict[str, Any]]) -> list[str]:
    return [
        f"{t['name']}: input schema is {_size(t['inputSchema']):,} bytes,"
        f" over {MAX_INPUT_SCHEMA_BYTES:,}"
        for t in wire
        if _size(t["inputSchema"]) > MAX_INPUT_SCHEMA_BYTES
    ]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--check", action="store_true", help="exit 1 when a schema is over budget")
    args = parser.parse_args(argv)
    os.environ.pop("MESHTASTIC_MCP_TOOLSETS", None)
    logging.disable(logging.CRITICAL)

    print("| Surface | Tools | Bytes | Input schemas | Output schemas | Largest input schema |")
    print("| --- | ---: | ---: | ---: | ---: | --- |")
    everything = _wire(every_tool())
    for label, wire in (("every tool", everything), ("default list", _wire(default_list()))):
        largest = max(wire, key=lambda t: _size(t["inputSchema"]))
        print(
            f"| {label} | {len(wire)} | {_size(wire):,}"
            f" | {sum(_size(t['inputSchema']) for t in wire):,}"
            f" | {sum(_size(t.get('outputSchema', {})) for t in wire):,}"
            f" | `{largest['name']}` {_size(largest['inputSchema']):,} |"
        )
    problems = over_budget(everything)
    for problem in problems:
        print(f"over budget: {problem}", file=sys.stderr)
    return 1 if args.check and problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
