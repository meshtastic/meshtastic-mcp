# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""The host-side MeshMap recorder (`meshtastic_mcp.meshmap_record`).

A node running firmware with RxReport support sends one `FromRadio.rx_report` per packet copy
its radio hears, and every overheard traceroute as a `MeshPacket`, to a client that subscribes.
The recorder turns that stream into the rows meshtasticd's MeshMapModule writes, so every
`meshmap_*` analysis reads it. These tests feed it synthetic `FromRadio` messages and check
the rows against MeshMapModule's rules: frame fields and their NULLs, the LoRa header taken
out of `size`, the uptime-to-wall-clock mapping, route padding, and how payload packets pair
with the report of the copy they came from. A regression in any of them makes a recorded
database disagree with one meshtasticd wrote, and the analyses then misread it: wrong airtime,
copies counted twice or not at all, routes attached to the wrong copy.

All node numbers and coordinates are synthetic.
"""

from __future__ import annotations

import contextlib
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from meshtastic.protobuf import config_pb2, localonly_pb2, mesh_pb2, telemetry_pb2

from meshtastic_mcp import meshmap
from meshtastic_mcp import meshmap_record as rec

SCHEMA_DIR = Path(__file__).parent / "data" / "meshmap"

US = 0x0A0A0A01
A = 0x0A0A0A02
B = 0x0A0A0A03
R1 = 0x0A0A0A04
BCAST = 0xFFFFFFFF
LORA = 1
MQTT = 5
T0 = 1_800_000_000_000  # host wall clock, ms
UP0 = 50_000  # the node's uptime at T0, ms


def report(
    sender: int,
    pid: int,
    *,
    to: int = BCAST,
    uptime: int = UP0,
    transport: int = LORA,
    size: int = 40,
    portnum: int = 0,
    decode_state: int = rec.DECODED,
    repeat: bool = False,
    hop_start: int = 3,
    hop_limit: int = 3,
    rssi: int | None = -90,
    request_id: int = 0,
    **kw,
) -> mesh_pb2.FromRadio:
    if rssi is not None:
        kw["rx_rssi"] = rssi
    r = mesh_pb2.RxReport(
        to=to,
        id=pid,
        rx_uptime_ms=uptime,
        rx_snr=kw.pop("snr", 6.25),
        hop_start=hop_start,
        hop_limit=hop_limit,
        transport_mechanism=transport,
        size=size,
        portnum=portnum,
        decode_state=decode_state,
        repeat=repeat,
        request_id=request_id,
        **kw,
    )
    setattr(r, "from", sender)
    return mesh_pb2.FromRadio(rx_report=r)


def packet(
    sender: int, pid: int, portnum: int, payload: bytes, *, to: int = BCAST, request_id: int = 0
) -> mesh_pb2.FromRadio:
    p = mesh_pb2.MeshPacket(to=to, id=pid)
    setattr(p, "from", sender)
    p.decoded.portnum = portnum
    p.decoded.payload = payload
    p.decoded.request_id = request_id
    return mesh_pb2.FromRadio(packet=p)


def route(route=(), snr=(), back=(), snr_back=()) -> bytes:
    return mesh_pb2.RouteDiscovery(
        route=list(route), snr_towards=list(snr), route_back=list(back), snr_back=list(snr_back)
    ).SerializeToString()


@pytest.fixture
def writer(tmp_path):
    w = rec.MeshMapWriter(tmp_path / "rec.db")
    yield w
    w.conn.close()


@pytest.fixture
def recorder(writer):
    return rec.ReportRecorder(writer, our_nodenum=US)


def feed(recorder, *msgs, host_ms: float | None = None, now: float = 0.0) -> None:
    """Hand messages to the recorder; a report reaches the host when the node stamped it,
    unless `host_ms` says otherwise."""
    for m in msgs:
        at = host_ms
        if at is None:
            at = T0 + (m.rx_report.rx_uptime_ms - UP0) if m.HasField("rx_report") else T0
        recorder.handle(m, at, now)


def rows(writer, sql: str) -> list[tuple]:
    writer.commit()
    return writer.conn.execute(sql).fetchall()


# ---------- schema -----------------------------------------------------------


def _schema(conn) -> list[tuple]:
    return conn.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"
    ).fetchall()


def _reference_schema() -> sqlite3.Connection:
    ref = sqlite3.connect(":memory:")
    ref.executescript((SCHEMA_DIR / "schema_v1.sql").read_text())
    return ref


def test_a_new_database_has_meshtasticds_schema_v1(tmp_path, writer) -> None:
    """Guards the schema copy: the recorder's DDL must build exactly the tables and indexes of
    meshtasticd's schema v1 (the fixture copy), with user_version 1, or `open_db` and the
    analyses reject or misread a recorded file."""
    assert _schema(writer.conn) == _schema(_reference_schema())
    assert writer.conn.execute("PRAGMA user_version").fetchone()[0] == 1


def test_an_older_v1_file_is_appended_as_it_is(tmp_path) -> None:
    """Guards appending to a recording made before fei_hz, the RSSI samples and noise joined
    v1: rows are inserted by column name, so the file takes new rows without gaining or
    needing those columns, and keeps the ones it had."""
    path = tmp_path / "old.db"
    conn = _reference_schema()
    for table in ("rx_frame", "rx_corrupt"):
        for column in ("fei_hz", "rssi_n", "rssi_min", "rssi_max", "rssi_mean"):
            conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
    conn.execute("DROP TABLE noise")
    conn.execute("PRAGMA user_version=1")
    conn.execute("VACUUM INTO ?", (str(path),))
    conn.close()
    for seq in (1, 2):
        w = rec.MeshMapWriter(path)
        w.write_frame(report(A, seq).rx_report, T0 + seq)
        w.close()
    w = rec.MeshMapWriter(path)
    assert rows(w, "SELECT sender, packet_id FROM rx_frame ORDER BY rx_time_ms") == [
        (A, 1),
        (A, 2),
    ]
    assert "fei_hz" not in {r[1] for r in w.conn.execute("PRAGMA table_info(rx_frame)")}
    w.close()


def test_an_existing_v1_database_is_appended_and_another_file_is_refused(tmp_path) -> None:
    """Guards against overwriting: a recorded file reopens and keeps its rows; a file that is
    not meshmap v1 (another database, or a pre-release v2 or v3, even one with every v1 column)
    raises instead of having tables added to it."""
    path = tmp_path / "rec.db"
    w = rec.MeshMapWriter(path)
    w.write_frame(report(A, 1).rx_report, T0)
    w.close()
    w = rec.MeshMapWriter(path)
    assert rows(w, "SELECT count(*) FROM rx_frame") == [(1,)]
    w.close()

    other = tmp_path / "other.db"
    conn = sqlite3.connect(other)
    conn.execute("CREATE TABLE t(x)")
    conn.commit()
    conn.close()
    with pytest.raises(rec.RecordError, match="not an empty file"):
        rec.MeshMapWriter(other)

    for version in (2, 3):
        pre_release = tmp_path / f"pre{version}.db"
        conn = _reference_schema()
        conn.execute(f"PRAGMA user_version={version}")
        conn.execute("VACUUM INTO ?", (str(pre_release),))
        conn.close()
        with pytest.raises(rec.RecordError, match="not an empty file"):
            rec.MeshMapWriter(pre_release)


# ---------- rx_frame ---------------------------------------------------------

FRAME_COLS = (
    "rx_time_ms, sender, destination, packet_id, channel_hash, hop_start, hop_limit, relay_byte,"
    " next_hop_byte, want_ack, via_mqtt, transport, snr, rssi, size, airtime_ms, cr, portnum,"
    " our_action, decoded, payload"
)


def test_a_lora_copy_is_stored_as_meshmapmodule_stores_it(recorder, writer) -> None:
    """Guards the field mapping: the LoRa header comes out of `size` (the analyses add it back
    for airtime), the channel hash, hops, relay/next-hop bytes, SNR, RSSI, airtime and coding
    rate are kept, and `portnum` is set because the copy decoded."""
    feed(
        recorder,
        report(
            A,
            7,
            size=56,
            channel=8,
            hop_start=5,
            hop_limit=3,
            relay_node=0x04,
            next_hop=0x09,
            want_ack=True,
            airtime_ms=420,
            coding_rate=5,
            portnum=1,
        ),
    )
    assert rows(writer, f"SELECT {FRAME_COLS} FROM rx_frame") == [
        (T0, A, BCAST, 7, 8, 5, 3, 0x04, 0x09, 1, 0, LORA, 6.25, -90, 40, 420, 5, 1, 0, 1, None)
    ]
    assert rows(writer, "SELECT nodenum, first_heard, last_heard FROM node") == [
        (A, T0 // 1000, T0 // 1000)
    ]


def test_unset_fields_are_null_as_meshmapmodule_leaves_them(recorder, writer) -> None:
    """Guards the NULL rules: a copy that arrived decoded (MQTT) has no channel hash, size 0
    and no SNR/RSSI; a pre-2.3 sender (hop_start 0) has no hop or relay fields; a failed decode
    has no portnum; absent RSSI, airtime and coding rate are NULL, not 0."""
    feed(
        recorder,
        report(A, 1, transport=MQTT, size=0, via_mqtt=True, portnum=1),
        report(B, 2, hop_start=0, hop_limit=0, rssi=None, decode_state=2, portnum=1, channel=8),
    )
    got = rows(
        writer,
        "SELECT sender, channel_hash, hop_start, hop_limit, relay_byte, next_hop_byte, via_mqtt,"
        " snr, rssi, size, airtime_ms, cr, portnum, decoded FROM rx_frame ORDER BY sender",
    )
    assert got == [
        (A, None, 3, 3, 0, 0, 1, None, None, 0, None, None, 1, 1),
        (B, 8, None, None, None, None, 0, 6.25, None, 24, None, None, None, 2),
    ]


def test_rssi_is_null_only_when_the_node_gave_none(recorder, writer) -> None:
    """Guards RSSI presence: `rx_rssi` is optional, so 0 dBm (a strong close signal, and SX127x
    can read above it) is stored as 0, and only an absent RSSI is NULL. Testing the value
    instead of presence turns real 0 dBm readings into missing ones."""
    feed(recorder, report(A, 1, rssi=0), report(B, 2, rssi=None))
    assert rows(writer, "SELECT sender, rssi FROM rx_frame ORDER BY sender") == [(A, 0), (B, None)]


# ---------- losses and the subscription answer ----------------------------------


def test_seq_gaps_count_the_reports_the_node_overwrote(recorder) -> None:
    """Guards `reports_lost`: the node numbers every report, so the gap between two seqs is the
    reports this host fell behind on. A smaller seq is a reboot, not a loss; seq 0 is firmware
    without numbering and must neither count nor break the next gap; a reconnect starts over
    because the new subscription begins at the node's newest report."""
    feed(recorder, report(A, 1, seq=10), report(A, 2, seq=11), report(A, 3, seq=15))
    assert recorder.counters.reports_lost == 3
    feed(recorder, report(A, 4, seq=2), report(A, 5, seq=0), report(A, 6, seq=4))
    assert recorder.counters.reports_lost == 4
    recorder.reset(US)
    feed(recorder, report(A, 7, seq=900))
    assert recorder.counters.reports_lost == 4


