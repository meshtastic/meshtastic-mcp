# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""With several radios attached, a client that can ask lets its user pick; nothing else picks."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from mcp.types import ElicitResult

from meshtastic_mcp import confirm

A, B, C = "/dev/ttyPICK0", "/dev/ttyPICK1", "/dev/ttyPICK2"


@pytest.fixture
def bench(monkeypatch):
    """Two attached radios, and the ports `reboot` and `device_info` reached."""
    from meshtastic_mcp import backends, connection, devices, server
    from meshtastic_mcp.backends import legacy
    from meshtastic_mcp.backends.python import PythonBackend

    attached, reached = [A, B], []
    monkeypatch.setattr(
        devices,
        "list_devices",
        lambda *a, **k: [{"port": p, "likely_meshtastic": True} for p in attached],
    )

    def fake_admin(self, target, action, *rest):
        reached.append(connection.resolve_port(target))
        return {"target": target, "action": action, "ok": True}

    def fake_info(port=None, **_):
        reached.append(connection.resolve_port(port))
        return {"port": port}

    monkeypatch.setattr(PythonBackend, "admin", fake_admin)
    monkeypatch.setattr(legacy, "device_info", fake_info)
    monkeypatch.delenv(backends.BACKEND_ENV, raising=False)
    monkeypatch.delenv(confirm.POLICY_ENV, raising=False)
    return server, attached, reached


def _call(server, tool, args, handler=None, mode=None):
    async def run():
        kwargs = {"mode": mode} if mode else {}
        async with Client(server.app, elicitation_handler=handler, **kwargs) as client:
            return await client.call_tool(tool, args, raise_on_error=False)

    return asyncio.run(run())


def _user(pick: str | None, *, action: str = "accept"):
    """A user who picks a radio, and says yes to every confirmation."""
    asked: list[str] = []

    async def handler(message, response_type, params, context):
        asked.append(message)
        if "Which one" not in message:
            return ElicitResult(action="accept", content={"confirm": True, "value": True})
        content = {"radio": pick, "value": pick} if action == "accept" else None
        return ElicitResult(action=action, content=content)

    return handler, asked


@pytest.mark.parametrize("mode", [None, "legacy"])
def test_a_destructive_call_asks_which_radio_then_confirms_that_one(bench, mode) -> None:
    server, _, reached = bench
    handler, asked = _user(B)
    result = _call(server, "reboot", {}, handler, mode)
    assert result.is_error is False, result.content
    assert reached == [B]
    assert len(asked) == 2 and "Which one" in asked[0] and B in asked[1]


def test_declining_leaves_the_call_with_its_error(bench) -> None:
    server, _, reached = bench
    handler, _ = _user(None, action="decline")
    result = _call(server, "device_info", {}, handler)
    assert result.is_error and "Multiple Meshtastic devices" in result.content[0].text
    assert reached == []


def test_an_answer_that_was_not_offered_is_refused(bench) -> None:
    from meshtastic_mcp import connection, picker

    # A conforming client checks the answer itself, so this one is handed straight to the server.
    choices = connection.radio_choices()
    ctx = SimpleNamespace(
        is_background_task=True,
        request_state=picker._binding(choices),
        input_responses={"radio": ElicitResult(action="accept", content={"radio": C})},
    )
    with pytest.raises(ToolError, match="No radio was picked"):
        asyncio.run(picker.ask(ctx, "device_info"))


def test_a_radio_that_left_while_the_user_chose_is_not_used(bench) -> None:
    server, attached, reached = bench

    picks = iter([B, A])

    async def handler(message, response_type, params, context):
        attached[:] = [A, C]
        return ElicitResult(action="accept", content={"radio": next(picks)})

    assert _call(server, "device_info", {}, handler).is_error is False
    assert reached == [A]


def test_a_client_that_cannot_ask_keeps_the_error(bench) -> None:
    server, _, reached = bench
    result = _call(server, "device_info", {})
    assert result.is_error and A in result.content[0].text
    assert reached == []


@pytest.mark.parametrize(
    ("tool", "args", "ports"),
    [
        ("device_info", {"port": A}, [A, B]),
        ("device_info", {}, [A]),
        ("nrf52_bootloader_info", {}, [A, B]),
        ("config_diff", {"name_a": "x", "name_b": "y"}, [A, B]),
    ],
)
def test_a_call_that_is_not_ambiguous_asks_nothing(bench, tool, args, ports) -> None:
    server, attached, _ = bench
    attached[:] = ports
    handler, asked = _user(B)
    _call(server, tool, args, handler)
    assert asked == []


def test_a_radio_someone_else_claimed_is_refused_after_the_pick(bench) -> None:
    from meshtastic_mcp import leases

    server, _, reached = bench
    lease = leases.claim(B, ttl_s=60, holder="another agent")
    try:
        handler, _ = _user(B)
        result = _call(server, "reboot", {}, handler)
    finally:
        leases.release(lease["lease"])
    assert result.is_error and "another agent" in result.content[0].text
    assert reached == []
