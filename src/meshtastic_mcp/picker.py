# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Ask the human which radio a call means when several are attached and it names none.

Only a client that can show a form is asked. Any other answer than one of the listed radios
leaves the call with the error it always had: a radio is never picked by default.
"""

from __future__ import annotations

import contextlib
import hashlib
from collections.abc import Iterator, Mapping
from contextvars import ContextVar
from typing import Any

import anyio
from fastmcp import Context
from fastmcp.exceptions import ToolError
from fastmcp.server.elicitation import AcceptedElicitation
from mcp.types import ElicitRequest, ElicitRequestFormParams, InputRequiredResult

from . import connection, elicit

PICKED: ContextVar[str | None] = ContextVar("picked_radio", default=None)
"""The port the human picked for this call."""

_CARRIED = ";radio="


def carry(state: str) -> str:
    """`state` with this call's pick. A client answers only the latest question and sends back
    only its state, so a confirmation asked after the pick has to bring the pick along."""
    picked = PICKED.get()
    return state if picked is None else f"{state}{_CARRIED}{picked}"


def _carried(state: str | None) -> str | None:
    _, found, port = (state or "").rpartition(_CARRIED)
    return port if found else None


@contextlib.contextmanager
def picked(port: str | None) -> Iterator[None]:
    token = PICKED.set(port)
    try:
        yield
    finally:
        PICKED.reset(token)


def _binding(choices: Mapping[str, str]) -> str:
    return "radio:" + hashlib.sha256("\n".join(sorted(choices)).encode()).hexdigest()


async def ask(ctx: Context, tool_name: str) -> str | InputRequiredResult | None:
    """The port the human picked, the question to hand back to the client, or `None` when
    there is nothing to ask or nobody to ask."""
    if not elicit.can_ask(ctx):
        return None
    choices = await anyio.to_thread.run_sync(connection.radio_choices)
    if len(choices) < 2:
        return None
    message = f"Several radios are attached. Which one should {tool_name} use?"
    if elicit.is_modern(ctx):
        answers, state = ctx.input_responses, ctx.request_state
        if answers is None:
            return _form(message, choices)
        if (port := _carried(state)) in choices:
            return port
        if state != _binding(choices):
            return _form(message, choices)
        reply = answers.get("radio")
        content = getattr(reply, "content", None) or {}
        answer = content.get("radio") if getattr(reply, "action", None) == "accept" else None
    else:
        titled: Any = {port: {"title": title} for port, title in choices.items()}
        result = await ctx.elicit(message, titled)
        answer = result.data if isinstance(result, AcceptedElicitation) else None
    if answer not in choices:
        raise ToolError(f"{connection.several_radios(choices)} No radio was picked.")
    return str(answer)


def _form(message: str, choices: Mapping[str, str]) -> InputRequiredResult:
    schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "radio": {
                "type": "string",
                "title": "Radio",
                "oneOf": [{"const": port, "title": title} for port, title in choices.items()],
            }
        },
        "required": ["radio"],
    }
    return InputRequiredResult(
        result_type="input_required",
        input_requests={
            "radio": ElicitRequest(
                method="elicitation/create",
                params=ElicitRequestFormParams(message=message, requested_schema=schema),
            )
        },
        request_state=_binding(choices),
    )