def test_the_nodes_answer_to_the_subscription_is_kept_until_reconnect(recorder) -> None:
    """Guards `subscribed`: the node answers each subscription with what it put in effect, all
    off when it refused. Without it a refused recorder looks like a quiet mesh. A reconnect
    clears the answer, since the node forgot the old subscription."""
    assert recorder.subscribed is None
    answer = mesh_pb2.FromRadio()
    answer.rx_report_subscription.rx_reports = True
    feed(recorder, answer)
    assert recorder.subscribed == {"rx_reports": True, "overheard_traceroutes": False}
    feed(recorder, mesh_pb2.FromRadio(rx_report_subscription=mesh_pb2.RxReportSubscription()))
    assert recorder.subscribed == {"rx_reports": False, "overheard_traceroutes": False}
    recorder.reset(US)
    assert recorder.subscribed is None


# ---------- clock ------------------------------------------------------------


def test_uptime_maps_to_wall_clock_through_the_fastest_delivery() -> None:
    """Guards the time base: a slow delivery must not shift times later, the offset follows
    a faster one at once, rises no faster than the drift allowance, and starts over when the
    uptime goes backwards (a reboot)."""
    c = rec.DeviceClock()
    assert c.to_wall_ms(1000, T0 + 50) == T0 + 50
    assert c.to_wall_ms(2000, T0 + 1500) == T0 + 1050  # 450 ms late: keeps the old offset
    assert c.to_wall_ms(3000, T0 + 2010) == T0 + 2010  # 40 ms faster: adopted
    # 10 s on, every delivery 200 ms later than before: at most 1e-4 of 10 s (1 ms) of it
    assert c.to_wall_ms(13_000, T0 + 12_210) == T0 + 12_011
    assert c.to_wall_ms(500, T0 + 13_000) == T0 + 13_000  # rebooted


