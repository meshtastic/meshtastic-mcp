# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""A replay session serves firmware's WebSocket phone API on its TCP port.

Expected behavior comes from the firmware routes (`src/mesh/http/WebSocketAPI.cpp` and
`src/mesh/raspihttp/PiWebSocketAPI.cpp`): `/api/v1/ws`, one protobuf per binary message,
text dropped, over 512 bytes closes with 1009, a replaced client closes with 4001. The
client is the `websockets` library, so the handshake and framing are checked against an
independent RFC 6455 implementation.
"""

from __future__ import annotations

import socket
import struct
from collections.abc import Iterator

import pytest
from meshtastic.protobuf import mesh_pb2
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import ClientConnection, connect

from meshtastic_mcp.replay import ReplayParams, ReplaySession, sim
from meshtastic_mcp.replay.engine import MAX_CHANNELS, NONCE_NODELESS


@pytest.fixture
def session() -> Iterator[ReplaySession]:
    cap = sim.generate(nodes=6, days=1, seed=3, start=1_700_000_000)
    params = ReplayParams(
        host="127.0.0.1", port=0, rate=5, node_delay=0, local_metrics_interval=0, stats_interval=0
    )
    sess = ReplaySession("ws", cap, params)
    sess.start()
    try:
        yield sess
    finally:
        sess.stop()


def _ws(sess: ReplaySession) -> ClientConnection:
    return connect(f"ws://127.0.0.1:{sess.params.port}/api/v1/ws", open_timeout=5)


def _config(ws: ClientConnection, nonce: int) -> list[mesh_pb2.FromRadio]:
    ws.send(mesh_pb2.ToRadio(want_config_id=nonce).SerializeToString())
    out = []
    while True:
        msg = ws.recv(timeout=5)
        assert isinstance(msg, bytes), "firmware sends binary messages only"
        fr = mesh_pb2.FromRadio()
        fr.ParseFromString(msg)
        out.append(fr)
        if fr.WhichOneof("payload_variant") == "config_complete_id":
            assert fr.config_complete_id == nonce
            return out


def _close_code(ws: ClientConnection) -> int | None:
    with pytest.raises(ConnectionClosed) as closed:
        while True:
            ws.recv(timeout=5)
    return closed.value.rcvd.code if closed.value.rcvd else None


def test_websocket_client_gets_the_handshake_as_bare_protobufs(session):
    with _ws(session) as ws:
        # want_config_id=42 encodes as ASCII, so it can go as a text message, which
        # firmware drops; answering it would put 42 before NONCE_NODELESS.
        ws.send(mesh_pb2.ToRadio(want_config_id=42).SerializeToString().decode())
        frames = _config(ws, NONCE_NODELESS)
        assert session.state.transport == "websocket"

    kinds = [fr.WhichOneof("payload_variant") for fr in frames]
    assert kinds.count("my_info") == 1
    assert kinds.count("channel") == MAX_CHANNELS


def test_a_replaced_websocket_client_is_closed_with_4001(session):
    with _ws(session) as ws:
        _config(ws, NONCE_NODELESS)
        tcp = socket.create_connection(("127.0.0.1", session.params.port), timeout=5)
        try:
            payload = mesh_pb2.ToRadio(want_config_id=NONCE_NODELESS).SerializeToString()
            tcp.sendall(b"\x94\xc3" + struct.pack(">H", len(payload)) + payload)
            assert _close_code(ws) == 4001
        finally:
            tcp.close()


def test_a_message_over_512_bytes_closes_with_1009(session):
    with _ws(session) as ws:
        ws.send(b"\x00" * 512)  # at the limit: parsed and ignored, the link stays up
        _config(ws, NONCE_NODELESS)
        ws.send(b"\x00" * 513)
        assert _close_code(ws) == 1009
