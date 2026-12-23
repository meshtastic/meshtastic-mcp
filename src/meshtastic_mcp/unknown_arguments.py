# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Refuse an argument a tool does not take, and name the ones it does."""

from __future__ import annotations

from typing import Any

from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import Middleware


class UnknownArgumentMiddleware(Middleware):
    """The refusal comes before the tool runs, so a caller can fix the name and retry."""

    async def on_call_tool(self, context: Any, call_next: Any) -> Any:
        arguments = context.message.arguments
        if arguments and context.fastmcp_context is not None:
            tool = await context.fastmcp_context.fastmcp.get_tool(context.message.name)
            if tool is not None:
                takes = tool.parameters.get("properties", {}).keys()
                unknown = sorted(arguments.keys() - takes)
                if unknown:
                    raise ToolError(
                        f"{context.message.name} takes no {', '.join(unknown)}. "
                        f"It takes: {', '.join(sorted(takes)) or 'nothing'}."
                    )
        return await call_next(context)
