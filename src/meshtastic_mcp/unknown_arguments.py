# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Take the radio as `node` or `port`, and refuse an argument a tool does not take."""

from __future__ import annotations

from typing import Any

from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import Middleware

from . import tool_meta

_RADIO_ARGS = ("node", "port")


def _radio_by_either_name(name: str, props: dict[str, Any], arguments: dict[str, Any]) -> dict:
    """`arguments` with the radio under the name this tool uses. Elsewhere `port` is a TCP or
    hub port, or a recorder filter, and has no other name."""
    known = tool_meta.META.get(name)
    if known is None or (known.port in ("not_device", "hub") and name != "claim"):
        return arguments
    own = next((a for a in _RADIO_ARGS if a in props), None)
    if own is None:
        return arguments
    other = _RADIO_ARGS[1 - _RADIO_ARGS.index(own)]
    if other in props or other not in arguments:
        return arguments
    given = arguments[other]
    if given is not None and arguments.get(own) not in (None, given):
        raise ToolError(f"{name} got two radios; pass one, as `node` or `port`.")
    rest = {k: v for k, v in arguments.items() if k != other}
    return rest if given is None else {**rest, own: given}


class UnknownArgumentMiddleware(Middleware):
    """The refusal comes before the tool runs, so a caller can fix the name and retry."""

    async def on_call_tool(self, context: Any, call_next: Any) -> Any:
        arguments = context.message.arguments
        if arguments and context.fastmcp_context is not None:
            tool = await context.fastmcp_context.fastmcp.get_tool(context.message.name)
            if tool is not None:
                props = tool.parameters.get("properties", {})
                named = _radio_by_either_name(context.message.name, props, arguments)
                if named is not arguments:
                    arguments = named
                    message = context.message.model_copy(update={"arguments": arguments})
                    context = context.copy(message=message)
                takes = props.keys()
                unknown = sorted(arguments.keys() - takes)
                if unknown:
                    raise ToolError(
                        f"{context.message.name} takes no {', '.join(unknown)}. "
                        f"It takes: {', '.join(sorted(takes)) or 'nothing'}."
                    )
        return await call_next(context)
