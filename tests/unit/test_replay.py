# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Hardware-free tests for the replay engine + synthetic mesh generator.

Covers the three things the replay surface promises:
  1. `sim.generate` produces a seeded, PII-free capture with every portnum.
  2. A `ReplaySession` serves it over TCP: the want-config handshake yields
     my_info + the node DB + channels + config, then a paced packet stream.
  3. The SQLite round-trip (`sim` -> DB -> `from_sqlite`) is loss-free for the
     fields the engine streams (the path DEF CON / Burning Man captures use).
"""

from __future__ import annotations

import socket
import sqlite3
import struct
import threading
import time
from collections import Counter
from collections.abc import Callable

import pytest
from meshtastic.protobuf import channel_pb2, mesh_pb2, portnums_pb2, telemetry_pb2

from meshtastic_mcp.replay import Capture, ReplayParams, ReplaySession, capture, fuzz, sim
from meshtastic_mcp.replay import engine as replay_engine
from meshtastic_mcp.replay.engine import (
    MAX_CHANNELS,
    OBSERVER_NUM,
    _representative_radio_metrics,
)
from meshtastic_mcp.tools import replay as tools_replay

ALL_PORTNUMS = {1, 3, 4, 5, 6, 8, 34, 37, 65, 66, 67, 70, 71}


def _portnum_counts(cap) -> Counter:
    counts: Counter = Counter()
    for _ts, raw, _ch in cap.packets:
        mp = mesh_pb2.MeshPacket()
        mp.ParseFromString(raw)
        counts[mp.decoded.portnum] += 1
    return counts


def test_representative_radio_metrics_ignore_malformed_protobufs():
    """Malformed capture rows must not hide later valid radio metrics."""
    malformed_telemetry = mesh_pb2.MeshPacket()
    malformed_telemetry.decoded.portnum = portnums_pb2.PortNum.TELEMETRY_APP
    malformed_telemetry.decoded.payload = b"\x80"

    telemetry = telemetry_pb2.Telemetry()
    telemetry.device_metrics.channel_utilization = 42.0
    telemetry.device_metrics.air_util_tx = 7.0
    valid_telemetry = mesh_pb2.MeshPacket()
    valid_telemetry.decoded.portnum = portnums_pb2.PortNum.TELEMETRY_APP
    valid_telemetry.decoded.payload = telemetry.SerializeToString()

    assert _representative_radio_metrics(
        [
            (0, b"\x80", "LongFast"),
            (1, malformed_telemetry.SerializeToString(), "LongFast"),
            (2, valid_telemetry.SerializeToString(), "LongFast"),
        ]
    ) == (42.0, 7.0)


def test_sim_is_seeded_and_has_full_portnum_breadth():
    cap_a = sim.generate(nodes=60, days=2, seed=7, start=1_700_000_000)
    cap_b = sim.generate(nodes=60, days=2, seed=7, start=1_700_000_000)
    # deterministic per seed
    assert [p[0] for p in cap_a.packets] == [p[0] for p in cap_b.packets]
    assert len(cap_a.packets) == len(cap_b.packets)
    # breadth: every Meshtastic portnum/flavor present
    counts = _portnum_counts(cap_a)
    assert ALL_PORTNUMS.issubset(set(counts)), f"missing portnums: {ALL_PORTNUMS - set(counts)}"
    # packets are time-ordered
    ts = [p[0] for p in cap_a.packets]
    assert ts == sorted(ts)
    assert 66 in counts  # RANGE_TEST present (DEF-CON-informed)
    # channels include the themed lineup
    assert cap_a.channels[0] == "LongFast"
    assert "MeshCon" in cap_a.channels


def test_traceroute_pairs_per_hour_zero_silences_traceroutes():
    """UI-driving sessions set the knob to 0 so the app isn't buried in traceroute modals."""
    quiet = sim.generate(
        nodes=30, days=1, seed=7, start=1_700_000_000, profile={"traceroute_pairs_per_hour": 0}
    )
    assert 70 not in _portnum_counts(quiet), (
        "TRACEROUTE_APP packets emitted despite the knob being 0"
    )

    default = sim.generate(nodes=30, days=1, seed=7, start=1_700_000_000)
    assert 70 in _portnum_counts(default), "default profile should still emit traceroute pairs"


def _read_frame(sock: socket.socket) -> mesh_pb2.FromRadio:
    state = 0
    while True:
        x = sock.recv(1)[0]
        if state == 0 and x == 0x94:
            state = 1
        elif state == 1 and x == 0xC3:
            break
        else:
            state = 1 if x == 0x94 else 0
    (length,) = struct.unpack(">H", _exact(sock, 2))
    fr = mesh_pb2.FromRadio()
    fr.ParseFromString(_exact(sock, length))
    return fr


def _exact(sock: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        buf += sock.recv(n - len(buf))
    return buf


def _send_toradio(sock: socket.socket, **kw) -> None:
    payload = mesh_pb2.ToRadio(**kw).SerializeToString()
    sock.sendall(bytes([0x94, 0xC3]) + struct.pack(">H", len(payload)) + payload)


def _wait_until(predicate: Callable[[], bool], timeout: float = 5.0) -> bool:
    """Poll `predicate` until it holds or `timeout` passes.

    The session bumps its counters after `send` returns, so a client can read a frame
    before the counter that frame advances.
    """
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.01)
    return True


def test_session_handshake_and_stream():
    cap = sim.generate(nodes=40, days=1, seed=11, start=1_700_000_000)
    params = ReplayParams(host="127.0.0.1", port=0, rate=500, node_delay=0)
    # bind an ephemeral port by letting the OS choose, then read it back
    sess = ReplaySession("test", cap, params)
    # claim a free port deterministically
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    sess.params.port = port
    sess.start()
    try:
        deadline = time.time() + 5
        client = None
        while time.time() < deadline:
            try:
                client = socket.create_connection(("127.0.0.1", port), timeout=1)
                break
            except OSError:
                time.sleep(0.05)
        assert client is not None, "could not connect to replay session"

        _send_toradio(client, want_config_id=69420)
        _send_toradio(client, want_config_id=69421)

        variants: Counter = Counter()
        my_node = None
        node_infos = 0
        packets = 0
        t0 = time.time()
        while time.time() - t0 < 3 and packets < 50:
            fr = _read_frame(client)
            v = fr.WhichOneof("payload_variant")
            variants[v] += 1
            if v == "my_info":
                my_node = fr.my_info.my_node_num
            elif v == "node_info":
                node_infos += 1
            elif v == "packet" and (my_node is None or getattr(fr.packet, "from") != my_node):
                packets += 1
        client.close()

        assert variants["my_info"] == 1
        assert my_node is not None
        # observer + all generated nodes streamed during the DB phase
        assert node_infos >= len(cap.nodes)
        assert variants["channel"] == replay_engine.MAX_CHANNELS
        assert packets >= 1
        assert _wait_until(lambda: sess.state.packets_sent >= packets), (
            f"packets_sent={sess.state.packets_sent} after the client read {packets}"
        )
    finally:
        sess.stop()


def test_config_phase_sends_every_channel_slot():
    """Unused slots arrive as DISABLED, so a strict client gets the full 0-7 set."""
    cap = sim.generate(nodes=5, days=1, seed=11, start=1_700_000_000)
    assert len(cap.channels) < replay_engine.MAX_CHANNELS
    sess = ReplaySession("slots", cap, ReplayParams(host="127.0.0.1", port=0, node_delay=0))
    frames: list[mesh_pb2.FromRadio] = []
    sess._send_config_phase(frames.append)

    channels = [f.channel for f in frames if f.HasField("channel")]
    assert [c.index for c in channels] == list(range(replay_engine.MAX_CHANNELS))
    disabled = channel_pb2.Channel.Role.DISABLED
    used = len(cap.channels)
    assert all(c.role != disabled for c in channels[:used])
    assert all(c.role == disabled for c in channels[used:])
    assert all(c.HasField("settings") for c in channels)


def test_single_want_config_delivers_channels_nodes_and_stream():
    """A real client (phone app, `meshtastic` CLI/python lib) sends ONE
    want_config_id with a random nonce and expects the firmware to answer with
    the whole config in one stream: my_info, every channel, the full node DB,
    then config_complete, then packets. The earlier two-phase split gated
    channels (config phase) and the node DB + stream (a made-up 69421 nonce) on
    *different* requests, so a single-request client got one or the other but
    never both — channels with no stream, or a stream with no channels. Guard
    against that regression: one random want_config must yield all three.
    """
    cap = sim.generate(nodes=30, days=1, seed=7, start=1_700_000_000)
    params = ReplayParams(host="127.0.0.1", port=0, rate=500, node_delay=0)
    sess = ReplaySession("single-wc", cap, params)
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    sess.params.port = port
    sess.start()
    try:
        client = socket.create_connection(("127.0.0.1", port), timeout=2)
        # a random nonce, exactly as MeshInterface._startConfig generates — and
        # deliberately neither 69420 (nodeless) nor the old 69421 DB sentinel.
        _send_toradio(client, want_config_id=1234567)

        variants: Counter = Counter()
        my_node = None
        node_infos = 0
        packets = 0
        saw_complete = False
        t0 = time.time()
        while time.time() - t0 < 3 and packets < 5:
            fr = _read_frame(client)
            v = fr.WhichOneof("payload_variant")
            variants[v] += 1
            if v == "my_info":
                my_node = fr.my_info.my_node_num
            elif v == "node_info":
                node_infos += 1
            elif v == "config_complete_id":
                saw_complete = fr.config_complete_id == 1234567
            elif v == "packet" and (my_node is None or getattr(fr.packet, "from") != my_node):
                packets += 1
        client.close()

        assert variants["my_info"] == 1, "single want_config must send my_info"
        assert variants["channel"] == MAX_CHANNELS, "must send every channel slot"
        assert node_infos >= len(cap.nodes), "must send the full node DB"
        assert saw_complete, "must close with config_complete_id echoing the nonce"
        assert packets >= 1, "must start the packet stream"
    finally:
        sess.stop()


def test_every_want_config_on_one_socket_gets_its_own_answer():
    """69420 gets config, 69421 the node's own NodeInfo and the node DB, any other nonce both.

    Apple re-sends 69420 on the open socket after saving channels and needs its config again.
    """
    cap = sim.generate(nodes=6, days=1, seed=3, start=1_700_000_000)
    params = ReplayParams(
        host="127.0.0.1", port=0, rate=5, node_delay=0, local_metrics_interval=0, stats_interval=0
    )
    sess = ReplaySession("resync", cap, params)
    sess.start()
    try:
        client = socket.create_connection(("127.0.0.1", sess.params.port), timeout=5)
        client.settimeout(5)

        def answer(nonce: int) -> Counter:
            _send_toradio(client, want_config_id=nonce)
            kinds: Counter = Counter()
            while True:
                fr = _read_frame(client)
                variant = fr.WhichOneof("payload_variant")
                if variant == "config_complete_id" and fr.config_complete_id == nonce:
                    return kinds
                if variant != "packet":
                    kinds[variant] += 1

        config_only = answer(69420)
        nodes_only = answer(69421)
        resync = answer(69420)
        full = answer(4242)
        client.close()
    finally:
        sess.stop()

    assert config_only["my_info"] == 1
    assert config_only["channel"] == MAX_CHANNELS
    assert config_only["config"] >= 1
    assert config_only["node_info"] == 1  # the node's own NodeInfo, no node DB
    assert resync == config_only
    assert nodes_only == Counter(node_info=len(cap.nodes) + 1)
    assert full == config_only + Counter(node_info=len(cap.nodes))


def test_config_phase_beacon_listen_module_config():
    """beacon_listen adds a ModuleConfig.mesh_beacon (field 17) with FLAG_LISTEN_ENABLED."""
    cap = sim.generate(nodes=5, days=1, seed=3, start=1_700_000_000)

    def module_configs(beacon_listen: bool) -> list[bytes]:
        params = ReplayParams(host="127.0.0.1", port=0, beacon_listen=beacon_listen)
        sent: list[mesh_pb2.FromRadio] = []
        ReplaySession("beacon", cap, params)._send_config_phase(sent.append)
        # re-parse off the wire: the unknown field must survive serialization
        frames = [mesh_pb2.FromRadio.FromString(fr.SerializeToString()) for fr in sent]
        return [f.moduleConfig.SerializeToString() for f in frames if f.HasField("moduleConfig")]

    assert b"\x8a\x01\x02\x08\x01" in module_configs(True)  # field 17 { flags: 1 }
    assert all(b"\x8a\x01" not in mc for mc in module_configs(False))


def test_remove_by_nodenum_keeps_node_out_of_node_db():
    """A client delete (AdminMessage.remove_by_nodenum) sticks for the session."""
    from meshtastic.protobuf import admin_pb2, portnums_pb2

    cap = sim.generate(nodes=5, days=1, seed=3, start=1_700_000_000)
    params = ReplayParams(host="127.0.0.1", port=0, node_delay=0)
    sess = ReplaySession("remove", cap, params)
    victim = cap.nodes[0].num & 0xFFFFFFFF

    def node_db() -> set[int]:
        sent: list[mesh_pb2.FromRadio] = []
        sess._send_node_db(sent.append)
        return {fr.node_info.num for fr in sent if fr.HasField("node_info")}

    assert victim in node_db()
    req = mesh_pb2.MeshPacket()
    req.decoded.portnum = portnums_pb2.PortNum.ADMIN_APP
    req.decoded.payload = admin_pb2.AdminMessage(remove_by_nodenum=victim).SerializeToString()
    sess._handle_client_packet(req, lambda fr: None)

    remaining = node_db()
    assert victim not in remaining
    assert remaining  # only the deleted node is dropped


