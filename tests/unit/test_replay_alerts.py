# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""The sim sends alerts for clients' alarm paths: detection-sensor messages and
alert bells, as the firmware and the phone apps send them."""

from __future__ import annotations

import re

from meshtastic.protobuf import mesh_pb2, portnums_pb2

from meshtastic_mcp.replay import sim

START = 1_700_000_000
DETECTION = portnums_pb2.PortNum.DETECTION_SENSOR_APP
TEXT = portnums_pb2.PortNum.TEXT_MESSAGE_APP


def _decoded(cap) -> list[mesh_pb2.MeshPacket]:
    out = []
    for _t, raw, _ch in cap.packets:
        mp = mesh_pb2.MeshPacket()
        mp.ParseFromString(raw)
        if mp.HasField("decoded"):
            out.append(mp)
    return out


def _is_alert(mp: mesh_pb2.MeshPacket) -> bool:
    return mp.decoded.portnum == DETECTION or (
        mp.decoded.portnum == TEXT and b"\x07" in mp.decoded.payload
    )


def test_sim_sends_detection_sensor_messages_and_bells():
    packets = _decoded(sim.generate(nodes=120, days=3, seed=7, start=START))
    detections = [p.decoded.payload for p in packets if p.decoded.portnum == DETECTION]
    bells = [
        p.decoded.payload
        for p in packets
        if p.decoded.portnum == TEXT and b"\x07" in p.decoded.payload
    ]
    assert detections and bells
    # "<name> detected" (a BEL after it when the sensor rings) or "<name> state: 0|1"
    shape = re.compile(rb"^[A-Za-z ]+ (detected\x07?|state: [01])$")
    assert all(shape.match(payload) for payload in detections), detections
    assert all(b == sim.ALERT_BELL_TEXT.encode() for b in bells)
    assert all(p.to == 0xFFFFFFFF for p in packets if _is_alert(p))


def test_alerts_can_be_turned_off():
    quiet = {"detection_sensors": 0, "alert_bells_per_day": 0}
    packets = _decoded(sim.generate(nodes=120, days=3, seed=7, start=START, profile=quiet))
    assert not any(_is_alert(p) for p in packets)


def test_alerts_leave_the_rest_of_a_seeded_capture_as_it_was():
    on = sim.generate(nodes=120, days=2, seed=3, start=START)
    off = sim.generate(
        nodes=120,
        days=2,
        seed=3,
        start=START,
        profile={"detection_sensors": 0, "alert_bells_per_day": 0},
    )
    others = [raw for _t, raw, _ch in on.packets if not _is_alert(_parse(raw))]
    assert others == [raw for _t, raw, _ch in off.packets]


def _parse(raw: bytes) -> mesh_pb2.MeshPacket:
    mp = mesh_pb2.MeshPacket()
    mp.ParseFromString(raw)
    return mp