def test_a_report_time_comes_from_its_uptime_not_its_processing(recorder, writer) -> None:
    """Guards per-copy times: two copies 300 ms apart on the node keep that spacing even when
    the host handles them together."""
    feed(recorder, report(A, 1, uptime=UP0), host_ms=T0)
    feed(recorder, report(A, 1, uptime=UP0 + 300, repeat=True), host_ms=T0 + 900)
    assert rows(writer, "SELECT rx_time_ms FROM rx_frame ORDER BY rowid") == [(T0,), (T0 + 300,)]


# ---------- overheard traceroutes ----------------------------------------------


def test_an_overheard_traceroute_pairs_with_its_own_report(recorder, writer) -> None:
    """Guards traceroute capture: the node sends an overheard traceroute just before its
    report, and each copy carries its own route. Each copy's route rows must take that copy's
    time, with the hops a relay took without adding itself padded as unknown (NULL), as
    MeshMapModule's padUnknownHops does."""
    payload1 = route([R1], [24])
    payload2 = route([R1, B], [24, 16])
    feed(
        recorder,
        packet(A, 9, rec.TRACEROUTE_APP, payload1, to=B),
        report(A, 9, to=B, portnum=rec.TRACEROUTE_APP, hop_start=5, hop_limit=2, uptime=UP0),
        packet(A, 9, rec.TRACEROUTE_APP, payload2, to=B),
        report(
            A, 9, to=B, portnum=rec.TRACEROUTE_APP, uptime=UP0 + 700, repeat=True, hop_start=5,
            hop_limit=3,
        ),
    )  # fmt: skip
    assert rows(
        writer,
        "SELECT rx_time_ms, direction, idx, nodenum, snr_q4 FROM route_hop"
        " ORDER BY rx_time_ms, direction, idx",
    ) == [
        (T0, 0, 0, R1, 24),
        (T0, 0, 1, None, None),
        (T0, 0, 2, None, None),
        (T0 + 700, 0, 0, R1, 24),
        (T0 + 700, 0, 1, B, 16),
    ]
    assert rows(writer, "SELECT rx_time_ms, payload FROM remote_report ORDER BY rx_time_ms") == [
        (T0, payload1),
        (T0 + 700, payload2),
    ]
    assert recorder.counters.traceroutes == 2


