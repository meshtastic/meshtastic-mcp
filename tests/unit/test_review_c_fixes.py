# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only
"""Review fixes: a failed config write closes its transaction, a delete beside a higher-slot
edit is refused, bytes config values use meshtastic-python's `base64:`/`0x` forms, a direct ack
waits past the implicit one, and an injected sender gets acks."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from meshtastic.protobuf import channel_pb2, config_pb2, mesh_pb2, portnums_pb2

from meshtastic_mcp.backends import protopath, python_configure, python_send
from meshtastic_mcp.replay import ReplayParams, ReplaySession, sim


def test_a_failed_write_still_commits_the_open_transaction(monkeypatch) -> None:
    """Regression: a SystemExit from deleteChannel left the radio in an open edit transaction.
    Firmware has no abort; it commits what was applied once the transaction idles out."""
    monkeypatch.setattr(python_configure.time, "sleep", lambda s: None)
    sent: list[str] = []

    def boom(index: int) -> None:
        raise SystemExit("Warning: Only SECONDARY channels can be deleted")

    node = SimpleNamespace(
        localConfig=config_pb2.Config(),
        beginSettingsTransaction=lambda: sent.append("begin"),
        commitSettingsTransaction=lambda: sent.append("commit"),
        deleteChannel=boom,
        setOwner=lambda **kw: sent.append("owner"),
    )
    plan = python_configure._Plan()
    plan.channels[2] = None
    plan.owner["long_name"] = "x"
    iface = SimpleNamespace(
        localNode=node,
        myInfo=mesh_pb2.MyNodeInfo(my_node_num=1),
        nodesByNum={1: {"user": {"longName": "a", "shortName": "b"}}},
    )
    with pytest.raises(SystemExit):
        python_configure._apply(plan, iface)
    assert sent == ["begin", "owner", "commit"]


def test_read_back_follows_an_edit_that_a_delete_shifts_down() -> None:
    """Regression: an edit to slot 3 with `channel.1.delete` was compared against slot 3, but the
    delete moves it to slot 2, so a correct write read back as a mismatch."""
    edited = channel_pb2.Channel(index=3, role=channel_pb2.Channel.Role.SECONDARY)
    edited.settings.name = "five"
    channels = [channel_pb2.Channel(index=i) for i in range(8)]
    channels[2].CopyFrom(edited)  # where the radio holds it after the delete,
    channels[2].index = 2  # renumbered as meshtastic-python's _fixupChannels does
    node = SimpleNamespace(channels=channels, localConfig=config_pb2.Config())
    iface = SimpleNamespace(
        localNode=node, myInfo=mesh_pb2.MyNodeInfo(my_node_num=1), nodesByNum={}
    )
    plan = python_configure._Plan()
    plan.channels[1] = None
    plan.channels[3] = edited
    mismatches, _ = python_configure._read_back(plan, iface)
    assert mismatches == {}
    channels[2].settings.name = "other"
    mismatches, _ = python_configure._read_back(plan, iface)
    assert list(mismatches) == ["channel.3"]


def _bytes_field():
    return config_pb2.Config.SecurityConfig.DESCRIPTOR.fields_by_name["private_key"]


def test_bytes_fields_take_base64_and_hex_prefixes_like_the_cli() -> None:
    """Regression: `base64:` text was written as its 44 ASCII bytes, not the key."""
    key = bytes(range(32))
    import base64

    assert (
        protopath.coerce_scalar(_bytes_field(), "base64:" + base64.b64encode(key).decode()) == key
    )
    assert protopath.coerce_scalar(_bytes_field(), "0x" + key.hex()) == key
    with pytest.raises(protopath.PathError, match="base64:"):
        protopath.coerce_scalar(_bytes_field(), "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8=")


def test_invalid_base64_is_refused_rather_than_clearing_the_field() -> None:
    """Regression: fromStr decodes leniently, so `base64:!!!!` became empty bytes and cleared
    the key."""
    with pytest.raises(protopath.PathError, match="not valid base64"):
        protopath.coerce_scalar(_bytes_field(), "base64:!!!!")


ME, PEER = 0x3A14AA13, 0xC2C91376


def _ack(sender: int) -> dict:
    return {"from": sender, "decoded": {"requestId": 77, "routing": {"errorReason": "NONE"}}}


def test_an_implicit_ack_does_not_end_the_wait_for_the_destinations_ack() -> None:
    """Regression: meshtastic-python pops the response handler on the first call, so the later
    ack from the destination was never seen and `relayed` was reported."""
    handlers: dict[int, object] = {}
    iface = SimpleNamespace(
        _addResponseHandler=lambda rid, cb, ackPermitted=False: handlers.__setitem__(rid, cb)
    )
    reply = python_send._Reply((iface, ME))
    reply.on_response(_ack(ME))
    assert not reply.done.is_set() and handlers[77] is reply.on_response
    reply.on_response(_ack(PEER))
    assert reply.done.is_set()
    assert python_send._ack(reply, ME, PEER)["delivery"] == "delivered"


def test_an_injected_sender_gets_the_destinations_ack_not_max_retransmit() -> None:
    """Regression: a reply to the synthetic inject sender (not in the capture) got
    MAX_RETRANSMIT after the retry delay; firmware acks a known node."""
    cap = sim.generate(nodes=3, days=1, seed=3, start=1_700_000_000)
    sess = ReplaySession("c", cap, ReplayParams(host="127.0.0.1", port=0, node_delay=0))
    sess._ack_delay = (0, 0)
    synthetic = 0x0A1B2C3D
    mp = mesh_pb2.MeshPacket()
    setattr(mp, "from", synthetic)
    mp.to = 0xFFFFFFFF
    mp.decoded.portnum = portnums_pb2.PortNum.TEXT_MESSAGE_APP
    sess.inject([mp])
    reply = mesh_pb2.MeshPacket(to=synthetic, id=9, want_ack=True)
    reply.decoded.portnum = portnums_pb2.PortNum.TEXT_MESSAGE_APP
    out: list[mesh_pb2.FromRadio] = []
    sess._handle_client_packet(reply, out.append)
    ack = out[-1].packet
    routing = mesh_pb2.Routing()
    routing.ParseFromString(ack.decoded.payload)
    assert getattr(ack, "from") == synthetic
    assert routing.error_reason == mesh_pb2.Routing.Error.NONE
