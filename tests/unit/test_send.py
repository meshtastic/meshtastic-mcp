# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only
"""`send`: one kind of payload, and what the evidence of delivery means."""

from __future__ import annotations

import json
import subprocess
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from fastmcp.exceptions import ToolError
from meshtastic.protobuf import mesh_pb2, portnums_pb2

from meshtastic_mcp import backends, connection, sdk_cli
from meshtastic_mcp.backends import python_send
from meshtastic_mcp.tools import core

ME = 0x3A14AA13
PEER = 0xC2C91376


class _Radio:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.answer = None  # the packet the mesh sends back, if any

    def _record(self, **kw):
        self.sent.append(kw)
        callback = kw.get("onResponse")
        if callback is not None:
            assert callback.__name__  # meshtastic-python reads it on every reply
            if self.answer is not None:
                callback(self.answer)
        return mesh_pb2.MeshPacket(id=4242)

    def iface(self):
        return SimpleNamespace(
            devPath="/dev/ttyUSB0",
            myInfo=mesh_pb2.MyNodeInfo(my_node_num=ME),
            sendData=lambda data, **kw: self._record(data=data, **kw),
            sendPosition=lambda **kw: self._record(kind="position", **kw),
            sendWaypoint=lambda **kw: self._record(kind="waypoint", **kw),
        )


@pytest.fixture
def radio(monkeypatch):
    r = _Radio()

    @contextmanager
    def fake_connect(port=None, timeout_s=8.0, linger_s=0.0):
        yield r.iface()

    monkeypatch.setattr(connection, "connect", fake_connect)
    monkeypatch.setattr(python_send, "LINGER_S", 0.0)
    monkeypatch.delenv(backends.BACKEND_ENV, raising=False)
    return r


def _routing(sender: int, reason: str = "NONE") -> dict:
    return {"from": sender, "decoded": {"routing": {"errorReason": reason}}}


def test_exactly_one_payload(radio) -> None:
    with pytest.raises(ToolError, match="exactly one"):
        core.send(text="hi", request="telemetry", to="!c2c91376")
    with pytest.raises(ToolError, match="exactly one"):
        core.send()


def test_a_broadcast_text_goes_without_waiting(radio) -> None:
    result = core.send(text="hello mesh")
    assert result["destination"] == "^all" and result["packet_id"] == 4242
    assert radio.sent[0]["data"] == b"hello mesh"
    assert radio.sent[0]["portNum"] == portnums_pb2.PortNum.TEXT_MESSAGE_APP
    assert "delivery" not in result


@pytest.mark.parametrize(
    ("answer", "delivery"),
    [
        (_routing(PEER), "delivered"),
        (_routing(ME), "relayed"),
        (_routing(PEER, "MAX_RETRANSMIT"), "nak:MAX_RETRANSMIT"),
        (None, "no_ack"),
    ],
)
def test_a_direct_ack_says_who_answered(radio, answer, delivery) -> None:
    radio.answer = answer
    result = core.send(text="hi", to="!c2c91376", want_ack=True, wait_s=0.01)
    assert result["delivery"] == delivery
    assert radio.sent[0]["onResponseAckPermitted"] is True


def test_want_ack_on_a_broadcast_is_refused(radio) -> None:
    with pytest.raises(ToolError, match="direct"):
        core.send(text="hi", want_ack=True)


def test_a_traceroute_returns_the_route(radio) -> None:
    route = {"route": [123], "snrTowards": [24]}
    radio.answer = {"from": PEER, "decoded": {"traceroute": {**route, "raw": object()}}}
    result = core.send(request="traceroute", to=PEER)
    assert result["reply"] == route and result["kind"] == "traceroute"
    assert radio.sent[0]["portNum"] == portnums_pb2.PortNum.TRACEROUTE_APP
    assert radio.sent[0]["destinationId"] == PEER


def test_a_telemetry_request_returns_the_metrics(radio) -> None:
    metrics = {"deviceMetrics": {"uptimeSeconds": 99}}
    radio.answer = {"from": PEER, "decoded": {"telemetry": metrics}}
    assert core.send(request="telemetry", to="!c2c91376")["reply"] == metrics


def test_a_request_nobody_answers_says_so(radio) -> None:
    assert core.send(request="telemetry", to="!c2c91376", wait_s=0.01)["reply"] is None


def test_a_request_needs_a_destination(radio) -> None:
    with pytest.raises(ToolError, match="one node"):
        core.send(request="traceroute")


def test_a_position_carries_its_coordinates(radio) -> None:
    core.send(position={"latitude": 47.6, "longitude": -122.3, "altitude": 50})
    sent = radio.sent[0]
    assert sent["kind"] == "position" and sent["latitude"] == 47.6 and sent["altitude"] == 50


def test_the_sdk_backend_sends_text(radio, monkeypatch) -> None:
    monkeypatch.setenv(backends.BACKEND_ENV, "sdk")
    monkeypatch.setattr(sdk_cli, "available", lambda: True)
    calls = []

    def send_text(target, message, *, to, channel, await_ms):
        calls.append((target, message, to))
        return {
            "ok": True,
            "error": None,
            "by_type": {
                "info": [
                    {"kind": "send-queued", "messageId": "77"},
                    {"kind": "send-result", "outcome": "success"},
                ]
            },
        }

    monkeypatch.setattr(sdk_cli, "send_text", send_text)
    result = core.send(node="ble:Heltec", to="!c2c91376", text="hi")
    # The CLI parses a decimal --to as a signed Int and rejects 3267957622; it takes 0xHEX.
    assert calls == [("ble:Heltec", "hi", "0xc2c91376")]
    assert result["delivery"] == "delivered" and result["packet_id"] == "77"
    assert result["destination"] == "!c2c91376"