def test_a_traceroute_reply_writes_both_directions_ending_at_the_right_nodes(
    recorder, writer
) -> None:
    """Guards writeRoute's endpoints: a reply's forward route ends at the reply's sender (the
    original destination) and its return route at the reply's destination, each endpoint
    row present only when the SNR list is one longer than the route."""
    payload = route([R1], [20, 12], [R1], [8, 4])
    feed(
        recorder,
        packet(B, 11, rec.TRACEROUTE_APP, payload, to=A, request_id=9),
        report(B, 11, to=A, portnum=rec.TRACEROUTE_APP, request_id=9, hop_start=0, hop_limit=0),
    )
    assert rows(
        writer, "SELECT direction, idx, nodenum, snr_q4 FROM route_hop ORDER BY direction, idx"
    ) == [(0, 0, R1, 20), (0, 1, B, 12), (1, 0, R1, 8), (1, 1, A, 4)]


def test_a_traceroute_report_or_packet_without_its_partner_writes_no_route(
    recorder, writer
) -> None:
    """Guards pairing: a report whose traceroute the node dropped must not borrow a later
    packet, and a packet whose report never came expires as unpaired instead of attaching to
    the next copy's report."""
    feed(recorder, report(A, 9, to=B, portnum=rec.TRACEROUTE_APP), now=0.0)
    feed(recorder, packet(A, 9, rec.TRACEROUTE_APP, route([R1], [8]), to=B), now=1.0)
    feed(recorder, report(B, 1), now=1.0 + rec.PAIR_TIMEOUT_S + 1)
    feed(recorder, report(A, 9, to=B, portnum=rec.TRACEROUTE_APP, repeat=True), now=40.0)
    assert rows(writer, "SELECT count(*) FROM route_hop") == [(0,)]
    assert recorder.counters.packets_unpaired == 1