def test_observer_local_stats_precede_bulk_database():
    """The tvOS strip gets LocalStats before the large node DB can delay rendering."""
    cap = sim.generate(nodes=12, days=1, seed=17, start=1_700_000_000)
    sess = ReplaySession(
        "stats",
        cap,
        ReplayParams(
            host="127.0.0.1",
            port=0,
            rate=500,
            loop=True,
            node_delay=0,
            stats_interval=0.02,
            dupe_every=1,
            mdns=False,
        ),
    )
    sess.start()
    client = socket.create_connection(("127.0.0.1", sess.params.port), timeout=1)
    client.settimeout(0.25)
    try:
        _send_toradio(client, want_config_id=69420)
        _send_toradio(client, want_config_id=69421)

        my_node = None
        database_complete = False
        captured_node_infos_before_stats = 0
        initial_database_complete = None
        initial_captured_node_info_count = None
        observer_stats: list[dict[str, int | float]] = []
        streamed_packet_ids: Counter[tuple[int, int]] = Counter()
        deadline = time.time() + 3
        while time.time() < deadline and len(observer_stats) < 2:
            try:
                fr = _read_frame(client)
            except TimeoutError:
                continue
            variant = fr.WhichOneof("payload_variant")
            if variant == "my_info":
                my_node = fr.my_info.my_node_num
            elif (
                variant == "node_info"
                and not observer_stats
                and my_node is not None
                and fr.node_info.num != my_node
            ):
                captured_node_infos_before_stats += 1
            elif variant == "config_complete_id" and fr.config_complete_id == 69421:
                database_complete = True
            elif variant == "packet" and my_node is not None:
                packet = fr.packet
                if getattr(packet, "from") != my_node:
                    streamed_packet_ids[(getattr(packet, "from"), packet.id)] += 1
                    continue
                if packet.decoded.portnum != 67:
                    continue
                telemetry = telemetry_pb2.Telemetry()
                telemetry.ParseFromString(packet.decoded.payload)
                if telemetry.WhichOneof("variant") == "local_stats":
                    if not observer_stats:
                        initial_database_complete = database_complete
                        initial_captured_node_info_count = captured_node_infos_before_stats
                    stats = telemetry.local_stats
                    observer_stats.append(
                        {
                            "channel_utilization": stats.channel_utilization,
                            "air_util_tx": stats.air_util_tx,
                            "num_packets_tx": stats.num_packets_tx,
                            "num_packets_rx": stats.num_packets_rx,
                            "num_rx_dupe": stats.num_rx_dupe,
                            "num_online_nodes": stats.num_online_nodes,
                            "num_total_nodes": stats.num_total_nodes,
                        }
                    )

        assert my_node == 0x42524331
        assert len(observer_stats) == 2
        assert initial_database_complete is False
        assert initial_captured_node_info_count == 0
        initial, updated = observer_stats
        assert initial["channel_utilization"] >= 0
        assert initial["air_util_tx"] >= 0
        assert initial["num_packets_tx"] == 1
        assert updated["num_packets_tx"] == 2
        assert updated["num_packets_rx"] > initial["num_packets_rx"]
        assert initial["num_rx_dupe"] == 0
        assert updated["num_rx_dupe"] > initial["num_rx_dupe"]
        assert updated["num_rx_dupe"] <= updated["num_packets_rx"]
        assert streamed_packet_ids
        assert all(count == 1 for count in streamed_packet_ids.values())
        assert initial["num_online_nodes"] == len(cap.nodes) + 1
        assert initial["num_total_nodes"] == len(cap.nodes) + 1
        assert _wait_until(lambda: sess.state.stats_sent >= 2), (
            f"stats_sent={sess.state.stats_sent} after the client read 2 LocalStats"
        )
        assert updated["num_packets_rx"] - updated["num_rx_dupe"] <= sess.state.packets_sent
    finally:
        client.close()
        sess.stop()


@pytest.mark.parametrize(
    ("stats_interval", "packet_count", "clock_values", "exhausts_window"),
    [
        (0.0, 1, [0.0, 0.0, 0.0, 0.0, 0.0], True),
        (1.0, 2, [0.0, 0.0, 0.0, 0.0, 0.0, 2.0, 2.0], False),
    ],
)
def test_observer_stats_send_failure_severs_client(
    monkeypatch, tmp_path, stats_interval, packet_count, clock_values, exhausts_window
):
    """Periodic and final LocalStats failures must sever only the current client."""
    monkeypatch.setenv("MESHTASTIC_MCP_DATA_DIR", str(tmp_path))
    packets = []
    for packet_id in range(packet_count):
        packet = mesh_pb2.MeshPacket()
        setattr(packet, "from", packet_id + 1)
        packet.id = packet_id + 1
        packet.decoded.portnum = portnums_pb2.PortNum.TEXT_MESSAGE_APP
        packet.decoded.payload = b"test"
        packets.append((packet_id, packet.SerializeToString(), "LongFast"))
    sess = ReplaySession(
        "stats-send-failure",
        Capture(channels=["LongFast"], packets=packets),
        ReplayParams(rate=500, loop=False, stats_interval=stats_interval, mdns=False),
    )
    client = socket.socket()
    severed = []
    sent_portnums = []
    clock = iter(clock_values)

    def send(frame):
        sent_portnums.append(frame.packet.decoded.portnum)
        if frame.packet.decoded.portnum == portnums_pb2.PortNum.TELEMETRY_APP:
            raise OSError("peer closed")

    monkeypatch.setattr(
        replay_engine,
        "time",
        type("Clock", (), {"time": lambda _self: next(clock, clock_values[-1])})(),
    )
    # Stub _sever so the assertion observes which client the failure path selected.
    monkeypatch.setattr(sess, "_sever", severed.append)
    try:
        sess._stream(send, client)
    finally:
        client.close()

    assert sent_portnums[-1] == portnums_pb2.PortNum.TELEMETRY_APP
    assert sess.state.packets_sent == 1
    assert (sess.state.packets_sent == len(sess.window)) is exhausts_window
    assert sess.state.stats_sent == 0
    assert severed == [client]
    assert sess.state.stop.is_set() is False
    assert sess.state.ended is False


def test_get_owner_request_is_answered_for_strict_clients():
    """A get_owner_request during seeding gets an owner+passkey response.

    Strict clients (e.g. the Kotlin SDK) block their post-NodeDB "seeding" step
    on this admin round-trip; the replay device must emulate the firmware reply
    so they can reach a ready state.
    """
    from meshtastic.protobuf import admin_pb2, portnums_pb2

    from meshtastic_mcp.replay.engine import OBSERVER_NUM

    cap = sim.generate(nodes=8, days=1, seed=5)
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    sess = ReplaySession("owner", cap, ReplayParams(host="127.0.0.1", port=port, node_delay=0))
    sess.start()
    try:
        deadline = time.time() + 5
        client = None
        while time.time() < deadline:
            try:
                client = socket.create_connection(("127.0.0.1", port), timeout=1)
                break
            except OSError:
                time.sleep(0.05)
        assert client is not None

        _send_toradio(client, want_config_id=69420)
        _send_toradio(client, want_config_id=69421)

        # Send the admin get_owner_request the SDK issues to seed the passkey.
        req = admin_pb2.AdminMessage(get_owner_request=True)
        mp = mesh_pb2.MeshPacket()
        mp.to = OBSERVER_NUM
        mp.id = 0xABCDEF
        mp.decoded.portnum = portnums_pb2.PortNum.ADMIN_APP
        mp.decoded.payload = req.SerializeToString()
        _send_toradio(client, packet=mp)

        owner_resp = None
        t0 = time.time()
        while time.time() - t0 < 4 and owner_resp is None:
            fr = _read_frame(client)
            if fr.WhichOneof("payload_variant") != "packet":
                continue
            d = fr.packet.decoded
            if d.portnum != portnums_pb2.PortNum.ADMIN_APP:
                continue
            am = admin_pb2.AdminMessage()
            am.ParseFromString(d.payload)
            if am.WhichOneof("payload_variant") == "get_owner_response":
                owner_resp = (fr.packet, am)
        client.close()

        assert owner_resp is not None, "no get_owner_response from the replay device"
        pkt, am = owner_resp
        assert getattr(pkt, "from") == OBSERVER_NUM  # client keys the passkey on this
        assert len(am.session_passkey) > 0
        assert am.get_owner_response.id == f"!{OBSERVER_NUM:08x}"
        assert pkt.decoded.request_id == 0xABCDEF  # echoes the request id
    finally:
        sess.stop()


def test_sqlite_roundtrip_is_lossless(tmp_path):
    cap = sim.generate(nodes=30, days=1, seed=3, start=1_700_000_000)
    db = tmp_path / "rt.db"
    _write_sqlite(db, cap)
    loaded = capture.from_sqlite(db, limit_nodes=0)

    assert len(loaded.nodes) == len(cap.nodes)
    assert len(loaded.packets) == len(cap.packets)
    # channels with no traffic correctly don't appear in the reloaded DB
    assert set(loaded.channels).issubset(set(cap.channels))
    assert "LongFast" in loaded.channels
    # payload bytes survive the round-trip exactly
    orig = sorted(p[1] for p in cap.packets)
    back = sorted(p[1] for p in loaded.packets)
    assert orig == back