def _sdk_cli_prints(monkeypatch, tmp_path, returncode: int, *envelopes: tuple[str, dict]) -> None:
    """The SDK backend's one-shot CLI run prints these envelopes and exits `returncode`."""
    launcher = tmp_path / "cli"
    launcher.write_text("#!/bin/sh\n")
    launcher.chmod(0o755)
    monkeypatch.setenv(backends.BACKEND_ENV, "sdk")
    monkeypatch.setenv(sdk_cli.CLI_ENV, str(launcher))
    stdout = "".join(json.dumps({"type": t, "ts": 1, "data": d}) + "\n" for t, d in envelopes)
    monkeypatch.setattr(
        sdk_cli.subprocess,
        "run",
        lambda argv, **kw: subprocess.CompletedProcess(argv, returncode, stdout, ""),
    )


_QUEUED = ("info", {"kind": "send-queued", "messageId": "77", "to": "BROADCAST", "channel": 0})
_SEND_TIMEOUT = ("error", {"code": "timeout", "message": "send did not reach terminal state"})
_HANDSHAKE_TIMEOUT = (
    "error",
    {"code": "timeout", "message": "handshake did not complete within 2000ms"},
)
_DONE_TIMEOUT = ("done", {"reason": "timeout", "exit": 3})


@pytest.mark.parametrize(
    ("returncode", "envelopes"),
    [
        (3, (_QUEUED, _SEND_TIMEOUT, _DONE_TIMEOUT)),
        # The CLI at sdk 67d7e338 catches its own exit and reports a second failure.
        (
            1,
            (
                _QUEUED,
                _SEND_TIMEOUT,
                _DONE_TIMEOUT,
                ("error", {"code": "send", "message": "ProgramResult: null"}),
                ("done", {"reason": "send", "exit": 1}),
            ),
        ),
    ],
    ids=["one-timeout-error", "sdk-67d7e338"],
)
def test_an_sdk_send_that_is_never_acked_is_no_ack(
    radio, tmp_path, monkeypatch, returncode, envelopes
) -> None:
    _sdk_cli_prints(monkeypatch, tmp_path, returncode, *envelopes)
    result = core.send(node="ble:Heltec", text="hi")
    assert result["delivery"] == "no_ack" and result["packet_id"] == "77"


@pytest.mark.parametrize(
    "envelopes",
    [
        (_HANDSHAKE_TIMEOUT, _DONE_TIMEOUT),
        # The CLI at sdk 67d7e338 reports the cancellation as a handshake error first.
        (
            ("error", {"code": "handshake", "message": "TimeoutCancellationException: Timed out"}),
            _HANDSHAKE_TIMEOUT,
            _DONE_TIMEOUT,
        ),
    ],
    ids=["one-timeout-error", "sdk-67d7e338"],
)
def test_an_sdk_handshake_that_times_out_sent_nothing(
    radio, tmp_path, monkeypatch, envelopes
) -> None:
    _sdk_cli_prints(monkeypatch, tmp_path, 3, *envelopes)
    with pytest.raises(ToolError, match="could not send"):
        core.send(node="ble:Heltec", text="hi")


def test_an_sdk_send_to_a_malformed_node_id_is_a_tool_error(radio, monkeypatch) -> None:
    monkeypatch.setenv(backends.BACKEND_ENV, "sdk")
    monkeypatch.setattr(sdk_cli, "available", lambda: True)
    with pytest.raises(ToolError, match="!zz is not a node id"):
        core.send(node="ble:Heltec", to="!zz", text="hi")


def test_a_name_missing_from_the_node_db_is_refused_not_exited(radio) -> None:
    with pytest.raises(ToolError, match="node DB"):
        core.send(text="hi", to="Base")
    assert radio.sent == []


def test_a_library_exit_while_sending_becomes_a_tool_error(radio, monkeypatch) -> None:
    from meshtastic.util import our_exit

    monkeypatch.setattr(radio, "_record", lambda **kw: our_exit("Warning: NodeId not found"))
    with pytest.raises(ToolError, match="NodeId not found"):
        core.send(text="hi", to="!c2c91376")


def test_an_sdk_send_from_a_jar_without_java_is_a_tool_error(radio, tmp_path, monkeypatch) -> None:
    jar = tmp_path / "cli-jvm-executable.jar"
    jar.write_bytes(b"")
    monkeypatch.setenv(backends.BACKEND_ENV, "sdk")
    monkeypatch.setenv(sdk_cli.CLI_ENV, str(jar))
    monkeypatch.delenv("JAVA_HOME", raising=False)
    monkeypatch.setattr(sdk_cli.shutil, "which", lambda _: None)
    with pytest.raises(ToolError, match="JAVA_HOME"):
        core.send(node="ble:Heltec", to="!c2c91376", text="hi")