# ---------- delivered packets ------------------------------------------------


def test_a_delivered_packet_pairs_with_its_first_copy_in_either_order(recorder, writer) -> None:
    """Guards normal delivery: a packet handed to the client the normal way belongs to the
    first copy's report, whichever reaches the host first."""
    t1 = telemetry_pb2.Telemetry(time=1).SerializeToString()
    t2 = telemetry_pb2.Telemetry(time=2).SerializeToString()
    feed(
        recorder,
        report(A, 1, portnum=rec.TELEMETRY_APP, uptime=UP0),
        packet(A, 1, rec.TELEMETRY_APP, t1),
        packet(B, 2, rec.TELEMETRY_APP, t2),
        report(B, 2, portnum=rec.TELEMETRY_APP, uptime=UP0 + 50),
    )
    assert rows(
        writer, "SELECT rx_time_ms, sender, portnum FROM remote_report ORDER BY sender"
    ) == [
        (T0, A, rec.TELEMETRY_APP),
        (T0 + 50, B, rec.TELEMETRY_APP),
    ]


def test_each_repeat_of_a_delivered_packet_gets_its_own_report_row(recorder, writer) -> None:
    """Guards per-copy reports: MeshMapModule writes a remote_report row for every copy. The
    node delivers the payload once, so repeats heard before and after it reuse it at their
    own times; position and node rows stay once per packet."""
    pos = mesh_pb2.Position(latitude_i=100_000_000, longitude_i=200_000_000, time=7)
    nb = mesh_pb2.NeighborInfo(node_id=A).SerializeToString()
    feed(
        recorder,
        report(A, 3, portnum=rec.NEIGHBORINFO_APP, uptime=UP0),
        report(A, 3, portnum=rec.NEIGHBORINFO_APP, uptime=UP0 + 400, repeat=True),
        packet(A, 3, rec.NEIGHBORINFO_APP, nb),
        report(A, 3, portnum=rec.NEIGHBORINFO_APP, uptime=UP0 + 900, repeat=True),
        report(A, 4, portnum=rec.POSITION_APP, uptime=UP0 + 1000),
        packet(A, 4, rec.POSITION_APP, pos.SerializeToString()),
        report(A, 4, portnum=rec.POSITION_APP, uptime=UP0 + 1300, repeat=True),
    )
    assert rows(writer, "SELECT rx_time_ms FROM remote_report ORDER BY rx_time_ms") == [
        (T0,),
        (T0 + 400,),
        (T0 + 900,),
    ]
    assert rows(writer, "SELECT nodenum, packet_id, rx_time_ms, pos_time, latitude_i,"
                " longitude_i, altitude FROM position") == [
        (A, 4, T0 + 1000, 7, 100_000_000, 200_000_000, None)
    ]  # fmt: skip


def test_nodeinfo_sets_role_and_hardware_and_own_or_local_packets_are_ignored(
    recorder, writer
) -> None:
    """Guards the node row and the filters: a NODEINFO fills role/hw_model; a packet from our
    own node or from 0 (made on the node, never heard), and the report of a unicast between two
    other nodes (never delivered), must not be held for pairing, where they would crowd out
    pairs still on their way."""
    user = mesh_pb2.User(id="!0a0a0a02", hw_model=9, role=2).SerializeToString()
    feed(
        recorder,
        report(A, 5, portnum=rec.NODEINFO_APP),
        packet(A, 5, rec.NODEINFO_APP, user),
        packet(US, 6, rec.TELEMETRY_APP, b"\x0d\x01"),
        packet(0, 7, rec.TELEMETRY_APP, b"\x0d\x01"),
        report(A, 8, to=B, portnum=rec.TELEMETRY_APP),
    )
    assert rows(writer, "SELECT nodenum, role, hw_model FROM node") == [(A, 2, 9)]
    assert len(recorder._delivered) == 0