def _write_sqlite(path, cap) -> None:
    """Persist a Capture into the BM/DEF CON/MeshCon schema for round-trip tests."""
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE node (id VARCHAR PRIMARY KEY, node_id BIGINT UNIQUE, long_name VARCHAR,
            short_name VARCHAR, hw_model VARCHAR, firmware VARCHAR, role VARCHAR,
            last_lat BIGINT, last_long BIGINT, channel VARCHAR, last_update DATETIME);
        CREATE TABLE packet (id BIGINT PRIMARY KEY, portnum INTEGER, from_node_id BIGINT,
            to_node_id BIGINT, payload BLOB, import_time DATETIME, channel VARCHAR);
        CREATE TABLE packet_seen (packet_id BIGINT, node_id BIGINT, rx_time BIGINT,
            hop_limit INTEGER, hop_start INTEGER, channel VARCHAR, rx_snr FLOAT,
            rx_rssi INTEGER, topic VARCHAR, import_time DATETIME,
            PRIMARY KEY (packet_id, node_id, rx_time));
        """
    )
    for i, n in enumerate(cap.nodes):
        conn.execute(
            "INSERT INTO node VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                n.node_id,
                n.num,
                n.long_name,
                n.short_name,
                n.hw_model,
                "2.7.8",
                n.role,
                n.lat_i,
                n.lon_i,
                "LongFast",
                2_000_000_000 - i,
            ),
        )
    for pid, (ts, raw, ch) in enumerate(cap.packets, start=1):
        mp = mesh_pb2.MeshPacket()
        mp.ParseFromString(raw)
        conn.execute(
            "INSERT INTO packet VALUES (?,?,?,?,?,?,?)",
            (pid, mp.decoded.portnum, getattr(mp, "from"), mp.to, raw, "x", ch),
        )
        conn.execute(
            "INSERT INTO packet_seen VALUES (?,?,?,?,?,?,?,?,?,?)",
            (pid, getattr(mp, "from"), ts, mp.hop_limit, mp.hop_start, ch, 6.0, -50, "t", "x"),
        )
    conn.commit()
    conn.close()


def test_all_sim_data_is_synthetic(monkeypatch):
    # The sim is informed by *aggregate stats* from real captures, but every
    # identity/position/message must be generated. Guard the PII vectors.
    from meshtastic_mcp.replay import sim as _sim

    # Force the built-in name path (Faker off) so the guard is deterministic and
    # independent of whether the optional [sim] extra is installed. Faker names
    # are themselves synthetic; the pool path is the one with a checkable shape.
    monkeypatch.setattr(_sim, "_get_faker", lambda: None)
    cap = _sim.generate(nodes=80, days=1, seed=5, start=1_700_000_000)
    router_names = set(_sim._ROUTER_NAMES)
    for n in cap.nodes:
        # node ids are synthetic !hex; names are router names or "<Adj> <Noun>"
        assert n.node_id.startswith("!")
        if n.long_name in router_names:
            continue
        adj, _, noun = n.long_name.partition(" ")
        assert adj in _sim._ADJ and noun in _sim._NOUN, n.long_name
    # positions sit in the synthetic VLA venue, not any real capture coordinates
    for n in cap.nodes:
        if n.lat_i:
            assert 33_000_000_0 < n.lat_i < 35_000_000_0
            assert -109_000_000_0 < n.lon_i < -106_000_000_0
    # text payloads come only from the synthetic CHATTER pools (or range-test seq)
    allowed_short = set(_sim._SHORT)
    pool = {t for msgs in _sim._CHATTER.values() for t in msgs}
    templates = [p.split("{h}")[0] for p in pool]
    for _ts, raw, _ch in cap.packets:
        mp = mesh_pb2.MeshPacket()
        mp.ParseFromString(raw)
        if mp.decoded.portnum == 1:
            txt = mp.decoded.payload.decode("utf-8", "replace")
            assert txt in allowed_short or any(txt.startswith(t) for t in templates), txt


# ── Node identity: emoji short names + 2.8 signed node data ─────────────────
def test_sim_emoji_shortnames_and_pki_keys():
    """A share of nodes get emoji short names, and ~pki_fraction advertise a
    32-byte PKC public key (2.8 signed node data) with a verified subset — and
    both ride the NodeInfo the app downloads.
    """
    from meshtastic_mcp.replay import capture, sim

    n = 600
    cap = sim.generate(nodes=n, days=1, seed=8, start=1_700_000_000)
    pki_frac = sim.PROFILE["pki_fraction"]
    emoji_pool = set(sim._EMOJI_SHORT)
    emoji = [x for x in cap.nodes if x.short_name in emoji_pool]
    keyed = [x for x in cap.nodes if x.public_key]
    verified = [x for x in cap.nodes if x.key_verified]
    # emoji shorts apply to non-router nodes at emoji_short_fraction
    assert len(emoji) > 0.35 * n  # ~half, minus routers + variance
    # keyed ≈ pki_fraction of all nodes (±0.1 tolerance for a finite draw)
    assert (pki_frac - 0.1) * n < len(keyed) < (pki_frac + 0.1) * n
    assert all(len(x.public_key) == 32 for x in keyed)  # Curve25519-sized keys
    # verified is a small slice (key_verified_fraction) of keyed — present but sparse
    assert 0 < len(verified) < 0.2 * len(keyed)
    assert {x.num for x in verified}.issubset({x.num for x in keyed})  # verified ⊆ keyed

    # the key + manual-verification flag reach the app via the node-DB NodeInfo
    ni = capture.node_to_nodeinfo(keyed[0], last_heard=1)
    assert len(ni.user.public_key) == 32
    assert capture.node_to_nodeinfo(verified[0], last_heard=1).is_key_manually_verified is True
    # a keyless (pre-2.8) node advertises no key and is unverified
    keyless = next(n for n in cap.nodes if not n.public_key)
    assert not capture.node_to_nodeinfo(keyless, last_heard=1).user.public_key


def test_node_favorite_reaches_nodeinfo():
    from meshtastic_mcp.replay import capture

    row = capture.NodeRow(0x1234, "!00001234")
    assert capture.node_to_nodeinfo(row, last_heard=1).is_favorite is False
    row.is_favorite = True
    assert capture.node_to_nodeinfo(row, last_heard=1).is_favorite is True


def test_infra_nodes_get_pun_emoji_shortnames():
    """Infrastructure (router) nodes get a role-pun emoji short name, not an
    abbreviation — the backbone gets personality too.
    """
    from meshtastic_mcp.replay import sim

    cap = sim.generate(nodes=60, days=1, seed=3, start=1_700_000_000)
    router_names = set(sim._ROUTER_NAMES)
    infra = [n for n in cap.nodes if n.long_name in router_names]
    assert infra  # the seeded infra core exists
    assert all(n.short_name in set(sim._INFRA_EMOJI) for n in infra)


def test_observer_is_signed_on_28_editions():
    """The connected/observer node advertises its own PKC public key on a 2.8+
    edition (e.g. DEFCON), so the app shows the local node signed — and not on a
    pre-2.8 edition.
    """
    cap = sim.generate(nodes=5, days=1, seed=1, start=1_700_000_000)
    signed = ReplaySession(
        "d", cap, ReplayParams(host="127.0.0.1", port=0, firmware_edition="DEFCON")
    )
    ni = signed._observer_nodeinfo().node_info
    assert len(ni.user.public_key) == 32  # DEFCON => 2.8 => signed
    unsigned = ReplaySession(
        "v", cap, ReplayParams(host="127.0.0.1", port=0, firmware_edition="VANILLA")
    )
    assert not unsigned._observer_nodeinfo().node_info.user.public_key  # 2.7.x => not signed


def test_pki_and_emoji_fractions_are_tunable():
    from meshtastic_mcp.replay import sim

    prof = {"pki_fraction": 0.0, "emoji_short_fraction": 0.0}
    cap = sim.generate(nodes=100, days=1, seed=2, start=1_700_000_000, profile=prof)
    assert all(n.public_key is None for n in cap.nodes)  # PKI fully off
    # emoji_short_fraction=0 disables *attendee* emoji shorts; infra nodes still
    # get their role-pun emoji (that's not governed by the fraction).
    router_names = set(sim._ROUTER_NAMES)
    attendees = [n for n in cap.nodes if n.long_name not in router_names]
    assert all(n.short_name not in set(sim._EMOJI_SHORT) for n in attendees)


def test_faker_name_path_used_when_available():
    """When Faker is present, node long-names come from it (richer than the
    adj+noun pool); the generator stays deterministic in its per-node seed.
    """
    from meshtastic_mcp.replay import sim

    class _StubFaker:
        def __init__(self):
            self._n = 0

        def seed_instance(self, s):
            self._n = s

        def name(self):
            return f"Person{self._n % 1000}"

        def first_name(self):
            return "Sam"

        def user_name(self):
            return f"user{self._n % 1000}"

        def city(self):
            return "Metropolis"

    seed = 123456789
    a = sim._gen_node_name(seed, _StubFaker())
    b = sim._gen_node_name(seed, _StubFaker())
    assert a == b  # deterministic in the seed
    # a Faker-flavored name is not a bare "<Adj> <Noun>" from the fallback pool
    adj, _, noun = a.partition(" ")
    assert not (adj in sim._ADJ and noun in sim._NOUN) or "Person" in a or "user" in a
    # fallback (no Faker) is the adjective+noun pool
    fb = sim._gen_node_name(seed, None)
    fadj, _, fnoun = fb.partition(" ")
    assert fadj in sim._ADJ and fnoun in sim._NOUN


# ── Fuzzer ───────────────────────────────────────────────────────────────────
def test_fuzz_from_spec_resolves_presets_and_overrides():
    assert fuzz.from_spec(None) is None
    assert fuzz.from_spec("off") is None  # off == disabled
    cfg = fuzz.from_spec("parser", seed=3)
    assert cfg is not None and cfg.name == "parser" and cfg.corrupt_payload > 0
    over = fuzz.from_spec({"preset": "adversary", "flooder_rate": 20, "seed": 9})
    assert over is not None and over.flooder is True and over.flooder_rate == 20 and over.seed == 9
    with pytest.raises(ValueError):
        fuzz.from_spec("nope")


def test_fuzz_on_packet_mutates_and_stays_serializable():
    cap = sim.generate(nodes=20, days=1, seed=1, start=1_700_000_000)
    chi = {c: i for i, c in enumerate(cap.channels)}
    fz = fuzz.Fuzzer(fuzz.preset("chaos", seed=4), cap.nodes, chi)
    produced = 0
    for _ts, raw, ch in cap.packets[:2000]:
        mp = mesh_pb2.MeshPacket()
        mp.ParseFromString(raw)
        for out in fz.on_packet(mp, ch):
            out.SerializeToString()  # every emitted packet stays a valid MeshPacket
            produced += 1
    assert produced > 0
    assert len(fz.stats.counts) >= 4  # chaos exercised several fault kinds
    assert any(k in fz.stats.counts for k in ("corrupt_payload", "garbage_payload"))


def test_fuzz_campaigns_inject_expected_portnums():
    cap = sim.generate(nodes=20, days=1, seed=2, start=1_700_000_000)
    cfg = fuzz.preset("adversary", seed=8)
    # tighten intervals so every campaign fires within the test window
    cfg.evil_twin_interval = cfg.gps_spoofer_interval = 0.01
    cfg.forged_acks_interval = cfg.rogue_admin_interval = cfg.waypoint_spam_interval = 0.01
    fz = fuzz.Fuzzer(cfg, cap.nodes, {c: i for i, c in enumerate(cap.channels)})
    seen_portnums: set[int] = set()
    now = 1000.0
    for _ in range(200):
        now += 0.05
        for mp in fz.on_tick(now):
            mp.SerializeToString()
            seen_portnums.add(mp.decoded.portnum)
    # flooder->TEXT(1), gps->POSITION(3), evil_twin->NODEINFO(4),
    # forged_ack->ROUTING(5), rogue_admin->ADMIN(6), waypoint_spam->WAYPOINT(8)
    assert {1, 3, 4, 5, 6, 8}.issubset(seen_portnums)
    for kind in (
        "flooder",
        "gps_spoofer",
        "evil_twin",
        "forged_acks",
        "rogue_admin",
        "waypoint_spam",
    ):
        assert kind in fz.stats.counts, f"campaign {kind} never fired"


def test_fuzz_drop_and_duplicate_change_stream_volume():
    cap = sim.generate(nodes=15, days=1, seed=6, start=1_700_000_000)
    chi = {c: i for i, c in enumerate(cap.channels)}
    drop = fuzz.Fuzzer(fuzz.FuzzConfig(seed=1, drop=1.0), cap.nodes, chi)
    dup = fuzz.Fuzzer(fuzz.FuzzConfig(seed=1, duplicate=1.0), cap.nodes, chi)
    n_drop = n_dup = 0
    for _ts, raw, ch in cap.packets[:300]:
        a = mesh_pb2.MeshPacket()
        a.ParseFromString(raw)
        b = mesh_pb2.MeshPacket()
        b.ParseFromString(raw)
        n_drop += len(drop.on_packet(a, ch))
        n_dup += len(dup.on_packet(b, ch))
    assert n_drop == 0  # everything dropped
    assert n_dup == 600  # everything duplicated


# ── Channel-hash routing + PSK advertising (caller-supplied specs) ─────────
def test_channel_hash_matches_known_meshtastic_hashes():
    # generic Meshtastic facts: default-key preset channel hashes
    assert capture.channel_hash("LongFast", b"\x01") == 8
    assert capture.channel_hash("ShortTurbo", b"\x01") == 14


def test_from_sqlite_routes_by_ota_hash_with_caller_specs(tmp_path):
    import base64

    # caller owns the channel set: a keyed secondary (hash derived from name+psk),
    # a default public primary, and an explicit catch-all for unmatched hashes.
    key = bytes(range(32))
    secret_hash = capture.channel_hash("Secret", key)
    specs = [
        {"name": "LongFast", "psk": "AQ==", "primary": True},  # hash 8
        {"name": "Secret", "psk": base64.b64encode(key).decode()},  # derived hash
        {"name": "Unknown", "catch_all": True},
    ]
    cap = sim.generate(nodes=10, days=1, seed=1, start=1_700_000_000)
    chosen = [8, secret_hash, 4242]  # 4242 matches nothing -> catch-all
    rows = []
    for i, (ts, raw, _ch) in enumerate(cap.packets[:30]):
        mp = mesh_pb2.MeshPacket()
        mp.ParseFromString(raw)
        mp.channel = chosen[i % len(chosen)]
        rows.append((ts, mp.SerializeToString(), "x"))
    cap.packets = rows
    db = tmp_path / "c.db"
    _write_sqlite(db, cap)

    loaded = capture.from_sqlite(db, limit_nodes=0, channel_specs=specs)
    assert loaded.channels == ["LongFast", "Secret", "Unknown"]
    assert loaded.channel_specs is not None
    assert len(loaded.channel_specs[1].psk) == 32  # Secret's real key carried
    routed = {ch for _ts, _raw, ch in loaded.packets}
    assert routed == {"LongFast", "Secret", "Unknown"}  # incl. catch-all bucket


def test_resolve_channel_specs_passthrough():
    assert capture.resolve_channel_specs(None) is None
    assert capture.resolve_channel_specs([]) is None
    out = capture.resolve_channel_specs([{"name": "A", "psk": "AQ=="}])
    assert out and isinstance(out[0], capture.ChannelSpec) and out[0].name == "A"


# ── fit_profile (tune the sim from a real capture) ────────────────────────
def test_fit_profile_derives_mixes_and_intervals():
    cap = sim.generate(nodes=80, days=2, seed=4, start=1_700_000_000)
    prof = sim.fit_profile(cap)
    # mixes come from the node DB; weights are (name, count) pairs
    assert prof["hw_weights"] and all(isinstance(w, tuple) for w in prof["hw_weights"])
    assert prof["role_weights"]
    assert prof["channels"] == cap.channels
    assert prof["text_base_msgs_per_hour"] >= 0
    assert prof["telemetry_interval"] > 0
    assert set(prof["pos_interval"]) == {"mobile", "router", "default"}
    assert 1 in prof["portnum_mix"] or 67 in prof["portnum_mix"]
    # a profile fitted from a capture round-trips back through generate
    tuned = sim.generate(nodes=50, days=1, seed=2, profile=prof, channels=prof["channels"])
    assert tuned.channels == cap.channels
    assert len(tuned.packets) > 0


# ── Engine polish: observer position, Replay Clock, modem preset, connect hint ─
def test_capture_center_is_median_position():
    cap = sim.generate(nodes=40, days=1, seed=9, start=1_700_000_000)
    center = cap.center()
    assert center is not None
    lat, lon = center
    assert isinstance(lat, int) and isinstance(lon, int)
    # VLA-ish bounds for the synthetic venue
    assert 33_000_000_0 < lat < 35_000_000_0
    assert -109_000_000_0 < lon < -106_000_000_0


def test_replay_clock_and_observer_position_and_preset():
    cap = sim.generate(nodes=30, days=1, seed=3, start=1_700_000_000)
    sess = ReplaySession(
        "t",
        cap,
        ReplayParams(
            host="127.0.0.1",
            port=0,
            rate=800,
            node_delay=0,
            announce_interval=0.1,
            modem_preset="SHORT_TURBO",
            firmware_edition="DEFCON",
        ),
    )
    import socket as _sk

    probe = _sk.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    sess.params.port = port
    sess.start()
    try:
        deadline = time.time() + 5
        client = None
        while time.time() < deadline:
            try:
                client = socket.create_connection(("127.0.0.1", port), timeout=1)
                break
            except OSError:
                time.sleep(0.05)
        assert client is not None
        _send_toradio(client, want_config_id=69420)
        _send_toradio(client, want_config_id=69421)
        observer_pos = None
        clock_seen = False
        preset = None
        announces = 0
        edition = None
        pio_env = None
        device_id_len = 0
        t0 = time.time()
        while time.time() - t0 < 3:
            fr = _read_frame(client)
            v = fr.WhichOneof("payload_variant")
            if v == "my_info":
                edition = fr.my_info.firmware_edition
                pio_env = fr.my_info.pio_env
                device_id_len = len(fr.my_info.device_id)
            if v == "node_info":
                if fr.node_info.num == 0x42524331:
                    observer_pos = (
                        fr.node_info.position.latitude_i,
                        fr.node_info.position.longitude_i,
                    )
                if fr.node_info.num == 0x5245504C:
                    clock_seen = True
            elif v == "config" and fr.config.HasField("lora"):
                preset = fr.config.lora.modem_preset
            elif v == "packet" and fr.packet.decoded.portnum == 1:
                announces += 1
        client.close()
        assert observer_pos == cap.center()  # "you are here" = capture center
        assert clock_seen  # Replay Clock node introduced
        assert preset == 8  # SHORT_TURBO
        assert announces >= 1  # kickoff + progress posted
        assert edition == mesh_pb2.FirmwareEdition.DEFCON  # event banner
        assert pio_env == "replay"
        assert device_id_len == 16
    finally:
        sess.stop()


@pytest.mark.timing
def test_rate_is_accurately_paced():
    """A requested steady `rate` must actually be delivered.

    Regression for drift-prone pacing: the old loop slept a fixed `1/rate` each
    packet, so the per-packet protobuf work + OS wait-overshoot were *added* on
    top of every interval and the achieved rate sagged ~15-25% below target
    (requesting 120/s yielded ~99/s). Deadline-anchored pacing absorbs that, so
    the measured rate tracks the request closely. Tolerance is generous to stay
    non-flaky on a loaded CI box; the pre-fix behavior missed the lower bound.
    """
    cap = sim.generate(nodes=60, days=1, seed=13, start=1_700_000_000)
    target = 200.0
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    sess = ReplaySession(
        "paced",
        cap,
        ReplayParams(host="127.0.0.1", port=port, rate=target, node_delay=0, loop=True),
    )
    sess.start()
    try:
        deadline = time.time() + 5
        client = None
        while time.time() < deadline:
            try:
                client = socket.create_connection(("127.0.0.1", port), timeout=1)
                break
            except OSError:
                time.sleep(0.05)
        assert client is not None
        client.settimeout(10)
        _send_toradio(client, want_config_id=69420)
        _send_toradio(client, want_config_id=69421)
        # drain handshake, then skip the node-DB burst so we measure the stream
        t0 = time.time()
        while time.time() - t0 < 5 and not sess.state.connected:
            _read_frame(client)
        skip_until = time.time() + 0.4
        while time.time() < skip_until:
            _read_frame(client)
        # measure achieved stream rate over a ~2s window
        pkts = 0
        start = time.time()
        while time.time() - start < 2.0:
            fr = _read_frame(client)
            if fr.WhichOneof("payload_variant") == "packet":
                pkts += 1
        measured = pkts / (time.time() - start)
        client.close()
        assert 0.88 * target <= measured <= 1.15 * target, (
            f"measured {measured:.1f}/s vs {target}/s"
        )
    finally:
        sess.stop()


def test_client_disconnect_mid_stream_survives_with_loop():
    """A mid-stream client disconnect must not kill a `loop=True` session.

    Regression: the stream thread treated any send failure as session-fatal
    (`stop.set()`), so an app closing/reconnecting mid-pass tore down the whole
    listener despite `loop=True` (found live: a real app disconnect ended the
    session with 'Connection reset by peer'). Now the stream severs only its own
    connection; the accept loop keeps listening and a reconnect streams again.
    """

    def _connect(port):
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                return socket.create_connection(("127.0.0.1", port), timeout=1)
            except OSError:
                time.sleep(0.05)
        return None

    def _handshake_and_get_packets(client):
        client.settimeout(10)
        _send_toradio(client, want_config_id=69420)
        _send_toradio(client, want_config_id=69421)
        local_stats_seen = False
        streamed_packet_seen = False
        t0 = time.time()
        while time.time() - t0 < 5 and not (local_stats_seen and streamed_packet_seen):
            fr = _read_frame(client)
            if fr.WhichOneof("payload_variant") != "packet":
                continue
            packet = fr.packet
            if getattr(packet, "from") != OBSERVER_NUM:
                streamed_packet_seen = True
                continue
            if packet.decoded.portnum != 67:
                continue
            telemetry = telemetry_pb2.Telemetry()
            telemetry.ParseFromString(packet.decoded.payload)
            local_stats_seen |= telemetry.WhichOneof("variant") == "local_stats"
        return local_stats_seen, streamed_packet_seen

    cap = sim.generate(nodes=20, days=1, seed=8, start=1_700_000_000)
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    sess = ReplaySession(
        "reconnect",
        cap,
        ReplayParams(host="127.0.0.1", port=port, rate=300, node_delay=0, loop=True),
    )
    sess.start()
    try:
        first = _connect(port)
        assert first is not None
        assert _handshake_and_get_packets(first) == (True, True)
        # hard-disconnect mid-stream (app closed / reset by peer)
        first.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        first.close()
        # the session must survive: not ended, stop not set
        deadline = time.time() + 3
        while time.time() < deadline and sess.state.connected:
            time.sleep(0.05)
        assert not sess.state.stop.is_set()
        assert sess.state.ended is False
        # and a reconnect must handshake + stream again
        second = _connect(port)
        assert second is not None, "listener gone after mid-stream disconnect"
        assert _handshake_and_get_packets(second) == (True, True)
        second.close()
    finally:
        sess.stop()


def test_duration_derives_steady_rate():
    """`duration` compresses the whole windowed capture into a fixed wall-clock
    span by deriving a steady rate of `len(window) / duration`, overriding any
    `rate`. Status must surface the duration mode + target/achieved rate.
    """
    cap = sim.generate(nodes=40, days=1, seed=17, start=1_700_000_000)
    n = len(cap.packets)
    assert n > 0
    sess = ReplaySession(
        "dur",
        cap,
        # duration wins over the (contradictory) rate below
        ReplayParams(host="127.0.0.1", port=0, rate=999.0, duration=30.0, node_delay=0),
    )
    assert sess.params.rate == pytest.approx(n / 30.0)
    from meshtastic_mcp.replay.engine import _status_dict

    st = _status_dict(sess)
    assert st["target_rate"] == pytest.approx(round(n / 30.0, 2))
    assert "duration 30.0s" in st["mode"]


def test_duration_nonpositive_is_rejected():
    """`duration <= 0` is a boundary error, not a silent fall-through to 1x."""
    cap = sim.generate(nodes=10, days=1, seed=1, start=1_700_000_000)
    for bad in (0, -5.0):
        with pytest.raises(ValueError, match="duration"):
            ReplaySession("bad", cap, ReplayParams(host="127.0.0.1", port=0, duration=bad))


def test_dupe_every_negative_is_rejected():
    cap = sim.generate(nodes=10, days=1, seed=1, start=1_700_000_000)
    with pytest.raises(ValueError, match="dupe_every"):
        ReplaySession("bad", cap, ReplayParams(dupe_every=-1))


def test_session_does_not_mutate_caller_params():
    """Constructing a session must not mutate the caller's ReplayParams (it owns
    a private copy — it derives rate from duration and rewrites port on bind).
    """
    cap = sim.generate(nodes=10, days=1, seed=1, start=1_700_000_000)
    params = ReplayParams(host="127.0.0.1", port=0, duration=30.0, node_delay=0)
    ReplaySession("copy", cap, params)
    assert params.rate is None  # derivation happened on the session's copy
    assert params.duration == 30.0


def test_status_includes_connect_hint():
    from meshtastic_mcp.replay import get_manager

    cap = sim.generate(nodes=10, days=1, seed=1, start=1_700_000_000)
    mgr = get_manager()
    import socket as _sk

    probe = _sk.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    st = mgr.start(cap, ReplayParams(host="127.0.0.1", port=port, rate=100, node_delay=0))
    try:
        assert any(c.endswith(f":{port}") for c in st["connect"])
    finally:
        mgr.stop(st["id"])


# ── Builders + live injection + scenarios ──────────────────────────────
def test_build_waypoint_encodes_geofence_fields():
    from meshtastic_mcp.replay import build

    pl = build.waypoint_payload(
        37.0,
        -122.0,
        name="GF",
        geofence_radius=500,
        bbox=(36.9, -122.1, 37.1, -121.9),
        notify_on_enter=True,
        notify_on_exit=True,
    )
    # base fields parse with the (older) bundled proto; geofence fields appended raw
    w = mesh_pb2.Waypoint()
    w.ParseFromString(pl)
    assert w.name == "GF" and w.latitude_i == 370000000
    assert build._tag(9, 0) + build._varint(500) in pl  # geofence_radius
    assert build._tag(11, 0) + b"\x01" in pl  # notify_on_enter
    assert build._tag(10, 2) in pl  # bounding_box (length-delimited sub-message)


def test_from_kind_builds_each_packet_type():
    from meshtastic_mcp.replay import build

    cases = {
        "waypoint": {"lat": 1.0, "lon": 2.0, "geofence_radius": 100},
        "position": {"lat": 1.0, "lon": 2.0},
        "text": {"body": "hi"},
        "nodeinfo": {"id": "!00000001", "long_name": "N"},
        "raw": {"portnum": 70, "payload_hex": "deadbeef"},
    }
    want = {"waypoint": 8, "position": 3, "text": 1, "nodeinfo": 4, "raw": 70}
    for kind, args in cases.items():
        mp = build.from_kind(kind, args, from_node=0xABCD)
        assert mp.decoded.portnum == want[kind]
        assert getattr(mp, "from") == 0xABCD
    with pytest.raises(ValueError):
        build.from_kind("bogus", {}, from_node=1)


def test_fromradio_from_kind_builds_fileinfo():
    from meshtastic_mcp.replay import build

    fr = build.fromradio_from_kind("fileinfo", {"file_name": "log.bin", "size_bytes": 4096})
    assert fr.WhichOneof("payload_variant") == "fileInfo"
    assert fr.fileInfo.file_name == "log.bin"
    assert fr.fileInfo.size_bytes == 4096
    # Adversarial negative size_bytes must still encode (masked into uint32) rather
    # than raising -- replay_inject_fileinfo advertises negative values as a fuzz case.
    neg = build.fromradio_from_kind("fileinfo", {"file_name": "x", "size_bytes": -1})
    assert neg.fileInfo.size_bytes == 0xFFFFFFFF
    with pytest.raises(ValueError):
        build.fromradio_from_kind("bogus", {})


def test_fromradio_from_kind_builds_client_notifications():
    """Every ClientNotification variant builds + round-trips: the two marker variants
    (with firmware's canned text), the three key-verification steps (structured fields),
    and a plain-text notification. Level maps from its name.
    """
    from meshtastic_mcp.replay import build

    # low-entropy (the pre-2.8 weak-key alert) — variant set + default firmware text
    fr = build.fromradio_from_kind("client_notification", {"variant": "low_entropy_key"})
    cn = mesh_pb2.FromRadio.FromString(fr.SerializeToString()).clientNotification
    assert cn.WhichOneof("payload_variant") == "low_entropy_key"
    assert "regenerated" in cn.message
    assert cn.level == mesh_pb2.LogRecord.Level.WARNING

    assert (
        build.fromradio_from_kind(
            "client_notification", {"variant": "duplicated_public_key"}
        ).clientNotification.WhichOneof("payload_variant")
        == "duplicated_public_key"
    )

    # key-verification request + inform — structured fields populated
    fr = build.fromradio_from_kind(
        "client_notification",
        {"variant": "key_verification_number_request", "nonce": 11, "remote_longname": "Alice"},
    )
    kv = mesh_pb2.FromRadio.FromString(
        fr.SerializeToString()
    ).clientNotification.key_verification_number_request
    assert kv.nonce == 11 and kv.remote_longname == "Alice"

    fr = build.fromradio_from_kind(
        "client_notification",
        {
            "variant": "key_verification_number_inform",
            "nonce": 22,
            "remote_longname": "Alice",
            "security_number": 4242,
        },
    )
    cn = mesh_pb2.FromRadio.FromString(fr.SerializeToString()).clientNotification
    assert cn.WhichOneof("payload_variant") == "key_verification_number_inform"
    kv = cn.key_verification_number_inform
    assert kv.nonce == 22 and kv.remote_longname == "Alice" and kv.security_number == 4242

    # key-verification final — structured fields populated
    fr = build.fromradio_from_kind(
        "client_notification",
        {
            "variant": "key_verification_final",
            "nonce": 777,
            "remote_longname": "Bob",
            "is_sender": True,
            "verification_characters": "AB12CD",
            "level": "INFO",
        },
    )
    cn = mesh_pb2.FromRadio.FromString(fr.SerializeToString()).clientNotification
    assert cn.WhichOneof("payload_variant") == "key_verification_final"
    kv = cn.key_verification_final
    assert kv.nonce == 777 and kv.remote_longname == "Bob"
    assert kv.isSender is True and kv.verification_characters == "AB12CD"
    assert cn.level == mesh_pb2.LogRecord.Level.INFO

    # plain text — no variant, just message
    fr = build.fromradio_from_kind(
        "client_notification", {"variant": "text", "message": "heads up"}
    )
    cn = fr.clientNotification
    assert cn.WhichOneof("payload_variant") is None and cn.message == "heads up"

    with pytest.raises(ValueError):
        build.fromradio_from_kind("client_notification", {"variant": "nope"})


def test_from_events_builds_scenario_capture():
    cap = capture.from_events(
        [
            {"from": 0xA1, "kind": "nodeinfo", "args": {"id": "!000000a1", "long_name": "Trk"}},
            {
                "from": 0xA1,
                "kind": "waypoint",
                "args": {"lat": 37.0, "lon": -122.0, "geofence_radius": 500},
            },
            {"from": 0xA1, "kind": "position", "args": {"lat": 37.0, "lon": -122.0}, "delay": 5},
        ],
        start=1_700_000_000,
    )
    assert len(cap.packets) == 3
    assert len(cap.nodes) == 1 and cap.nodes[0].long_name == "Trk"
    ts = [p[0] for p in cap.packets]
    assert ts == sorted(ts) and ts[-1] - ts[0] == 6  # inter-event deltas 1 + 5


def test_live_inject_reaches_client():
    from meshtastic_mcp.replay import build, get_manager

    cap = sim.generate(nodes=20, days=1, seed=1, start=1_700_000_000)
    mgr = get_manager()
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    st = mgr.start(cap, ReplayParams(host="127.0.0.1", port=port, rate=600, node_delay=0))
    sid = st["id"]
    try:
        client = None
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                client = socket.create_connection(("127.0.0.1", port), timeout=1)
                break
            except OSError:
                time.sleep(0.05)
        assert client is not None
        _send_toradio(client, want_config_id=69420)
        _send_toradio(client, want_config_id=69421)
        time.sleep(0.3)
        mp = build.from_kind(
            "waypoint",
            {"lat": 40.0, "lon": -74.0, "geofence_radius": 250, "name": "INJ"},
            from_node=0xB2,
        )
        res = mgr.inject(sid, [mp], channel="LongFast")
        assert res["queued"] == 1
        found = False
        t0 = time.time()
        while time.time() - t0 < 3 and not found:
            fr = _read_frame(client)
            if fr.WhichOneof("payload_variant") == "packet" and fr.packet.decoded.portnum == 8:
                w = mesh_pb2.Waypoint()
                w.ParseFromString(fr.packet.decoded.payload)
                if w.name == "INJ":
                    found = True
        client.close()
        assert found  # injected waypoint reached the live client
        assert mgr.status(sid)["injected"] >= 1
    finally:
        mgr.stop(sid)


def test_live_inject_fromradio_reaches_client():
    """inject_fromradio() is the handshake-only counterpart to inject(): a raw FromRadio
    (e.g. fileInfo) with no MeshPacket envelope, delivered outside the initial handshake
    window. Regression coverage for the gap found while adversarial-fuzz-testing
    Meshtastic-Android: there was no way to exercise a client's FileInfo handler
    (STATE_SEND_FILEMANIFEST) mid-session, only at connect time.
    """
    from meshtastic_mcp.replay import build, get_manager

    cap = sim.generate(nodes=5, days=1, seed=1, start=1_700_000_000)
    mgr = get_manager()
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    st = mgr.start(cap, ReplayParams(host="127.0.0.1", port=port, rate=600, node_delay=0))
    sid = st["id"]
    try:
        client = None
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                client = socket.create_connection(("127.0.0.1", port), timeout=1)
                break
            except OSError:
                time.sleep(0.05)
        assert client is not None
        _send_toradio(client, want_config_id=69420)
        _send_toradio(client, want_config_id=69421)
        time.sleep(0.3)

        fr_in = build.fromradio_from_kind(
            "fileinfo", {"file_name": "evil.bin", "size_bytes": 999999999}
        )
        res = mgr.inject_fromradio(sid, [fr_in])
        assert res["queued"] == 1
        found = False
        t0 = time.time()
        while time.time() - t0 < 3 and not found:
            fr = _read_frame(client)
            if (
                fr.WhichOneof("payload_variant") == "fileInfo"
                and fr.fileInfo.file_name == "evil.bin"
            ):
                found = True
        client.close()
        assert found  # injected FileInfo reached the live client
        assert mgr.status(sid)["injected"] >= 1
    finally:
        mgr.stop(sid)


def test_live_inject_client_notification_reaches_client():
    """A ClientNotification (low_entropy_key) injected mid-session reaches the connected
    client as a top-level FromRadio with the right variant + text — so an app's
    notification UI can be driven hardware-free.
    """
    from meshtastic_mcp.replay import build, get_manager

    cap = sim.generate(nodes=5, days=1, seed=1, start=1_700_000_000)
    mgr = get_manager()
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    st = mgr.start(cap, ReplayParams(host="127.0.0.1", port=port, rate=600, node_delay=0))
    sid = st["id"]
    try:
        client = None
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                client = socket.create_connection(("127.0.0.1", port), timeout=1)
                break
            except OSError:
                time.sleep(0.05)
        assert client is not None
        _send_toradio(client, want_config_id=69420)
        _send_toradio(client, want_config_id=69421)
        time.sleep(0.3)

        fr_in = build.fromradio_from_kind("client_notification", {"variant": "low_entropy_key"})
        assert mgr.inject_fromradio(sid, [fr_in])["queued"] == 1
        found = None
        t0 = time.time()
        while time.time() - t0 < 3 and found is None:
            fr = _read_frame(client)
            if fr.WhichOneof("payload_variant") == "clientNotification":
                found = fr.clientNotification
        client.close()
        assert found is not None, "ClientNotification did not reach the client"
        assert found.WhichOneof("payload_variant") == "low_entropy_key"
        assert "regenerated" in found.message
    finally:
        mgr.stop(sid)


def test_port_in_use_raises_clear_error():
    from meshtastic_mcp.replay import PortInUseError, get_manager

    cap = sim.generate(nodes=5, days=1, seed=1, start=1_700_000_000)
    mgr = get_manager()
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    a = mgr.start(cap, ReplayParams(host="127.0.0.1", port=port, rate=100, node_delay=0))
    try:
        with pytest.raises(PortInUseError):
            ReplaySession("dup", cap, ReplayParams(host="127.0.0.1", port=port)).start()
    finally:
        mgr.stop(a["id"])


def test_inject_through_fuzzer_mutates():
    # fuzz=True runs the injected packet through the active fuzz mutator
    from meshtastic_mcp.replay import build
    from meshtastic_mcp.replay import fuzz as fz

    cap = sim.generate(nodes=10, days=1, seed=1, start=1_700_000_000)
    chi = {c: i for i, c in enumerate(cap.channels)}
    fuzzer = fz.Fuzzer(fz.FuzzConfig(seed=1, garbage_payload=1.0), cap.nodes, chi)
    mp = build.from_kind("text", {"body": "clean message"}, from_node=1)
    before = mp.decoded.payload
    outs = fuzzer.on_packet(mp, "LongFast")
    assert outs[0].decoded.payload != before  # garbage_payload mutated it


def test_idle_reader_does_not_trip_send_timeout():
    """Regression for the `client.settimeout()` bug (found 2026-07-01 against a real
    Android app): a shared socket timeout bounded *both* send() and recv(), so a
    client that legitimately went quiet for `send_timeout` seconds (normal for this
    push-mostly protocol — the client only sends ToRadio for user actions/heartbeats)
    got its connection killed and misreported as "timed out", as if the client itself
    had stalled. Fixed via real SO_SNDTIMEO (`_set_send_timeout`), which only bounds
    sends. This test connects, completes the handshake, then goes idle on the client
    side for longer than `send_timeout` — the session must still be connected
    afterward, with no error, and still able to deliver stream packets.
    """
    cap = sim.generate(nodes=10, days=1, seed=5, start=1_700_000_000)
    params = ReplayParams(host="127.0.0.1", port=0, rate=50, node_delay=0, send_timeout=0.3)
    sess = ReplaySession("idle-reader", cap, params)
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    sess.params.port = port
    sess.start()
    try:
        deadline = time.time() + 5
        client = None
        while time.time() < deadline:
            try:
                client = socket.create_connection(("127.0.0.1", port), timeout=1)
                break
            except OSError:
                time.sleep(0.05)
        assert client is not None

        _send_toradio(client, want_config_id=69420)
        _send_toradio(client, want_config_id=69421)
        # drain the handshake burst so nothing lingers in the socket buffer
        t0 = time.time()
        while time.time() - t0 < 2:
            _read_frame(client)
            if sess.state.connected:
                break

        # Now go idle on the client side for > send_timeout (0.3s) — the old code
        # would have the server's recv() time out here and tear the connection down.
        time.sleep(1.0)

        assert sess.state.connected is True
        assert sess.state.error is None

        # and the connection must still be usable afterward
        fr = _read_frame(client)
        assert fr.WhichOneof("payload_variant") is not None
        client.close()
    finally:
        sess.stop()


def test_stop_unblocks_idle_client_thread():
    """`stop()` must shutdown() the connected client socket, not just close the
    listening socket — otherwise, since recv() is now intentionally left blocking
    with no timeout (see above), an idly-connected client's serve thread would
    never notice `state.stop` and `ended` would never become True.
    """
    cap = sim.generate(nodes=5, days=1, seed=2, start=1_700_000_000)
    params = ReplayParams(host="127.0.0.1", port=0, rate=50, node_delay=0, loop=False)
    sess = ReplaySession("stop-unblock", cap, params)
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    sess.params.port = port
    sess.start()
    client = socket.create_connection(("127.0.0.1", port), timeout=2)
    try:
        _send_toradio(client, want_config_id=69420)
        _read_frame(client)  # at least one reply -> handshake under way
        sess.stop()
        deadline = time.time() + 3
        while time.time() < deadline and not sess.state.ended:
            time.sleep(0.05)
        assert sess.state.ended is True
    finally:
        client.close()


def test_replay_session_writes_lifecycle_log(tmp_path, monkeypatch):
    """Every session gets its own append-only JSONL for post-run analysis —
    lifecycle events (create/listen/connect/disconnect/end), not just whatever a
    caller happened to poll live via `replay_status()`.
    """
    monkeypatch.setenv("MESHTASTIC_MCP_DATA_DIR", str(tmp_path))
    cap = sim.generate(nodes=5, days=1, seed=1, start=1_700_000_000)
    params = ReplayParams(host="127.0.0.1", port=0, rate=50, node_delay=0, loop=False)
    sess = ReplaySession("log-test", cap, params)
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    sess.params.port = port
    sess.start()
    client = socket.create_connection(("127.0.0.1", port), timeout=2)
    try:
        _send_toradio(client, want_config_id=69420)
        _read_frame(client)
    finally:
        client.close()
        sess.stop()
        deadline = time.time() + 3
        while time.time() < deadline and not sess.state.ended:
            time.sleep(0.05)

    import json

    # _replay_log_dir() = _recorder_default_dir().parent / "replay-logs", and
    # _recorder_default_dir() = $MESHTASTIC_MCP_DATA_DIR/.mtlog, so both land
    # as siblings directly under tmp_path.
    log_path = tmp_path / "replay-logs" / "log-test.jsonl"
    assert log_path.is_file(), f"expected lifecycle log at {log_path}"
    kinds = [json.loads(line)["kind"] for line in log_path.read_text().splitlines()]
    assert "session_created" in kinds
    assert "listening" in kinds
    assert "client_connected" in kinds
    assert kinds[-1] in ("session_ended",)  # always the last event written


# ── Beacon (MESH_BEACON_APP = 37) ────────────────────────────────────────────


def test_build_beacon_payload_encodes_message_and_offers():
    from meshtastic_mcp.replay import build

    # message only
    pl = build.beacon_payload("hello mesh")
    assert b"hello mesh" in pl
    # field 1 (message) uses tag 0x0A (field=1, wire=2)
    assert pl.startswith(bytes([0x0A]))

    # with channel offer
    pl2 = build.beacon_payload(
        "join us",
        offer_channel_name="MeshCon",
        offer_channel_psk=b"\x01",
        offer_region="US",
        offer_preset="LONG_FAST",
    )
    assert b"join us" in pl2
    assert b"MeshCon" in pl2
    # field 3 (offer_region=US=1) → tag 0x18 + varint 1
    assert bytes([0x18, 0x01]) in pl2
    # field 4 (offer_preset=LONG_FAST=0) → tag 0x20 + varint 0
    assert bytes([0x20, 0x00]) in pl2


def test_from_kind_builds_beacon():
    from meshtastic_mcp.replay import build

    mp = build.from_kind(
        "beacon",
        {"message": "test beacon", "offer_region": "US", "offer_preset": "LONG_FAST"},
        from_node=0xBEAC,
    )
    assert mp.decoded.portnum == build.MESH_BEACON_APP  # 37
    assert b"test beacon" in mp.decoded.payload
    assert getattr(mp, "from") == 0xBEAC


def test_sim_emits_beacon_packets():
    """sim.generate must include MESH_BEACON_APP (portnum 37) with routers."""
    cap = sim.generate(nodes=60, days=2, seed=7, start=1_700_000_000)
    counts = _portnum_counts(cap)
    assert 37 in counts, "MESH_BEACON_APP (portnum 37) missing from synthetic capture"
    assert counts[37] >= 1


def test_sim_waypoints_include_geofenced_variants():
    """sim.generate must include at least some waypoints with geofence fields."""
    from meshtastic_mcp.replay import build

    cap = sim.generate(nodes=60, days=3, seed=42, start=1_700_000_000)
    geofenced = 0
    for _ts, raw, _ch in cap.packets:
        mp = mesh_pb2.MeshPacket()
        mp.ParseFromString(raw)
        if mp.decoded.portnum != 8:
            continue
        payload = mp.decoded.payload
        # The sim appends geofence fields 9/11/12 (geofence_radius,
        # notify_on_enter, notify_on_exit) as raw wire bytes. A bare tag-9
        # byte (0x48) can occur incidentally inside lat/lon varints, so require
        # both the geofence_radius tag *and* the notify enter/exit tag pair
        # (0x58 0x01 0x60 0x01) — an appended suffix that is highly unlikely to
        # collide with the standard Waypoint encoding.
        notify_pair = build._tag(11, 0) + build._varint(1) + build._tag(12, 0) + build._varint(1)
        if build._tag(9, 0) in payload and notify_pair in payload:
            geofenced += 1
    assert geofenced >= 1, "no geofenced waypoints found in synthetic capture"


def test_from_kind_waypoint_wires_description():
    """from_kind must forward `description` into the Waypoint payload (regression:
    the field was silently dropped, so injected waypoints had empty descriptions).
    """
    from meshtastic_mcp.replay import build

    mp = build.from_kind(
        "waypoint",
        {"lat": 37.7, "lon": -122.4, "name": "Perimeter", "description": "geofenced POI"},
        from_node=0xBEEF,
    )
    assert mp.decoded.portnum == 8
    w = mesh_pb2.Waypoint()
    w.ParseFromString(mp.decoded.payload)
    assert w.name == "Perimeter"
    assert w.description == "geofenced POI"


def test_sim_traceroutes_are_request_response_pairs():
    """The sim must emit traceroute *responses*, not just in-flight requests.

    Apps only surface traceroute responses — their logs gate on a nonzero
    `decoded.request_id` (a zero id is an in-flight request they ignore). A
    capture of request-style-only traceroutes therefore renders an empty
    traceroute log (found live streaming to the Apple app). Responses must
    reference a real request id and follow firmware RouteDiscovery semantics:
    intermediate relays only in route (endpoints implied by from/to), SNR lists
    one-per-receiving-hop (len == len(route) + 1), mirrored route_back.
    """
    cap = sim.generate(nodes=60, days=2, seed=7, start=1_700_000_000)
    requests: dict[int, mesh_pb2.MeshPacket] = {}
    responses = []
    for _ts, raw, _ch in cap.packets:
        mp = mesh_pb2.MeshPacket()
        mp.ParseFromString(raw)
        if mp.decoded.portnum != 70:
            continue
        if mp.decoded.request_id:
            responses.append(mp)
        else:
            requests[mp.id] = mp
    assert requests, "no traceroute requests in the sim"
    assert responses, "no traceroute responses in the sim (apps would log nothing)"
    for resp in responses:
        req = requests.get(resp.decoded.request_id)
        assert req is not None, "response references a request id that was never emitted"
        # response flows dest -> requester
        assert getattr(resp, "from") == req.to
        assert resp.to == getattr(req, "from")
        assert resp.hop_start > 0  # apps gate route-back rendering on this
        rd = mesh_pb2.RouteDiscovery()
        rd.ParseFromString(resp.decoded.payload)
        assert getattr(req, "from") not in rd.route  # endpoints implied, not listed
        assert req.to not in rd.route
        assert len(rd.snr_towards) == len(rd.route) + 1
        assert len(rd.snr_back) == len(rd.route_back) + 1
        assert list(rd.route_back) == list(reversed(rd.route))
    # requests are want_response probes with an empty RouteDiscovery
    for req in requests.values():
        assert req.decoded.want_response is True


# ── BBS/bot plane (PROFILE["bots"], opt-in) ─────────────────────────────────
def test_sim_bots_off_by_default():
    """Presets stay calibrated: no bot nodes, no tapbacks unless opted in."""
    cap = sim.generate(nodes=40, days=1, seed=9, start=1_700_000_000)
    bot_names = {ln for ln, _sn, _hw in sim._BOT_IDENTITIES}
    assert not any(n.long_name in bot_names for n in cap.nodes)
    mp = mesh_pb2.MeshPacket()
    for _ts, raw, _ch in cap.packets:
        mp.Clear()
        mp.ParseFromString(raw)
        assert not (mp.decoded.portnum == 1 and mp.decoded.emoji)


def test_sim_bot_nums_never_collide_with_attendees():
    """Bot node nums must sit outside the attendee draw range (0x10000000..
    0xEFFFFFFF) so a bot never merges with a generated attendee in the node DB.
    """
    prof = {"bots": {"count": 17, "storms_per_day": 5, "tapback_storm": 5}}
    cap = sim.generate(nodes=200, days=1, seed=4, start=1_700_000_000, profile=prof)
    bot_names = {ln for ln, _sn, _hw in sim._BOT_IDENTITIES}
    bot_nums = {n.num for n in cap.nodes if n.long_name in bot_names}
    attendee_nums = {n.num for n in cap.nodes if n.long_name not in bot_names}
    assert len(bot_nums) == 17
    assert bot_nums.isdisjoint(attendee_nums)
    assert all(n > 0xEFFFFFFF for n in bot_nums)  # above the attendee range
    assert all(n < 0xFFFFFFFF for n in bot_nums)  # below broadcast


def test_sim_bots_scene():
    """`profile={"bots": {...}}` emits the full BBS scene: bot nodes in the DB,
    trigger/pile-on text storms, tapbacks threading real packet ids (one
    legendary message collecting `tapback_storm` reactions, its body carrying
    the word "tapback" so it's findable in an app search), per-bot beacons, and
    attendee→bot traceroute response pairs — deterministic per seed.
    """
    prof = {"bots": {"count": 5, "storms_per_day": 40, "tapback_storm": 30}}
    cap = sim.generate(nodes=60, days=1, seed=9, start=1_700_000_000, profile=prof)
    base = sim.generate(nodes=60, days=1, seed=9, start=1_700_000_000)
    assert len(cap.nodes) == len(base.nodes) + 5
    bot_nums = {
        n.num for n in cap.nodes if n.long_name in {ln for ln, _sn, _hw in sim._BOT_IDENTITIES}
    }
    assert len(bot_nums) == 5

    mp = mesh_pb2.MeshPacket()
    all_ids: set[int] = set()
    reactions: Counter = Counter()
    legendary_id = None
    bot_texts = bot_beacons = bot_tr_responses = 0
    for _ts, raw, _ch in cap.packets:
        mp.Clear()
        mp.ParseFromString(raw)
        all_ids.add(mp.id)
        frm = getattr(mp, "from")
        if mp.decoded.portnum == 1:
            if mp.decoded.emoji:
                assert mp.decoded.reply_id != 0  # a tapback always threads a message
                reactions[mp.decoded.reply_id] += 1
            else:
                if "tapback" in mp.decoded.payload.decode("utf-8", "replace"):
                    legendary_id = mp.id
                if frm in bot_nums:
                    bot_texts += 1
        elif mp.decoded.portnum == 37 and frm in bot_nums:
            bot_beacons += 1
        elif mp.decoded.portnum == 70 and mp.decoded.request_id and frm in bot_nums:
            bot_tr_responses += 1

    assert bot_texts > 0  # bots piled on triggers
    assert bot_beacons > 0  # bots advertise themselves
    assert bot_tr_responses > 0  # attendees traced the bots, bots answered
    assert sum(reactions.values()) > 0
    assert all(rid in all_ids for rid in reactions)  # every tapback threads a real packet
    assert legendary_id is not None, 'no searchable "tapback" message emitted'
    assert reactions[legendary_id] == 30  # the legendary storm hits tapback_storm exactly
    ts = [p[0] for p in cap.packets]
    assert ts == sorted(ts)  # merged scene stays time-ordered
    cap2 = sim.generate(nodes=60, days=1, seed=9, start=1_700_000_000, profile=prof)
    assert [p[0] for p in cap2.packets] == ts  # deterministic per seed


def test_from_kind_text_tapback():
    from meshtastic_mcp.replay import build

    mp = build.from_kind("text", {"body": "👍", "reply_id": 0xBEEF, "emoji": True}, from_node=1)
    assert mp.decoded.portnum == 1
    assert mp.decoded.reply_id == 0xBEEF
    assert mp.decoded.emoji == 1
    plain = build.from_kind("text", {"body": "hi"}, from_node=1)
    assert plain.decoded.reply_id == 0 and plain.decoded.emoji == 0


def test_from_kind_traceroute_request_id_builds_response():
    from meshtastic_mcp.replay import build

    mp = build.from_kind(
        "traceroute",
        {"route": [0x2222], "snr_towards": [10, 20], "request_id": 0xAB12},
        from_node=0x3333,
        to_node=0x1111,
    )
    assert mp.decoded.request_id == 0xAB12
    # default stays a request (0 = unset on the wire)
    mp2 = build.from_kind("traceroute", {"route": []}, from_node=1, to_node=2)
    assert mp2.decoded.request_id == 0


# ── conference-stress preset + replay CLI ───────────────────────────────────
PROFILE_DEFAULT_TELEMETRY = 1800  # firmware-default cadence in the base PROFILE


def test_conference_stress_preset_bundles_the_scene():
    """`conference-stress` = the dense-convention scenario at gateway-observed
    density with the BBS/bot plane on by default — the one-preset stress run.
    """
    prof = sim.preset_profile("conference-stress")
    assert prof["label_prefix"] == "conference-stress"
    assert prof["bots"]["count"] == 17
    assert prof["telemetry_interval"] > PROFILE_DEFAULT_TELEMETRY  # throttled cadences
    cap = sim.generate(nodes=50, days=1, seed=3, start=1_700_000_000, profile=prof)
    mp = mesh_pb2.MeshPacket()
    tapbacks = 0
    for _ts, raw, _ch in cap.packets:
        mp.Clear()
        mp.ParseFromString(raw)
        if mp.decoded.portnum == 1 and mp.decoded.emoji:
            tapbacks += 1
    assert len(cap.nodes) == 50 + 17  # attendees + the bot herd
    assert tapbacks > 0


def test_cli_replay_builds_session_from_args():
    """`meshtastic-mcp replay` resolves args into a ReplaySession without
    touching the network until start(): preset source, pacing, mdns opt-out.
    """
    import argparse

    from meshtastic_mcp.__main__ import _build_replay_session

    args = argparse.Namespace(
        source="conference-stress",
        host="127.0.0.1",
        port=0,
        rate=140.0,
        duration=None,
        speed=1.0,
        loop=True,
        nodes=30,
        days=1,
        seed=3,
        profile='{"bots": {"count": 2}}',
        fuzz=None,
        edition="DEFCON",
        firmware_version=None,
        announce_interval=0.0,
        stats_interval=2.5,
        dupe_every=17,
        node_delay=0.0,
        no_mdns=True,
        local_metrics_interval=300.0,
        status_interval=30.0,
        serial=None,
        serial_baud=38400,
        canned_messages="Hi|Bye",
    )
    sess = _build_replay_session(args)
    assert sess.params.rate == 140.0
    assert sess.params.loop is True
    assert sess.params.mdns is False  # --no-mdns
    assert sess.params.firmware_edition == "DEFCON"
    # Unset --firmware-version => the DEFCON replay reports the real event build.
    assert sess.params.firmware_version is None
    assert sess.params.stats_interval == 2.5
    assert sess.params.dupe_every == 17
    assert sess.params.local_metrics_interval == 300.0
    assert len(sess.capture.nodes) == 30 + 2  # --profile override beat the preset
    assert sess.state.ended is False


def test_mcp_replay_start_wires_dupe_every(monkeypatch):

    cap = sim.generate(nodes=2, days=1, seed=1, start=1_700_000_000)
    captured = None

    class Manager:
        def start(self, capture, params):
            nonlocal captured
            assert capture is cap
            captured = params
            return {"id": "test"}

    monkeypatch.setattr(
        "meshtastic_mcp.tools.replay._load_replay_capture", lambda *_args, **_kwargs: cap
    )
    monkeypatch.setattr("meshtastic_mcp.tools.replay.get_replay_manager", lambda: Manager())

    assert tools_replay.replay_start(dupe_every=23, mdns=False) == {"id": "test"}
    assert captured is not None
    assert captured.dupe_every == 23


# ── Local device metrics + local stats (connected node reports its own stats) ─
def test_local_metrics_emit_both_device_metrics_and_local_stats():
    """The connected/observer node must emit BOTH telemetry variants: DEVICE_METRICS
    (battery/voltage/uptime → app "Device Metrics", on `local_metrics_interval`) and
    LOCAL_STATS (packets rx/tx, online nodes → app "Local Stats", on the independent
    `stats_interval`). Both are TELEMETRY_APP (67) from OBSERVER_NUM, self-addressed;
    values track the live replay.
    """
    cap = sim.generate(nodes=20, days=1, seed=5, start=1_700_000_000)
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    sess = ReplaySession(
        "localmetrics",
        cap,
        ReplayParams(
            host="127.0.0.1",
            port=port,
            rate=100,
            node_delay=0,
            local_metrics_interval=0.5,
            stats_interval=0.5,
            mdns=False,
        ),
    )
    sess.start()
    try:
        deadline = time.time() + 5
        client = None
        while time.time() < deadline:
            try:
                client = socket.create_connection(("127.0.0.1", port), timeout=1)
                break
            except OSError:
                time.sleep(0.05)
        assert client is not None
        client.settimeout(10)
        _send_toradio(client, want_config_id=69420)
        _send_toradio(client, want_config_id=69421)

        def _have_both(seen):
            # The pre-node-DB LOCAL_STATS snapshot legitimately reports rx == 0;
            # keep reading until a later one shows the streamed feed arriving.
            ls = seen.get("local_stats")
            if "device_metrics" not in seen or ls is None:
                return False
            return ls.local_stats.num_packets_rx > 0

        seen: dict[str, object] = {}
        t0 = time.time()
        while time.time() - t0 < 5 and not _have_both(seen):
            fr = _read_frame(client)
            if fr.WhichOneof("payload_variant") != "packet":
                continue
            pkt = fr.packet
            if pkt.decoded.portnum != 67 or getattr(pkt, "from") != OBSERVER_NUM:
                continue
            assert pkt.to == OBSERVER_NUM  # local status, self-addressed — not mesh traffic
            tm = telemetry_pb2.Telemetry()
            tm.ParseFromString(pkt.decoded.payload)
            seen[tm.WhichOneof("variant")] = tm
        client.close()

        assert "device_metrics" in seen, "no DEVICE_METRICS from the observer"
        assert "local_stats" in seen, "no LOCAL_STATS from the observer"
        dm = seen["device_metrics"].device_metrics
        assert dm.uptime_seconds > 0 and dm.channel_utilization > 0
        ls = seen["local_stats"].local_stats
        assert ls.uptime_seconds > 0
        assert ls.num_online_nodes == len(cap.nodes) + 1  # mesh size + the observer itself
        assert ls.num_total_nodes == len(cap.nodes) + 1
        assert ls.num_packets_rx > 0  # observer received the streamed feed
        assert ls.num_packets_rx_bad == 0
        assert ls.num_tx_relay == 0
        assert ls.noise_floor < 0  # realistic RF noise floor
    finally:
        sess.stop()


def test_local_metrics_off_when_interval_zero():
    """`local_metrics_interval=0` disables the emitter (status reports None)."""
    from meshtastic_mcp.replay.engine import _status_dict

    cap = sim.generate(nodes=5, days=1, seed=1, start=1_700_000_000)
    sess = ReplaySession(
        "no-lm", cap, ReplayParams(host="127.0.0.1", port=0, local_metrics_interval=0)
    )
    assert _status_dict(sess)["local_metrics"] is None
    sess2 = ReplaySession(
        "lm", cap, ReplayParams(host="127.0.0.1", port=0, local_metrics_interval=300)
    )
    assert _status_dict(sess2)["local_metrics"] == {"interval_s": 300, "sent": 0}


# ── mDNS/Bonjour advertisement ──────────────────────────────────────────────
def test_mdns_argv_builders_match_firmware_service():
    """The advertisement must match what apps browse for: `_meshtastic._tcp`
    with `shortname`/`id` TXT records (the Apple app renders shortname_<id[-4:]>).
    """
    from meshtastic_mcp.replay import mdns

    txt = mdns.txt_records("RPLY", "!42524331")
    assert txt == {"shortname": "RPLY", "id": "!42524331"}
    argv = mdns.dnssd_argv("Meshtastic Replay x", 4403, txt)
    assert argv[:2] == ["dns-sd", "-R"]
    assert "_meshtastic._tcp" in argv and "4403" in argv
    assert "shortname=RPLY" in argv and "id=!42524331" in argv
    argv = mdns.avahi_argv("Meshtastic Replay x", 4403, txt)
    assert argv[0] == "avahi-publish-service"
    assert "_meshtastic._tcp" in argv and "4403" in argv and "id=!42524331" in argv


def test_mdns_no_backend_degrades_to_hint(monkeypatch):
    """A missing backend must degrade to an actionable hint, never a failure."""
    from meshtastic_mcp.replay import mdns

    monkeypatch.setattr(mdns.Advertiser, "_try_zeroconf", lambda self: False)
    monkeypatch.setattr(mdns.shutil, "which", lambda _cmd: None)
    adv = mdns.Advertiser("Replay a.b", 4403, mdns.txt_records("RPLY", "!42524331")).start()
    assert adv.instance == "Replay a-b"  # dots read as label separators
    assert adv.backend is None
    st = adv.status()
    assert st["advertised"] is False
    assert "zeroconf" in st["error"]  # the hint names an install path
    adv.stop()  # must be safe when nothing started


def test_session_mdns_gating_and_lifecycle(monkeypatch):
    """Auto mode skips loopback-only binds; explicit mdns=True advertises after
    bind (real port, firmware TXT identity) and withdraws on stop().
    """
    from meshtastic_mcp.replay import engine as _engine

    events: list[tuple[str, object]] = []

    class FakeAdvertiser:
        def __init__(self, instance, port, txt):
            self.instance, self.port, self.txt = instance, port, txt

        def start(self):
            events.append(("start", self))
            return self

        def stop(self):
            events.append(("stop", self))

        def status(self):
            return {"advertised": True, "backend": "fake"}

    monkeypatch.setattr(_engine._mdns, "Advertiser", FakeAdvertiser)
    cap = sim.generate(nodes=5, days=1, seed=1, start=1_700_000_000)

    # loopback bind + auto -> no advertisement
    sess = ReplaySession("no-ad", cap, ReplayParams(host="127.0.0.1", port=0, node_delay=0))
    sess.start()
    try:
        assert not events
    finally:
        sess.stop()

    # loopback bind + explicit mdns=True -> advertised with the bound port
    sess = ReplaySession("ad", cap, ReplayParams(host="127.0.0.1", port=0, node_delay=0, mdns=True))
    sess.start()
    try:
        assert events and events[0][0] == "start"
        adv = events[0][1]
        assert adv.port == sess.params.port and sess.params.port != 0  # post-bind port
        assert adv.txt == {"shortname": "RPLY", "id": "!42524331"}
        assert cap.label in adv.instance
        assert sess.state.id == "ad"
        from meshtastic_mcp.replay.engine import _status_dict

        assert _status_dict(sess)["mdns"] == {"advertised": True, "backend": "fake"}
    finally:
        sess.stop()
    assert events[-1][0] == "stop"


# ── Traceroute responder ──────────────────────────────────────────────────────


def test_build_traceroute_payload_encodes_route_and_snr():
    from meshtastic_mcp.replay import build

    route = [0xAAAA, 0xBBBB, 0xCCCC]
    snr_t = [40, -80, 10]
    snr_b = [30, -90, 5]
    pl = build.traceroute_payload(route, snr_towards=snr_t, snr_back=snr_b)
    rd = mesh_pb2.RouteDiscovery()
    rd.ParseFromString(pl)
    assert list(rd.route) == route
    assert list(rd.snr_towards) == snr_t
    assert list(rd.snr_back) == snr_b


def test_from_kind_builds_traceroute():
    from meshtastic_mcp.replay import build

    mp = build.from_kind(
        "traceroute",
        {"route": [0x1111, 0x2222], "snr_towards": [20, -40]},
        from_node=0x1111,
        to_node=0x2222,
    )
    assert mp.decoded.portnum == 70
    rd = mesh_pb2.RouteDiscovery()
    rd.ParseFromString(mp.decoded.payload)
    assert list(rd.route) == [0x1111, 0x2222]
    assert list(rd.snr_towards) == [20, -40]


def test_traceroute_responder_replies_to_client_request():
    """When the connected client sends a TRACEROUTE_APP request, the replay
    engine must synthesise a RouteDiscovery response addressed back to the
    requester.
    """
    from meshtastic.protobuf import portnums_pb2

    cap = sim.generate(nodes=20, days=1, seed=3, start=1_700_000_000)
    dest_num = cap.nodes[0].num

    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    sess = ReplaySession(
        "tr", cap, ReplayParams(host="127.0.0.1", port=port, rate=200, node_delay=0)
    )
    sess.start()
    try:
        deadline = time.time() + 5
        client = None
        while time.time() < deadline:
            try:
                client = socket.create_connection(("127.0.0.1", port), timeout=1)
                break
            except OSError:
                time.sleep(0.05)
        assert client is not None
        # create_connection leaves a 1s recv timeout, but the loops below run to
        # 3s deadlines and _read_frame() does a blocking recv(1); raise the socket
        # timeout above the longest wait so a brief stream pause can't trip a
        # premature socket.timeout before the loop's own deadline governs.
        client.settimeout(6)

        _send_toradio(client, want_config_id=69420)
        _send_toradio(client, want_config_id=69421)

        # drain the handshake (my_info + node_info + config phases)
        t0 = time.time()
        while time.time() - t0 < 3 and not sess.state.connected:
            _read_frame(client)

        # send a TRACEROUTE_APP request from the observer to dest_num
        req_mp = mesh_pb2.MeshPacket()
        req_mp.to = dest_num & 0xFFFFFFFF
        setattr(req_mp, "from", 0x42524331)  # OBSERVER_NUM
        req_mp.id = 0x1234ABCD
        req_mp.want_ack = True
        req_mp.decoded.portnum = portnums_pb2.PortNum.TRACEROUTE_APP
        rd_req = mesh_pb2.RouteDiscovery()
        req_mp.decoded.payload = rd_req.SerializeToString()
        _send_toradio(client, packet=req_mp)

        # look for the RouteDiscovery response within 3 seconds
        response = None
        t0 = time.time()
        while time.time() - t0 < 3 and response is None:
            fr = _read_frame(client)
            if fr.WhichOneof("payload_variant") != "packet":
                continue
            if fr.packet.decoded.portnum != portnums_pb2.PortNum.TRACEROUTE_APP:
                continue
            response = fr.packet
        client.close()

        assert response is not None, (
            "no RouteDiscovery response from the replay traceroute responder"
        )
        assert response.decoded.request_id == 0x1234ABCD
        assert getattr(response, "from") == dest_num & 0xFFFFFFFF  # responder = traced node
        rd_resp = mesh_pb2.RouteDiscovery()
        rd_resp.ParseFromString(response.decoded.payload)
        # Firmware RouteDiscovery semantics: route lists *intermediate* hops only
        # — the requester and destination are implied by the packet from/to and
        # must not appear (apps add the endpoints when rendering). SNR lists have
        # one entry per receiving hop including the endpoint: len(route) + 1.
        assert 0x42524331 not in rd_resp.route  # OBSERVER_NUM (requester)
        assert dest_num & 0xFFFFFFFF not in rd_resp.route
        assert len(rd_resp.snr_towards) == len(rd_resp.route) + 1
        assert len(rd_resp.snr_back) == len(rd_resp.route_back) + 1
        assert list(rd_resp.route_back) == list(reversed(rd_resp.route))
        # apps gate the "route back" rendering on a nonzero hop_start
        assert response.hop_start > 0
    finally:
        sess.stop()


if __name__ == "__main__":  # pragma: no cover
    pytest.main([__file__, "-v"])


def test_firmware_version_defaults_per_edition():
    """Event editions report their real build; others keep the placeholder; override wins."""
    from meshtastic_mcp.replay.engine import (
        DEFAULT_FIRMWARE_VERSION,
        EVENT_FIRMWARE_VERSIONS,
        firmware_version_for,
    )

    # DEFCON replay reports the real event build, so the app's event-info build
    # comparison behaves like a live event node instead of a placeholder.
    assert firmware_version_for("DEFCON", None) == EVENT_FIRMWARE_VERSIONS["DEFCON"]
    # Non-event editions keep the historical default.
    assert firmware_version_for("VANILLA", None) == DEFAULT_FIRMWARE_VERSION
    # An explicit override always wins, for any edition.
    assert firmware_version_for("DEFCON", "2.7.0.deadbee") == "2.7.0.deadbee"
    assert firmware_version_for("VANILLA", "2.9.9") == "2.9.9"


def test_new_client_preempts_an_idle_one():
    """A second connection takes over from the first, as firmware's APIServerPort does.

    Meshtastic-Apple holds a heartbeat-only socket open and sends want_config on a
    second one; served in turn, the second sat in the backlog and never got a reply.
    """
    cap = sim.generate(nodes=10, days=1, seed=9, start=1_700_000_000)
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    sess = ReplaySession(
        "preempt",
        cap,
        ReplayParams(host="127.0.0.1", port=port, rate=300, node_delay=0, loop=False),
    )
    sess.start()
    try:
        idle = socket.create_connection(("127.0.0.1", port), timeout=5)
        _send_toradio(idle, heartbeat=mesh_pb2.Heartbeat())
        deadline = time.time() + 3
        while time.time() < deadline and not sess.state.connected:
            time.sleep(0.05)
        active = socket.create_connection(("127.0.0.1", port), timeout=5)
        active.settimeout(5)
        _send_toradio(active, want_config_id=69420)
        kinds = set()
        t0 = time.time()
        while time.time() - t0 < 5 and "config_complete_id" not in kinds:
            kinds.add(_read_frame(active).WhichOneof("payload_variant"))
        assert "config_complete_id" in kinds
        idle.settimeout(5)
        while chunk := idle.recv(4096):  # drain anything sent before the close
            assert chunk
        assert sess.state.ended is False, "a preempted client must not end a non-loop session"
        active.close()
        idle.close()
    finally:
        sess.stop()


def test_a_preempted_connection_leaves_its_successor_connected():
    cap = sim.generate(nodes=5, days=1, seed=3, start=1_700_000_000)
    sess = ReplaySession("own", cap, ReplayParams(host="127.0.0.1", port=0))
    successor = object()

    def serve(_client, _cancel):
        sess._client = successor  # a newer connection took over while this one was busy
        sess.state.connected = True
        raise OSError("severed")

    sess._serve_client = serve  # type: ignore[method-assign]
    sess._run_client(socket.socket(), ("127.0.0.1", 1))
    assert sess._client is successor
    assert sess.state.connected is True


def test_preemption_cuts_short_a_slow_node_db_download():
    """A client paced by a long node_delay hands over at once, and its error stays its own."""
    cap = sim.generate(nodes=5, days=1, seed=3, start=1_700_000_000)
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    sess = ReplaySession(
        "slow-db", cap, ReplayParams(host="127.0.0.1", port=port, node_delay=30, hold=True)
    )
    sess.start()
    try:
        slow = socket.create_connection(("127.0.0.1", port), timeout=5)
        _send_toradio(slow, want_config_id=replay_engine.NONCE_DB)
        slow.settimeout(5)
        _read_frame(slow)  # the download has started and is now pacing
        t0 = time.time()
        fresh = socket.create_connection(("127.0.0.1", port), timeout=5)
        fresh.settimeout(5)
        _send_toradio(fresh, want_config_id=69420)
        kinds = set()
        while time.time() - t0 < 5 and "config_complete_id" not in kinds:
            kinds.add(_read_frame(fresh).WhichOneof("payload_variant"))
        assert "config_complete_id" in kinds
        assert time.time() - t0 < 5
        time.sleep(0.2)
        assert sess.state.connected is True
        assert sess.state.error is None
        fresh.close()
        slow.close()
    finally:
        sess.stop()


def test_an_empty_window_completes_its_pass():
    cap = sim.generate(nodes=5, days=1, seed=3, start=1_700_000_000)
    sess = ReplaySession("empty", cap, ReplayParams(host="127.0.0.1", port=0, hold=True))
    sess.window = []
    sess._stream(lambda fr: None, None)
    assert sess.state.pass_complete is True
    assert sess.state.ended is False


def test_injected_items_survive_a_dead_connection():
    cap = sim.generate(nodes=5, days=1, seed=3, start=1_700_000_000)
    sess = ReplaySession("requeue", cap, ReplayParams(host="127.0.0.1", port=0))

    def dead(fr):
        raise ConnectionError("closed")

    sess.inject_fromradio([mesh_pb2.FromRadio()])
    sess._inject_fromradio_loop(dead)
    sess.inject([mesh_pb2.MeshPacket()])
    sess._inject_loop(dead)
    assert sess._inject_fr_q.qsize() == 1
    assert sess._inject_q.qsize() == 1


def test_status_counts_injections_waiting_for_a_client():
    """With no app connected, accepted injections show as queued, not as zero."""
    from meshtastic_mcp.replay.engine import _status_dict

    cap = sim.generate(nodes=5, days=1, seed=3, start=1_700_000_000)
    sess = ReplaySession("no-client", cap, ReplayParams(host="127.0.0.1", port=0))
    sess.inject([mesh_pb2.MeshPacket(), mesh_pb2.MeshPacket()])
    sess.inject_fromradio([mesh_pb2.FromRadio()])
    st = _status_dict(sess)
    assert st["injected"] == 0
    assert st["inject_queued"] == 3


def test_local_telemetry_comes_from_the_sessions_own_node():
    """A session with its own observer_num must not send telemetry as the default node.

    Sent from the default number, an app saw a second, phantom "Meshtastic 4331" node.
    """
    cap = sim.generate(nodes=5, days=1, seed=3, start=1_700_000_000)
    custom = 0x1234ABCD
    sess = ReplaySession(
        "own-num", cap, ReplayParams(host="127.0.0.1", port=0, observer_num=custom)
    )
    fr = sess._local_telemetry_fr(telemetry_pb2.Telemetry())
    assert getattr(fr.packet, "from") == custom
    assert fr.packet.to == custom


def test_clock_anchor_gives_sessions_identical_node_db_times():
    """Two sessions sharing an anchor send the same last_heard per node, whenever each runs."""
    cap = sim.generate(nodes=8, days=1, seed=5, start=1_700_000_000)
    anchor = 1_800_000_000

    def node_db(params: ReplayParams) -> dict[int, int]:
        sess = ReplaySession("anchored", cap, params)
        frames: list[mesh_pb2.FromRadio] = []
        sess._send_node_db(frames.append)
        return {
            f.node_info.num: f.node_info.last_heard
            for f in frames
            if f.WhichOneof("payload_variant") == "node_info"
            and f.node_info.num != params.observer_num
        }

    first = node_db(ReplayParams(port=0, node_delay=0, clock_anchor=anchor))
    time.sleep(1.1)
    second = node_db(ReplayParams(port=0, node_delay=0, clock_anchor=anchor))
    assert first == second
    # The window's last packet lands on the anchor, and its sender may be outside the node DB.
    window = cap.window(None, None)
    newest_db_rx = max(
        rxt
        for rxt, raw, _ in window
        if getattr(mesh_pb2.MeshPacket.FromString(raw), "from") in first
    )
    assert max(first.values()) == anchor - (window[-1][0] - newest_db_rx)
    assert len(set(first.values())) > 1  # capture spacing kept, not one shared instant

    unanchored = node_db(ReplayParams(port=0, node_delay=0))
    assert len(set(unanchored.values())) == 1


def test_clock_anchor_moves_the_last_packet_to_the_anchor():
    cap = sim.generate(nodes=5, days=1, seed=6, start=1_700_000_000)
    window = cap.window(None, None)
    shift, last = replay_engine._anchored_clock(window, window, 1_800_000_000)
    assert shift is not None
    assert window[-1][0] + shift == 1_800_000_000
    assert max(last.values()) == window[-1][0]
    assert replay_engine._anchored_clock(window, window, None) == (None, {})


def test_clock_anchor_keeps_last_heard_for_nodes_quiet_in_a_short_window():
    """Streaming only the last hour must not stamp every quiet node with one shared time."""
    cap = sim.generate(nodes=30, days=1, seed=8, start=1_700_000_000)
    end = cap.span[1]
    sess = ReplaySession(
        "short",
        cap,
        ReplayParams(port=0, node_delay=0, start=end - 3600, clock_anchor=1_800_000_000),
    )
    frames: list[mesh_pb2.FromRadio] = []
    sess._send_node_db(frames.append)
    heard = [
        f.node_info.last_heard
        for f in frames
        if f.WhichOneof("payload_variant") == "node_info"
        and f.node_info.num != sess.params.observer_num
    ]
    assert len(set(heard)) > len(heard) // 2


def test_heartbeat_gets_a_queue_status_reply():
    """Firmware answers a heartbeat with queueStatus; Meshtastic-Apple drops a link that doesn't."""
    cap = sim.generate(nodes=3, days=1, seed=9, start=1_700_000_000)
    sess = ReplaySession(
        "hb", cap, ReplayParams(host="127.0.0.1", port=0, local_metrics_interval=0)
    )
    sess.start()
    try:
        client = socket.create_connection(("127.0.0.1", sess.params.port), timeout=5)
        _send_toradio(client, heartbeat=mesh_pb2.Heartbeat())
        fr = _read_frame(client)
        assert fr.WhichOneof("payload_variant") == "queueStatus"
        client.close()
    finally:
        sess.stop()


def test_hold_serves_a_client_that_reconnects_after_hanging_up():
    """A held session plays the window once per connection and outlives a hang-up."""
    cap = sim.generate(nodes=4, days=1, seed=10, start=1_700_000_000)
    end = cap.span[1]
    params = ReplayParams(
        host="127.0.0.1",
        port=0,
        rate=2000,
        node_delay=0,
        start=end - 3600,
        hold=True,
        local_metrics_interval=0,
        stats_interval=0,
    )
    sess = ReplaySession("hold", cap, params)
    sess.start()
    try:
        for _ in range(2):
            client = socket.create_connection(("127.0.0.1", sess.params.port), timeout=5)
            _send_toradio(client, want_config_id=replay_engine.NONCE_DB)
            deadline = time.time() + 5
            while not sess.state.pass_complete and time.time() < deadline:
                time.sleep(0.05)
            assert sess.state.pass_complete
            client.close()
            deadline = time.time() + 5
            while sess.state.connected and time.time() < deadline:
                time.sleep(0.05)
            time.sleep(1.5)  # past the listener's 1 s accept timeout, where it checks for a hang-up
            assert not sess.state.ended
        assert sess.state.packets_sent >= 2 * sess.state.packets_total
    finally:
        sess.stop()


def test_path_relays_skip_offline_and_off_corridor_nodes():
    """Traceroute relays must be on the mesh at `t` and near the endpoint line."""
    import random

    def node(num, lat, lon, join=0, leave=10_000):
        return {
            "num": num,
            "lat_i": int(lat * 1e7),
            "lon_i": int(lon * 1e7),
            "join_t": join,
            "leave_t": leave,
        }

    na, nb = node(1, 47.0, -122.0), node(2, 47.0, -121.0)
    on_line = node(3, 47.0, -121.5)
    offline = node(4, 47.0, -121.25, join=6_000)  # joins after the traceroute
    far = node(5, 48.0, -121.75)  # between the endpoints, but ~110 km off the line
    meta = [na, nb, on_line, offline, far]

    relays = sim._path_relays(random.Random(1), na, nb, meta, 4, [], 5_000)
    assert [r["num"] for r in relays] == [3]
    assert 4 in [r["num"] for r in sim._path_relays(random.Random(1), na, nb, meta, 4, [], 7_000)]


def test_from_mtcap_reads_a_client_frame_log(tmp_path):
    """A client's log of FromRadio frames (a `*.mtcap`) is a capture."""
    import struct

    from meshtastic.protobuf import mesh_pb2, portnums_pb2

    from meshtastic_mcp.replay import capture as cap_mod

    def record(ms: int, fr: mesh_pb2.FromRadio) -> bytes:
        raw = fr.SerializeToString()
        return struct.pack("<IH", ms, len(raw)) + raw

    start = 1_797_000_000
    body = b""
    fr = mesh_pb2.FromRadio()
    fr.my_info.my_node_num = 0x42524331
    body += record(10, fr)
    for num, long_name, short_name in (
        (0xA1B2C3D4, "Base Camp", "BASE"),
        (0x0BADCAFE, "Fox", "FOX"),
    ):
        fr = mesh_pb2.FromRadio()
        fr.node_info.num = num
        fr.node_info.user.id = f"!{num:08x}"
        fr.node_info.user.long_name = long_name
        fr.node_info.user.short_name = short_name
        fr.node_info.position.latitude_i = 340000000
        fr.node_info.position.longitude_i = -1070000000
        body += record(20, fr)
    for index, name, role in ((0, "", 1), (1, "Hax", 2), (2, "", 0)):
        fr = mesh_pb2.FromRadio()
        fr.channel.index = index
        fr.channel.role = role
        fr.channel.settings.name = name
        body += record(30, fr)
    for ms, channel, text, rx_time in (
        (5000, 1, "second", 0),
        (2000, 0, "first", 0),
        (9000, 0, "stamped", start + 60),
    ):
        fr = mesh_pb2.FromRadio()
        setattr(fr.packet, "from", 0xA1B2C3D4)
        fr.packet.to = 0xFFFFFFFF
        fr.packet.channel = channel
        fr.packet.rx_time = rx_time
        fr.packet.decoded.portnum = portnums_pb2.PortNum.TEXT_MESSAGE_APP
        fr.packet.decoded.payload = text.encode()
        body += record(ms, fr)
    body += struct.pack("<IH", 9999, 3) + b"\xff\xff\xff"  # a frame that does not parse
    body += struct.pack("<IH", 10000, 500) + b"cut short"  # the card came out here

    path = tmp_path / "walk.mtcap"
    path.write_bytes(cap_mod.MTCAP_MAGIC + struct.pack("<II", start, 0) + body)
    cap = cap_mod.from_mtcap(path)

    assert cap.label == "walk"
    assert sorted(n.num for n in cap.nodes) == [0x0BADCAFE, 0xA1B2C3D4]
    assert next(n for n in cap.nodes if n.num == 0x0BADCAFE).short_name == "FOX"
    assert cap.nodes[0].lat_i == 340000000
    assert cap.channels == ["LongFast", "Hax"]
    texts = []
    for t, raw, channel in cap.packets:
        mp = mesh_pb2.MeshPacket()
        mp.ParseFromString(raw)
        texts.append((t - start, mp.decoded.payload.decode(), channel))
    assert texts == [(2, "first", "LongFast"), (5, "second", "Hax"), (60, "stamped", "LongFast")]

    with pytest.raises(ValueError):
        bad = tmp_path / "bad.mtcap"
        bad.write_bytes(b"not a capture at all")
        cap_mod.from_mtcap(bad)


def _mtcap(tmp_path, frames, name: str = "f.mtcap"):
    import struct

    from meshtastic_mcp.replay import capture as cap_mod

    body = b""
    for fr in frames:
        raw = fr.SerializeToString()
        body += struct.pack("<IH", 0, len(raw)) + raw
    path = tmp_path / name
    path.write_bytes(cap_mod.MTCAP_MAGIC + struct.pack("<II", 1_797_000_000, 0) + body)
    return path


def _mtcap_node(num: int, *, last_heard: int = 0, **user):
    from meshtastic.protobuf import mesh_pb2

    fr = mesh_pb2.FromRadio()
    fr.node_info.num = num
    fr.node_info.last_heard = last_heard
    fr.node_info.user.id = f"!{num:08x}"
    for k, v in user.items():
        setattr(fr.node_info.user, k, v)
    return fr


def test_from_mtcap_keeps_a_node_with_enum_values_it_does_not_know(tmp_path):
    """A newer firmware's hw_model or role reads as unknown; it does not stop the load."""
    from meshtastic_mcp.replay import capture as cap_mod

    path = _mtcap(
        tmp_path,
        [
            _mtcap_node(1, hw_model=2_147_483_647, role=99, long_name="Future"),
            _mtcap_node(2, hw_model=9, long_name="Known"),
        ],
    )
    cap = cap_mod.from_mtcap(path)
    future = next(n for n in cap.nodes if n.num == 1)
    assert (future.hw_model, future.role, future.long_name) == (None, None, "Future")
    assert next(n for n in cap.nodes if n.num == 2).hw_model is not None


def test_from_mtcap_keeps_the_manual_verification_with_the_key(tmp_path):
    from meshtastic_mcp.replay import capture as cap_mod

    fr = _mtcap_node(7, public_key=bytes(range(32)))
    fr.node_info.is_key_manually_verified = True
    (node,) = cap_mod.from_mtcap(_mtcap(tmp_path, [fr])).nodes
    assert node.public_key == bytes(range(32))
    assert node.key_verified is True
    assert cap_mod.node_to_nodeinfo(node, last_heard=0).is_key_manually_verified is True


def test_from_mtcap_keeps_two_unnamed_channels_apart(tmp_path):
    """Two unnamed slots both read "LongFast"; merged, slot 0's packets would go out on 1."""
    from meshtastic.protobuf import mesh_pb2, portnums_pb2

    from meshtastic_mcp.replay import capture as cap_mod
    from meshtastic_mcp.replay import engine as eng

    frames = []
    for index, role in ((0, 1), (1, 2)):
        fr = mesh_pb2.FromRadio()
        fr.channel.index = index
        fr.channel.role = role
        frames.append(fr)
    for channel in (0, 1):
        fr = mesh_pb2.FromRadio()
        setattr(fr.packet, "from", 5)
        fr.packet.to = 0xFFFFFFFF
        fr.packet.channel = channel
        fr.packet.rx_time = 1_797_000_000 + channel
        fr.packet.decoded.portnum = portnums_pb2.PortNum.TEXT_MESSAGE_APP
        fr.packet.decoded.payload = b"x"
        frames.append(fr)
    cap = cap_mod.from_mtcap(_mtcap(tmp_path, frames))
    assert cap.channels == ["LongFast", "LongFast-1"]
    sess = eng.ReplaySession("dup", cap, eng.ReplayParams())
    assert [sess._slot(ch) for _, _, ch in cap.packets] == [0, 1]


def test_from_mtcap_limit_nodes_keeps_the_most_recently_heard(tmp_path):
    from meshtastic_mcp.replay import capture as cap_mod

    path = _mtcap(
        tmp_path,
        [_mtcap_node(n, last_heard=1_797_000_000 + heard) for n, heard in ((1, 5), (2, 9), (3, 1))],
    )
    assert [n.num for n in cap_mod.from_mtcap(path, limit_nodes=2).nodes] == [2, 1]
    assert len(cap_mod.from_mtcap(path).nodes) == 3  # 0: all of them


def test_replay_start_loader_honours_kind_and_limit_nodes_for_mtcap(tmp_path):
    """An explicit kind wins over the suffix, and limit_nodes reaches an .mtcap source."""
    from meshtastic_mcp.tools import replay as tool

    path = _mtcap(tmp_path, [_mtcap_node(n, last_heard=n) for n in (1, 2, 3)], "walk.jsonl")
    kw: dict = {"sim_nodes": 0, "sim_days": 0, "sim_seed": 0, "sim_start": None}
    cap = tool._load_replay_capture(str(path), kind="mtcap", limit_nodes=1, **kw)
    assert [n.num for n in cap.nodes] == [3]
    cap = tool._load_replay_capture(str(path), kind="mtcap", limit_nodes=0, **kw)
    assert len(cap.nodes) == 3


def test_node_on_the_equator_or_meridian_keeps_its_position():
    from meshtastic_mcp.replay import capture as cap_mod

    ni = cap_mod.node_to_nodeinfo(
        cap_mod.NodeRow(1, "!00000001", lat_i=0, lon_i=10_000_000), last_heard=0
    )
    assert ni.HasField("position")
    assert (ni.position.latitude_i, ni.position.longitude_i) == (0, 10_000_000)
    assert not cap_mod.node_to_nodeinfo(cap_mod.NodeRow(2, "!00000002"), last_heard=0).HasField(
        "position"
    )


class _ScriptedConn:
    """A connection whose reads are fed by the test and whose sends a hook may fail."""

    def __init__(self, on_send: Callable[[bytes], None]) -> None:
        self._on_send = on_send
        self._buf = bytearray()
        self._eof = False
        self._cv = threading.Condition()

    def feed(self, **fields: object) -> None:
        with self._cv:
            self._buf += replay_engine._frame(mesh_pb2.ToRadio(**fields).SerializeToString())
            self._cv.notify_all()

    def end(self) -> None:
        with self._cv:
            self._eof = True
            self._cv.notify_all()

    def recv(self, n: int) -> bytes:
        with self._cv:
            self._cv.wait_for(lambda: self._buf or self._eof, timeout=10)
            out = bytes(self._buf[:n])
            del self._buf[:n]
            return out

    def sendall(self, data: bytes) -> None:
        self._on_send(data)

    def shutdown(self, _how: int) -> None:
        self.end()

    def close(self) -> None:
        self.end()


def _disconnect_error_after_injected_send_fails(after_failure: Callable[[bytes], None]) -> object:
    """Serve a fake client whose injected packet's send times out, answer one heartbeat
    through `after_failure`, then close; return the reported disconnect error."""
    cap = sim.generate(nodes=5, days=1, seed=3, start=1_700_000_000)
    sess = ReplaySession("send-error", cap, ReplayParams(local_metrics_interval=0))
    failed = threading.Event()
    answered = threading.Event()

    def on_send(data: bytes) -> None:
        if b"INJECT-MARK" in data:
            failed.set()
            raise TimeoutError("injected send timed out")
        if failed.is_set():
            answered.set()
            after_failure(data)

    conn = _ScriptedConn(on_send)
    drops: list[object] = []
    log_event = sess._log_event

    def spy(kind: str, **fields: object) -> None:
        if kind == "client_disconnected":
            drops.append(fields.get("error"))
        log_event(kind, **fields)

    sess._log_event = spy  # type: ignore[method-assign]
    mp = mesh_pb2.MeshPacket(to=0xFFFFFFFF)
    setattr(mp, "from", 0x1234)
    mp.decoded.portnum = portnums_pb2.PortNum.TEXT_MESSAGE_APP
    mp.decoded.payload = b"INJECT-MARK"
    sess.inject([mp])
    t = threading.Thread(target=sess._run_client, args=(conn, "fake"), daemon=True)
    t.start()
    try:
        conn.feed(want_config_id=replay_engine.NONCE_NODELESS)
        assert failed.wait(10), "the injected packet was never sent"
        conn.feed(heartbeat=mesh_pb2.Heartbeat(nonce=2))
        assert answered.wait(10), "the heartbeat was never answered"
        conn.end()
        t.join(10)
        assert drops, "no client_disconnected event"
        return drops[0]
    finally:
        sess.stop()


def test_a_send_that_recovers_clears_the_disconnect_reason():
    """An injector's timed-out send followed by a send that goes through is not why a
    later clean close happened."""
    assert _disconnect_error_after_injected_send_fails(lambda _data: None) is None


def test_a_dead_link_reports_the_first_failed_send_not_a_later_one():
    def reader_send_fails(_data: bytes) -> None:
        raise BrokenPipeError("reader send failed")

    error = _disconnect_error_after_injected_send_fails(reader_send_fails)
    assert error == "injected send timed out"