# ---------- session and nodedb ----------------------------------------------


def _iface(region: str = "US", preset: str = "LONG_FAST") -> SimpleNamespace:
    cfg = localonly_pb2.LocalConfig()
    cfg.lora.region = config_pb2.Config.LoRaConfig.RegionCode.Value(region)
    cfg.lora.modem_preset = config_pb2.Config.LoRaConfig.ModemPreset.Value(preset)
    cfg.lora.use_preset = True
    node = SimpleNamespace(
        localConfig=cfg, channels=[SimpleNamespace(settings=SimpleNamespace(name=""))]
    )
    pos = {"latitudeI": 100_000_000, "longitudeI": 200_000_000, "latitude": 10.0, "time": 5}
    return SimpleNamespace(
        myInfo=SimpleNamespace(my_node_num=US),
        localNode=node,
        metadata=SimpleNamespace(firmware_version="2.8.0.test"),
        nodesByNum={
            A: {"num": A, "user": {"id": "!0a0a0a02", "longName": "a", "shortName": "a",
                                   "hwModel": "RAK4631", "role": "ROUTER"},
                "snr": 5.5, "lastHeard": 1_800_000_000, "hopsAway": 1, "position": pos},
            B: {"num": B, "position": {"latitudeI": 0, "longitudeI": 0}},
        },
    )  # fmt: skip


def test_the_session_row_carries_the_radio_parameters_airtime_needs() -> None:
    """Guards airtime: the analyses compute each frame's airtime from the session's spread
    factor, bandwidth, coding rate and preamble, so a recorded LongFast session must hold
    SF11, 250 kHz, 4/5 and a 16-symbol preamble, and a preset name only with use_preset."""
    p = rec.session_params(_iface())
    assert p is not None
    assert (p.our_nodenum, p.firmware, p.modem_preset) == (US, "2.8.0.test", 0)
    assert (p.bandwidth_khz, p.spread_factor, p.coding_rate, p.preamble_symbols) == (
        250.0,
        11,
        5,
        16,
    )
    assert p.frequency_mhz == pytest.approx(906.875)
    custom = _iface()
    custom.localNode.localConfig.lora.use_preset = False
    custom.localNode.localConfig.lora.bandwidth = 125
    custom.localNode.localConfig.lora.spread_factor = 12
    custom.localNode.localConfig.lora.coding_rate = 8
    q = rec.session_params(custom)
    assert q is not None
    assert (q.modem_preset, q.bandwidth_khz, q.spread_factor, q.coding_rate) == (None, 125, 12, 8)
    unset = _iface()
    unset.localNode.localConfig.lora.region = 0
    assert rec.session_params(unset) is None


def test_a_session_row_is_written_only_when_the_parameters_change(writer) -> None:
    """Guards session history: each reconnect re-reads the radio, and an unchanged one must
    not add a row (the analyses split time at each session start)."""
    p = rec.session_params(_iface())
    assert p is not None
    assert writer.record_session(p, 1) and not writer.record_session(p, 2)
    q = rec.session_params(_iface(preset="MEDIUM_FAST"))
    assert q is not None and writer.record_session(q, 3)
    assert rows(writer, "SELECT started_at, spread_factor FROM session") == [(1, 11), (3, 9)]


def test_nodedb_snapshots_rewrite_only_changed_rows(writer) -> None:
    """Guards the nodedb snapshot: rows come from the client library's node list with enum
    names mapped back to numbers, a 0,0 position stored as none, and a second identical
    snapshot changing nothing (its updated_at stays)."""
    nodes = rec.nodedb_nodes(_iface())
    assert writer.snapshot_nodedb(nodes, 1000) == 2
    assert writer.snapshot_nodedb(nodes, 2000) == 0
    assert rows(
        writer,
        "SELECT nodenum, updated_at, last_heard, long_name, hw_model, role, hops_away, snr,"
        " latitude_i, longitude_i, position_time FROM nodedb ORDER BY nodenum",
    ) == [
        (A, 1000, 1_800_000_000, "a", 9, 2, 1, 5.5, 100_000_000, 200_000_000, 5),
        (B, 1000, None, None, None, None, None, None, None, None, None),
    ]


# ---------- the live loop -----------------------------------------------------


class FakeIface:
    """Stands in for a connected interface: `_handleFromRadio` is what the library's reader
    thread calls, `_sendToRadio` records what the recorder sends."""

    def __init__(self) -> None:
        base = _iface()
        self.myInfo, self.localNode, self.metadata = base.myInfo, base.localNode, base.metadata
        self.nodesByNum = base.nodesByNum
        self.isConnected = threading.Event()
        self.isConnected.set()
        self.sent: list = []
        self.seen = 0

    def _handleFromRadio(self, data: bytes) -> None:
        self.seen += 1

    def _sendToRadio(self, msg) -> None:
        self.sent.append(msg)


def _wait(cond, timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not cond():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def test_a_recording_subscribes_records_and_resubscribes(tmp_path) -> None:
    """Guards the live path: the recorder must subscribe to both streams once connected,
    record what the reader thread hands the interface (without taking it from the library),
    subscribe again after the library reconnects (a new config dump: the node forgot the old
    connection), and reconnect when the link drops."""
    ifaces: list[FakeIface] = []

    @contextlib.contextmanager
    def connect(port, timeout_s):
        iface = FakeIface()
        ifaces.append(iface)
        yield iface

    r = rec.Recording("tcp://node:4403", tmp_path / "live.db", connect=connect)
    r.start()
    try:
        _wait(lambda: ifaces and ifaces[0].sent)
        first = ifaces[0]
        sub = first.sent[0].rx_report_subscription
        assert (sub.rx_reports, sub.overheard_traceroutes) == (True, True)
        granted = mesh_pb2.FromRadio()
        granted.rx_report_subscription.rx_reports = True
        granted.rx_report_subscription.overheard_traceroutes = True
        first._handleFromRadio(granted.SerializeToString())
        _wait(lambda: r.status()["subscribed"] is not None)
        assert r.status()["subscribed"] == {"rx_reports": True, "overheard_traceroutes": True}
        first._handleFromRadio(report(A, 1).SerializeToString())
        first._handleFromRadio(mesh_pb2.FromRadio(config_complete_id=7).SerializeToString())
        _wait(lambda: len(first.sent) == 2)
        assert first.seen == 3
        _wait(lambda: r.counters.reports == 1)
        first.isConnected.clear()
        _wait(lambda: len(ifaces) == 2 and ifaces[1].sent, timeout_s=10.0)
        assert r.status()["connects"] == 2
    finally:
        r.stop()
    assert not r.running
    conn = sqlite3.connect(tmp_path / "live.db")
    assert conn.execute("SELECT sender FROM rx_frame").fetchall() == [(A,)]
    assert conn.execute("SELECT count(*) FROM session").fetchone() == (1,)


class ExitingIface(FakeIface):
    """The meshtastic library calling sys.exit() on the recorder's thread, as its our_exit() does,
    the moment the recorder sends."""

    def _sendToRadio(self, msg) -> None:
        raise SystemExit(1)


def test_a_system_exit_on_the_recording_thread_is_logged_and_reconnected(tmp_path, caplog) -> None:
    """Guards the live loop against a BaseException: a SystemExit raised on the recorder's
    thread used to skip `except Exception`, end the thread with nothing in last_error, and,
    since threading drops SystemExit without printing it, leave no trace. It must be counted,
    logged with its traceback, and followed by a reconnect."""
    ifaces: list[FakeIface] = []

    @contextlib.contextmanager
    def connect(port, timeout_s):
        iface = ExitingIface() if not ifaces else FakeIface()
        ifaces.append(iface)
        yield iface

    r = rec.Recording("tcp://node:4403", tmp_path / "live.db", connect=connect)
    with caplog.at_level("WARNING", logger="meshtastic_mcp.meshmap_record"):
        r.start()
        try:
            _wait(lambda: len(ifaces) == 2 and ifaces[1].sent, timeout_s=10.0)
            assert r.running
            assert (r.status()["connects"], r.status()["failures"]) == (2, 1)
        finally:
            r.stop()
    logged = [x for x in caplog.records if "SystemExit: 1" in x.getMessage()]
    assert logged and logged[0].exc_info and logged[0].exc_info[0] is SystemExit


def test_a_failing_cleanup_does_not_end_the_recording(tmp_path) -> None:
    """Guards the cleanup after a session: a commit that fails there (a locked or full disk)
    raised out of the `finally` and ended the thread. It must count as a failure and the loop
    must go on to reconnect."""
    ifaces: list[FakeIface] = []

    @contextlib.contextmanager
    def connect(port, timeout_s):
        if not ifaces:
            ifaces.append(None)  # type: ignore[arg-type]
            raise ConnectionError("refused")
        iface = FakeIface()
        ifaces.append(iface)
        yield iface

    r = rec.Recording("tcp://node:4403", tmp_path / "live.db", connect=connect)
    commit, calls = r.writer.commit, []

    def failing_once() -> None:
        calls.append(1)
        if len(calls) == 1:
            raise sqlite3.OperationalError("disk I/O error")
        commit()

    r.writer.commit = failing_once  # type: ignore[method-assign]
    r.start()
    try:
        _wait(lambda: len(ifaces) == 2 and ifaces[1].sent, timeout_s=10.0)
        assert r.running and r.status()["failures"] == 2
    finally:
        r.stop()


def test_cli_exits_1_when_the_recording_ends_by_itself(monkeypatch, capsys) -> None:
    """Guards `meshmap record`'s exit code: it returned 0 when the recording thread died on its
    own, so a restart loop or service manager could not tell a dead recording from a finished
    one. It must say why and exit 1; a --duration run that ends as asked still exits 0."""
    from meshtastic_mcp import __main__ as cli

    class Dead:
        port, db = "tcp://node:4403", "/tmp/x.db"

        def __init__(self, running: bool) -> None:
            self.running = running

        def status(self) -> dict:
            return {
                "connected": False,
                "last_error": "recording stopped: SystemExit: 1",
                "reports": 5,
                "repeats": 0,
                "traceroutes": 0,
                "remote_reports": 0,
                "route_hops": 0,
                "positions": 0,
                "reports_lost": 0,
                "subscribed": None,
            }

    for running, code in ((False, 1), (True, 0)):
        monkeypatch.setattr(rec, "start", lambda port, db, running=running: Dead(running))
        monkeypatch.setattr(rec, "stop", lambda port=None: [])
        args = ["meshmap", "record", "--port", "tcp://node:4403", "--interval", "0.1"]
        with pytest.raises(SystemExit) as exit_:
            cli.main(args + (["--duration", "0.2"] if running else []))
        assert exit_.value.code == code
        err = capsys.readouterr().err
        assert ("ended by itself (recording stopped: SystemExit: 1)" in err) is (code == 1)


def test_a_recorded_database_reads_in_the_meshmap_analyses(tmp_path, recorder, writer) -> None:
    """Guards the point of the recorder: `open_db` accepts the file and the summary and
    traceroute analyses read its frames, session and routes."""
    p = rec.session_params(_iface())
    assert p is not None
    writer.record_session(p, T0 // 1000)
    feed(
        recorder,
        report(A, 1, size=56, portnum=1),
        packet(A, 9, rec.TRACEROUTE_APP, route([R1], [24]), to=B),
        report(A, 9, to=B, portnum=rec.TRACEROUTE_APP, hop_start=3, hop_limit=2, uptime=UP0 + 10),
    )
    writer.commit()
    with meshmap.open_db(writer.path) as mm:
        summary = mm.summary()
        trips = mm.traceroutes(None, None, 10, False, False)
    assert summary["our_nodenums"] == [US]
    assert summary["tables"]["rx_frame"] == 2
    trip = trips["trips"][0]
    assert (trip["origin_id"], trip["destination_id"]) == ("!0a0a0a02", "!0a0a0a03")
    assert [(h["nodenum"], h["snr_db"]) for h in trip["forward"]] == [(R1, 6.0)]
