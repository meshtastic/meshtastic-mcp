# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Record a meshmap.db from any node's client API.

meshtasticd's MeshMap module writes `meshmap.db` itself. Other nodes can send what it
records to a client instead: with `ToRadio.rx_report_subscription` on, the node sends one
`FromRadio.rx_report` per packet copy its radio hears, and every overheard traceroute as a
`MeshPacket`. This module subscribes, turns those into the same schema-v1 rows MeshMapModule
writes, and keeps the connection up, so every `meshmap_*` analysis works for that node too.

Rows match MeshMapModule's, with these gaps, all from what the client API carries:

- `rx_frame.payload` is NULL: reports carry no air bytes. `rx_corrupt` stays empty.
- Payload rows (`remote_report`, `route_hop`, `position`, `node.role`) come only from
  packets the node hands its client: traceroutes it overhears, and packets addressed to
  it or broadcast on its channels. A unicast between two other nodes gets an `rx_frame`
  row and nothing more.
- `rx_time_ms` is the node's uptime mapped to host wall-clock time (see `DeviceClock`).
- `nodedb` comes from the client library's node list, which has no `next_hop`, and whose
  `heard_on_current_lora` stands in for `heard_rf`.
"""

from __future__ import annotations

import collections
import logging
import queue
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from google.protobuf import json_format
from meshtastic.protobuf import config_pb2, mesh_pb2

log = logging.getLogger("meshtastic_mcp.meshmap_record")

SCHEMA_VERSION = 3

# meshtasticd's MeshMap schema v1 (src/modules/Native/MeshMapModule.cpp, MIGRATIONS[0]).
SCHEMA_V1 = """
CREATE TABLE rx_frame(
  rx_time_ms INTEGER NOT NULL,
  sender INTEGER NOT NULL,
  destination INTEGER NOT NULL,
  packet_id INTEGER NOT NULL,
  channel_hash INTEGER,
  hop_start INTEGER,
  hop_limit INTEGER,
  relay_byte INTEGER,
  next_hop_byte INTEGER,
  want_ack INTEGER NOT NULL DEFAULT 0,
  via_mqtt INTEGER NOT NULL DEFAULT 0,
  transport INTEGER NOT NULL DEFAULT 0,
  snr REAL,
  rssi INTEGER,
  size INTEGER NOT NULL,
  airtime_ms INTEGER,
  cr INTEGER,
  portnum INTEGER,
  our_action INTEGER NOT NULL DEFAULT 0,
  decoded INTEGER NOT NULL DEFAULT 0,
  payload BLOB);
CREATE INDEX rx_frame_packet ON rx_frame(sender, packet_id);
CREATE INDEX rx_frame_time ON rx_frame(rx_time_ms);
CREATE TABLE rx_corrupt(
  rx_time_ms INTEGER NOT NULL,
  size INTEGER NOT NULL,
  snr REAL,
  rssi INTEGER,
  airtime_ms INTEGER,
  error INTEGER NOT NULL /*RadioLib state*/,
  header_valid INTEGER /*1 valid LoRa header, 0 header error, NULL unknown*/,
  raw BLOB /*the whole frame as read, PacketHeader included; NULL when header_valid = 0*/);
CREATE INDEX rx_corrupt_time ON rx_corrupt(rx_time_ms);
CREATE TABLE node(
  nodenum INTEGER PRIMARY KEY,
  first_heard INTEGER NOT NULL,
  last_heard INTEGER NOT NULL,
  role INTEGER,
  hw_model INTEGER);
CREATE TABLE remote_report(
  rx_time_ms INTEGER NOT NULL,
  sender INTEGER NOT NULL,
  destination INTEGER NOT NULL,
  packet_id INTEGER NOT NULL,
  request_id INTEGER NOT NULL DEFAULT 0,
  portnum INTEGER NOT NULL,
  payload BLOB NOT NULL);
CREATE INDEX remote_report_packet ON remote_report(sender, packet_id);
CREATE INDEX remote_report_time ON remote_report(rx_time_ms);
CREATE TABLE route_hop(
  sender INTEGER NOT NULL,
  packet_id INTEGER NOT NULL,
  rx_time_ms INTEGER NOT NULL,
  direction INTEGER NOT NULL,
  idx INTEGER NOT NULL,
  nodenum INTEGER,
  snr_q4 INTEGER,
  PRIMARY KEY (sender, packet_id, rx_time_ms, direction, idx)) WITHOUT ROWID;
CREATE INDEX route_hop_node ON route_hop(nodenum);
CREATE INDEX route_hop_time ON route_hop(rx_time_ms);
CREATE TABLE position(
  nodenum INTEGER NOT NULL,
  packet_id INTEGER NOT NULL,
  rx_time_ms INTEGER NOT NULL,
  pos_time INTEGER /*s, the sender's own fix time; NULL when unset*/,
  latitude_i INTEGER NOT NULL,
  longitude_i INTEGER NOT NULL,
  altitude INTEGER /*m MSL; NULL when unset*/,
  precision_bits INTEGER /*NULL when unset*/,
  location_source INTEGER /*meshtastic_Position_LocSource; NULL when unset*/,
  ground_speed INTEGER /*m/s; NULL when unset*/,
  PRIMARY KEY (nodenum, packet_id)) WITHOUT ROWID;
CREATE INDEX position_time ON position(rx_time_ms);
CREATE TABLE session(
  started_at INTEGER NOT NULL,
  our_nodenum INTEGER NOT NULL,
  firmware TEXT NOT NULL,
  region INTEGER NOT NULL,
  modem_preset INTEGER,
  frequency_mhz REAL,
  bandwidth_khz REAL NOT NULL,
  spread_factor INTEGER NOT NULL,
  coding_rate INTEGER NOT NULL,
  preamble_symbols INTEGER NOT NULL);
CREATE INDEX session_time ON session(started_at);
CREATE TABLE nodedb(
  nodenum INTEGER PRIMARY KEY,
  updated_at INTEGER NOT NULL,
  last_heard INTEGER,
  long_name TEXT,
  short_name TEXT,
  hw_model INTEGER,
  role INTEGER,
  hops_away INTEGER,
  next_hop INTEGER,
  snr REAL,
  via_mqtt INTEGER NOT NULL,
  heard_rf INTEGER NOT NULL,
  latitude_i INTEGER /*NodeDB's stored position; all NULL when it has none*/,
  longitude_i INTEGER,
  altitude INTEGER /*reads 1 where the sender reported 0*/,
  position_time INTEGER /*s*/,
  location_source INTEGER,
  precision_bits INTEGER /*NULL when NodeDB's is 0, unset*/);
CREATE INDEX nodedb_heard ON nodedb(last_heard);
"""

# v2 (MIGRATIONS[1]): the chip's frequency error estimate per frame. Receive reports carry none,
# so a recorded file leaves it NULL.
MIGRATION_V2 = """
ALTER TABLE rx_frame ADD COLUMN fei_hz REAL;
ALTER TABLE rx_corrupt ADD COLUMN fei_hz REAL;
"""
# v3 (MIGRATIONS[2]): RSSI sampled during each frame, and the noise table of every sample.
# Receive reports carry neither, so a recorded file leaves the columns NULL and noise empty.
MIGRATION_V3 = """
ALTER TABLE rx_frame ADD COLUMN rssi_n INTEGER;
ALTER TABLE rx_frame ADD COLUMN rssi_min INTEGER;
ALTER TABLE rx_frame ADD COLUMN rssi_max INTEGER;
ALTER TABLE rx_frame ADD COLUMN rssi_mean REAL;
ALTER TABLE rx_corrupt ADD COLUMN rssi_n INTEGER;
ALTER TABLE rx_corrupt ADD COLUMN rssi_min INTEGER;
ALTER TABLE rx_corrupt ADD COLUMN rssi_max INTEGER;
ALTER TABLE rx_corrupt ADD COLUMN rssi_mean REAL;
CREATE TABLE noise(
  t_ms INTEGER NOT NULL,
  n INTEGER NOT NULL,
  min INTEGER NOT NULL,
  mean REAL NOT NULL,
  max INTEGER NOT NULL
);
CREATE INDEX noise_time ON noise(t_ms);
"""
MIGRATIONS = (SCHEMA_V1, MIGRATION_V2, MIGRATION_V3)
# The column each version adds to rx_frame; a file missing one up to its version is pre-release.
SCHEMA_MARKERS = {2: "fei_hz", 3: "rssi_n"}

# Port numbers (portnums.proto) and other firmware constants the writer mirrors.
ROUTING_APP = 5
POSITION_APP = 3
NODEINFO_APP = 4
TELEMETRY_APP = 67
TRACEROUTE_APP = 70
NEIGHBORINFO_APP = 71
KEEPS_PAYLOAD = frozenset(
    {TRACEROUTE_APP, NEIGHBORINFO_APP, TELEMETRY_APP, ROUTING_APP, NODEINFO_APP, POSITION_APP}
)
STORES_REPORT = KEEPS_PAYLOAD - {NODEINFO_APP, POSITION_APP}
DECODED = 1  # RxReport.DecodeState and MeshMap's `decoded` column share this numbering
HEADER_BYTES = 16
NODENUM_BROADCAST = 0xFFFFFFFF
INT8_MIN = -128
ROUTE_CAP = 8  # RouteDiscovery's route arrays hold 8 entries in the firmware
TOWARDS, BACK = 0, 1

FLUSH_INTERVAL_S = 5.0
NODEDB_SNAPSHOT_INTERVAL_S = 300.0
CHECKPOINT_INTERVAL_S = 3600.0
# A packet and the report it pairs with arrive within moments; anything older is given up.
PAIR_TIMEOUT_S = 30.0
MAX_PENDING = 256
PAYLOAD_CACHE = 1024
QUEUE_MAX = 4096
# How fast the uptime-to-wall-clock offset may rise: a node crystal runs up to ~50 ppm slow.
CLOCK_DRIFT_ALLOWANCE = 1e-4


def is_lora(transport: int) -> bool:
    return 1 <= transport <= 4


class RecordError(RuntimeError):
    pass


# ---------- time ------------------------------------------------------------


class DeviceClock:
    """Maps a node's `rx_uptime_ms` to host wall-clock ms.

    Each report reaches the host some latency after the node stamped it, so `host - uptime`
    overstates the offset by that latency; the smallest one seen is the best estimate. It may
    rise only at the drift allowance, so a node clock that runs slow is followed without one
    slow delivery moving it. A backwards uptime is a reboot (or the 49-day wrap) and starts
    over.
    """

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self._offset: float | None = None
        self._last_uptime = -1
        self._last_host = 0.0

    def to_wall_ms(self, uptime_ms: int, host_ms: float) -> int:
        if uptime_ms < self._last_uptime:
            self._offset = None
        candidate = host_ms - uptime_ms
        if self._offset is None:
            self._offset = candidate
        else:
            allowed = self._offset + (host_ms - self._last_host) * CLOCK_DRIFT_ALLOWANCE
            self._offset = min(candidate, allowed)
        self._last_uptime = uptime_ms
        self._last_host = host_ms
        return round(uptime_ms + self._offset)


# ---------- rows -----------------------------------------------------------


@dataclass
class Observation:
    """One heard copy, as MeshMapModule's Observation holds it."""

    rx_time_ms: int
    sender: int
    destination: int
    packet_id: int
    hop_start: int
    hop_limit: int
    request_id: int = 0
    portnum: int = 0
    repeat: bool = False


@dataclass
class SessionParams:
    our_nodenum: int
    firmware: str
    region: int
    modem_preset: int | None
    frequency_mhz: float | None
    bandwidth_khz: float
    spread_factor: int
    coding_rate: int
    preamble_symbols: int


@dataclass
class Counters:
    reports: int = 0
    repeats: int = 0
    traceroutes: int = 0
    packets_paired: int = 0
    packets_unpaired: int = 0
    remote_reports: int = 0
    route_hops: int = 0
    positions: int = 0
    nodedb_rows: int = 0
    sessions: int = 0
    queue_dropped: int = 0
    write_errors: int = 0
    reports_lost: int = 0


class MeshMapWriter:
    """Writes schema-v1 rows the way MeshMapModule does. Single-threaded: the recorder's
    worker thread owns it."""

    def __init__(self, path: str | Path, counters: Counters | None = None) -> None:
        self.path = Path(path).expanduser()
        self.counters = counters or Counters()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, timeout=10.0, check_same_thread=False)
        self.conn.isolation_level = None  # explicit BEGIN/COMMIT, as the firmware batches
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self._migrate()
        self._in_tx = False
        self._last_session: SessionParams | None = None

    def _migrate(self) -> None:
        """Bring the file to SCHEMA_VERSION one migration at a time, as meshtasticd does."""
        version = int(self.conn.execute("PRAGMA user_version").fetchone()[0])
        tables = self.conn.execute(
            "SELECT count(*) FROM sqlite_master WHERE type = 'table'"
        ).fetchone()[0]
        columns = {r[1] for r in self.conn.execute("PRAGMA table_info(rx_frame)")}
        ours = (version == 0 and not tables) or (
            1 <= version <= SCHEMA_VERSION
            and all(SCHEMA_MARKERS[v] in columns for v in range(2, version + 1))
        )
        if not ours:
            self.conn.close()
            raise RecordError(
                f"{self.path} is not an empty file or a meshmap v1 to v{SCHEMA_VERSION} database "
                f"(user_version {version}, {tables} tables); choose another path"
            )
        for v in range(version, SCHEMA_VERSION):
            self.conn.executescript(f"BEGIN;{MIGRATIONS[v]}PRAGMA user_version={v + 1};COMMIT;")

    # -- transactions --

    def begin(self) -> None:
        if not self._in_tx:
            self.conn.execute("BEGIN")
            self._in_tx = True

    def commit(self) -> None:
        if self._in_tx:
            self.conn.execute("COMMIT")
            self._in_tx = False

    def checkpoint(self) -> None:
        self.commit()
        self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def close(self) -> None:
        try:
            self.checkpoint()
        finally:
            self.conn.close()

    def _exec(self, sql: str, args: tuple) -> int:
        try:
            return self.conn.execute(sql, args).rowcount
        except sqlite3.Error as exc:
            self.counters.write_errors += 1
            log.warning("meshmap record: write failed: %s", exc)
            return 0

    # -- rows --

    def write_frame(self, r: Any, rx_time_ms: int) -> None:
        """One `rx_frame` row and the `node` upsert for an `RxReport`."""
        self.begin()
        lora = is_lora(r.transport_mechanism)
        encrypted = r.size > 0  # a copy that arrived decoded reports size 0
        size = r.size - HEADER_BYTES if lora and r.size >= HEADER_BYTES else r.size
        hops = r.hop_start != 0  # hop_start 0 marks a pre-2.3 sender, whose hop fields mean nothing
        decoded = r.decode_state == DECODED
        self._exec(
            "INSERT INTO rx_frame(rx_time_ms, sender, destination, packet_id, channel_hash,"
            " hop_start, hop_limit, relay_byte, next_hop_byte, want_ack, via_mqtt, transport, snr,"
            " rssi, size, airtime_ms, cr, portnum, our_action, decoded, payload)"
            " VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, NULL)",
            (
                rx_time_ms,
                getattr(r, "from"),
                r.to,
                r.id,
                r.channel if encrypted else None,
                r.hop_start if hops else None,
                r.hop_limit if hops else None,
                r.relay_node if hops else None,
                r.next_hop if hops else None,
                int(r.want_ack),
                int(r.via_mqtt),
                r.transport_mechanism,
                float(r.rx_snr) if lora else None,
                r.rx_rssi if lora and r.HasField("rx_rssi") else None,
                size,
                r.airtime_ms or None,
                r.coding_rate or None,
                r.portnum if decoded else None,
                r.decode_state,
            ),
        )
        self._exec(
            "INSERT INTO node(nodenum, first_heard, last_heard) VALUES(?1, ?2, ?2)"
            " ON CONFLICT(nodenum) DO UPDATE SET first_heard = min(first_heard,"
            " excluded.first_heard), last_heard = max(last_heard, excluded.last_heard)",
            (getattr(r, "from"), rx_time_ms // 1000),
        )

    def write_payload(self, o: Observation, payload: bytes, *, repeat: bool = False) -> None:
        """The payload rows MeshMapModule::write() adds for a decoded copy. For a repeat whose
        payload is the first copy's, only `remote_report` differs, so only it is written."""
        if not payload or o.portnum not in KEEPS_PAYLOAD:
            return
        self.begin()
        if o.portnum in STORES_REPORT:
            self.counters.remote_reports += self._exec(
                "INSERT INTO remote_report(rx_time_ms, sender, destination, packet_id,"
                " request_id, portnum, payload) VALUES(?, ?, ?, ?, ?, ?, ?)",
                (
                    o.rx_time_ms,
                    o.sender,
                    o.destination,
                    o.packet_id,
                    o.request_id,
                    o.portnum,
                    payload,
                ),
            )
        if repeat:
            return
        try:
            if o.portnum == NODEINFO_APP:
                user = mesh_pb2.User.FromString(payload)
                self._exec(
                    "UPDATE node SET role = ?, hw_model = ? WHERE nodenum = ?",
                    (user.role, user.hw_model, o.sender),
                )
            elif o.portnum == TRACEROUTE_APP:
                route = mesh_pb2.RouteDiscovery.FromString(payload)
                pad_unknown_hops(o, route)
                self._write_route(o, route, TOWARDS)
                if o.request_id != 0:
                    self._write_route(o, route, BACK)
            elif o.portnum == POSITION_APP:
                self._write_position(o, mesh_pb2.Position.FromString(payload))
        except Exception as exc:  # a payload that does not decode is skipped, as the firmware does
            log.debug("meshmap record: undecodable %d payload: %s", o.portnum, exc)

    def _write_route(self, o: Observation, r: Any, direction: int) -> None:
        towards = direction == TOWARDS
        route = list(r.route if towards else r.route_back)
        snr = list(r.snr_towards if towards else r.snr_back)
        is_reply = o.request_id != 0
        endpoint = (o.sender if is_reply else o.destination) if towards else o.destination
        rows = len(route) + 1 if len(snr) > len(route) else len(route)
        for i in range(rows):
            node = route[i] if i < len(route) else endpoint
            self.counters.route_hops += self._exec(
                "INSERT OR IGNORE INTO route_hop(sender, packet_id, rx_time_ms, direction, idx,"
                " nodenum, snr_q4) VALUES(?, ?, ?, ?, ?, ?, ?)",
                (
                    o.sender,
                    o.packet_id,
                    o.rx_time_ms,
                    direction,
                    i,
                    None if node == NODENUM_BROADCAST else node,
                    snr[i] if i < len(snr) and snr[i] != INT8_MIN else None,
                ),
            )

    def _write_position(self, o: Observation, pos: Any) -> None:
        if not pos.HasField("latitude_i") or not pos.HasField("longitude_i"):
            return
        if pos.latitude_i == 0 and pos.longitude_i == 0:
            return
        self.counters.positions += self._exec(
            "INSERT OR IGNORE INTO position(nodenum, packet_id, rx_time_ms, pos_time, latitude_i,"
            " longitude_i, altitude, precision_bits, location_source, ground_speed)"
            " VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                o.sender,
                o.packet_id,
                o.rx_time_ms,
                pos.time or None,
                pos.latitude_i,
                pos.longitude_i,
                pos.altitude if pos.HasField("altitude") else None,
                pos.precision_bits or None,
                pos.location_source or None,
                pos.ground_speed if pos.HasField("ground_speed") else None,
            ),
        )

    def record_session(self, p: SessionParams, now_s: int) -> bool:
        """A `session` row when the radio parameters differ from the last one written."""
        if p == self._last_session:
            return False
        self.begin()
        self._exec(
            "INSERT INTO session(started_at, our_nodenum, firmware, region, modem_preset,"
            " frequency_mhz, bandwidth_khz, spread_factor, coding_rate, preamble_symbols)"
            " VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                now_s,
                p.our_nodenum,
                p.firmware,
                p.region,
                p.modem_preset,
                p.frequency_mhz,
                p.bandwidth_khz,
                p.spread_factor,
                p.coding_rate,
                p.preamble_symbols,
            ),
        )
        self._last_session = p
        self.counters.sessions += 1
        return True

    def snapshot_nodedb(self, nodes: list[Any], now_ms: int) -> int:
        """Upsert `NodeInfo` protobufs into `nodedb`, rewriting a row only when it changed."""
        changed = 0
        self.begin()
        for n in nodes:
            user = n.user if n.HasField("user") else None
            # NodeDB keeps no presence flags: a 0,0 position is none, and 0 is unset elsewhere
            pos = n.position if n.position.latitude_i or n.position.longitude_i else None
            row = (
                n.num,
                now_ms,
                n.last_heard or None,
                user.long_name if user else None,
                user.short_name if user else None,
                user.hw_model if user else None,
                user.role if user else None,
                n.hops_away if n.HasField("hops_away") else None,
                None,
                float(n.snr) if n.snr != 0 else None,
                int(n.via_mqtt),
                int(n.heard_on_current_lora),
                pos.latitude_i if pos else None,
                pos.longitude_i if pos else None,
                (pos.altitude or None) if pos else None,
                (pos.time or None) if pos else None,
                (pos.location_source or None) if pos else None,
                (pos.precision_bits or None) if pos else None,
            )
            changed += self._exec(_UPSERT_NODEDB, row)
        self.counters.nodedb_rows += changed
        return changed


_NODEDB_COLS = (
    "last_heard, long_name, short_name, hw_model, role, hops_away, next_hop, snr, via_mqtt,"
    " heard_rf, latitude_i, longitude_i, altitude, position_time, location_source, precision_bits"
)
_UPSERT_NODEDB = (
    f"INSERT INTO nodedb(nodenum, updated_at, {_NODEDB_COLS})"
    " VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
    " ON CONFLICT(nodenum) DO UPDATE SET updated_at = excluded.updated_at, "
    + ", ".join(f"{c.strip()} = excluded.{c.strip()}" for c in _NODEDB_COLS.split(","))
    + f" WHERE ({_NODEDB_COLS}) IS NOT ("
    + ", ".join(f"excluded.{c.strip()}" for c in _NODEDB_COLS.split(","))
    + ")"
)


def pad_unknown_hops(o: Observation, r: Any) -> None:
    """Fill the hops a relay took without decoding, as MeshMapModule's padUnknownHops does:
    the copy as heard has hop_start - hop_limit hops, and the route may list fewer."""
    if o.hop_start == 0 or o.hop_start < o.hop_limit:
        return
    towards = o.request_id == 0  # the direction this copy is travelling
    route = r.route if towards else r.route_back
    snr = r.snr_towards if towards else r.snr_back
    hops_taken = o.hop_start - o.hop_limit
    while len(route) < hops_taken and len(route) < ROUTE_CAP:
        route.append(NODENUM_BROADCAST)
    while len(snr) < len(route) and len(snr) < ROUTE_CAP:
        snr.append(INT8_MIN)


# ---------- pairing ---------------------------------------------------------


@dataclass
class _Pending:
    at: float
    obs: Observation | None = None
    repeats: list[Observation] = field(default_factory=list)
    packet: Any = None


class ReportRecorder:
    """Turns a node's `FromRadio` stream into rows. Transport-free, so tests can feed it.

    `rx_report` gives the `rx_frame` row. The payload rows need the packet's bytes, which come
    separately: an overheard traceroute is sent just before its own report; a packet handed to
    the client the normal way pairs with its first copy's report, and later copies of a
    non-traceroute reuse its payload. Unpaired halves are dropped after `PAIR_TIMEOUT_S`.
    """

    def __init__(self, writer: MeshMapWriter, our_nodenum: int = 0) -> None:
        self.writer = writer
        self.counters = writer.counters
        self.clock = DeviceClock()
        self.our_nodenum = our_nodenum
        self.last_report_ms: int | None = None
        self.last_seq: int | None = None
        # the node's answer to our last subscription; None until one arrives (older firmware: never)
        self.subscribed: dict[str, bool] | None = None
        # (from, id) -> overheard traceroute packets waiting for their report, oldest first
        self._traceroutes: dict[tuple[int, int], collections.deque] = {}
        # (from, id) -> a first copy's report or a delivered packet, whichever came first
        self._delivered: collections.OrderedDict[tuple[int, int], _Pending] = (
            collections.OrderedDict()
        )
        # (from, id) -> (portnum, payload) of a delivered packet, for its repeats
        self._payloads: collections.OrderedDict[tuple[int, int], tuple[int, bytes]] = (
            collections.OrderedDict()
        )

    def reset(self, our_nodenum: int) -> None:
        """A new connection: the node may have rebooted, and nothing in flight will pair."""
        self.our_nodenum = our_nodenum
        self.clock.reset()
        self.last_seq = None  # a new subscription starts at the node's newest report
        self.subscribed = None
        self._traceroutes.clear()
        self._delivered.clear()

    def handle(self, from_radio: Any, host_ms: float, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        variant = from_radio.WhichOneof("payload_variant")
        if variant == "rx_report":
            self._on_report(from_radio.rx_report, host_ms, now)
        elif variant == "packet":
            self._on_packet(from_radio.packet, now)
        elif variant == "rx_report_subscription":
            a = from_radio.rx_report_subscription
            self.subscribed = {
                "rx_reports": a.rx_reports,
                "overheard_traceroutes": a.overheard_traceroutes,
            }
            if not a.rx_reports:
                log.warning("meshmap record: the node refused the receive-report subscription")
        self.expire(now)

    def _count_lost(self, seq: int) -> None:
        """The node numbers every report; a gap is reports it overwrote before we read them.
        seq 0 is firmware without numbering, and a smaller seq a reboot."""
        if seq == 0:
            return
        if self.last_seq is not None and seq > self.last_seq:
            self.counters.reports_lost += seq - self.last_seq - 1
        self.last_seq = seq

    def _is_overheard_traceroute(self, to: int, portnum: int) -> bool:
        return portnum == TRACEROUTE_APP and to != self.our_nodenum

    def _on_report(self, r: Any, host_ms: float, now: float) -> None:
        rx_ms = self.clock.to_wall_ms(r.rx_uptime_ms, host_ms)
        self.last_report_ms = rx_ms
        self.counters.reports += 1
        self.counters.repeats += int(r.repeat)
        self._count_lost(r.seq)
        self.writer.write_frame(r, rx_ms)
        if r.decode_state != DECODED or r.portnum not in KEEPS_PAYLOAD:
            return
        sender = getattr(r, "from")
        key = (sender, r.id)
        obs = Observation(
            rx_time_ms=rx_ms,
            sender=sender,
            destination=r.to,
            packet_id=r.id,
            hop_start=r.hop_start,
            hop_limit=r.hop_limit,
            request_id=r.request_id,
            portnum=r.portnum,
            repeat=r.repeat,
        )
        if self._is_overheard_traceroute(r.to, r.portnum):
            waiting = self._traceroutes.get(key)
            if waiting:
                _, packet = waiting.popleft()
                if not waiting:
                    del self._traceroutes[key]
                self._write_packet(obs, packet)
                self.counters.traceroutes += 1
            return
        if r.to not in (NODENUM_BROADCAST, self.our_nodenum):
            return  # a unicast between two other nodes: the node does not deliver it
        if r.repeat:
            cached = self._payloads.get(key)
            if cached is not None and r.portnum != TRACEROUTE_APP:
                self.writer.write_payload(obs, cached[1], repeat=True)
            elif key in self._delivered and self._delivered[key].obs is not None:
                self._delivered[key].repeats.append(obs)
            return
        pending = self._delivered.get(key)
        if pending is not None and pending.packet is not None:
            del self._delivered[key]
            self._pair(obs, [], pending.packet)
        elif pending is None:
            self._delivered[key] = _Pending(at=now, obs=obs)
            self._bound(self._delivered)

    def _on_packet(self, p: Any, now: float) -> None:
        if p.WhichOneof("payload_variant") != "decoded":
            return
        sender = getattr(p, "from")
        portnum = p.decoded.portnum
        if portnum not in KEEPS_PAYLOAD or sender in (0, self.our_nodenum):
            return
        key = (sender, p.id)
        if self._is_overheard_traceroute(p.to, portnum):
            self._traceroutes.setdefault(key, collections.deque()).append((now, p))
            return
        pending = self._delivered.get(key)
        if pending is not None and pending.obs is not None:
            del self._delivered[key]
            self._pair(pending.obs, pending.repeats, p)
        elif pending is None:
            self._delivered[key] = _Pending(at=now, packet=p)
            self._bound(self._delivered)

    def _pair(self, first: Observation, repeats: list[Observation], p: Any) -> None:
        self.counters.packets_paired += 1
        payload = bytes(p.decoded.payload)
        self._write_packet(first, p)
        if p.decoded.portnum == TRACEROUTE_APP:
            return  # each copy's route differs; only the delivered one is known
        key = (first.sender, first.packet_id)
        self._payloads[key] = (p.decoded.portnum, payload)
        self._bound(self._payloads, PAYLOAD_CACHE)
        for obs in repeats:
            self.writer.write_payload(obs, payload, repeat=True)

    def _write_packet(self, obs: Observation, p: Any) -> None:
        obs.request_id = p.decoded.request_id
        obs.portnum = p.decoded.portnum
        self.writer.write_payload(obs, bytes(p.decoded.payload))

    @staticmethod
    def _bound(d: collections.OrderedDict, limit: int = MAX_PENDING) -> None:
        while len(d) > limit:
            d.popitem(last=False)

    def expire(self, now: float) -> None:
        cutoff = now - PAIR_TIMEOUT_S
        while self._delivered:
            key, pending = next(iter(self._delivered.items()))
            if pending.at >= cutoff:
                break
            del self._delivered[key]
            if pending.packet is not None:
                self.counters.packets_unpaired += 1
        for key in [k for k, q in self._traceroutes.items() if q[0][0] < cutoff]:
            waiting = self._traceroutes[key]
            while waiting and waiting[0][0] < cutoff:
                waiting.popleft()
                self.counters.packets_unpaired += 1
            if not waiting:
                del self._traceroutes[key]


# ---------- the node side ---------------------------------------------------


def subscription_to_radio(on: bool = True) -> Any:
    msg = mesh_pb2.ToRadio()
    msg.rx_report_subscription.rx_reports = on
    msg.rx_report_subscription.overheard_traceroutes = on
    return msg


def session_params(iface: Any) -> SessionParams | None:
    """The radio parameters MeshMapModule records, derived from the node's LoRa config."""
    from . import lora_compliance

    my_info = getattr(iface, "myInfo", None)
    node = getattr(iface, "localNode", None)
    if my_info is None or node is None or node.localConfig is None:
        return None
    lora = node.localConfig.lora
    if lora.region == 0:
        return None  # UNSET: the radio is off
    enums = config_pb2.Config.LoRaConfig
    channel_name = ""
    if getattr(node, "channels", None):
        channel_name = node.channels[0].settings.name
    try:
        role = config_pb2.Config.DeviceConfig.Role.Name(node.localConfig.device.role)
        pred = lora_compliance.predict_lora_params(
            enums.RegionCode.Name(lora.region),
            enums.ModemPreset.Name(lora.modem_preset),
            channel_name=channel_name,
            channel_num=lora.channel_num,
            use_preset=lora.use_preset,
            bandwidth_khz=lora.bandwidth or None,
            spread_factor=lora.spread_factor or None,
            coding_rate=lora.coding_rate or None,
            override_frequency_mhz=lora.override_frequency,
            frequency_offset_mhz=lora.frequency_offset,
            device_role=role,
        )
    except ValueError as exc:
        log.warning("meshmap record: no session row, radio parameters unknown: %s", exc)
        return None
    metadata = getattr(iface, "metadata", None)
    return SessionParams(
        our_nodenum=my_info.my_node_num,
        firmware=metadata.firmware_version if metadata is not None else "",
        region=lora.region,
        modem_preset=lora.modem_preset if lora.use_preset else None,
        frequency_mhz=pred.freq_mhz or None,
        bandwidth_khz=float(pred.bw_khz),
        spread_factor=pred.sf,
        coding_rate=pred.cr,
        preamble_symbols=12 if pred.wide_lora else 16,
    )


def nodedb_nodes(iface: Any) -> list[Any]:
    """The client library's node list as `NodeInfo` protobufs."""
    out = []
    for raw in list((getattr(iface, "nodesByNum", None) or {}).values()):
        try:
            out.append(json_format.ParseDict(raw, mesh_pb2.NodeInfo(), ignore_unknown_fields=True))
        except Exception as exc:
            log.debug("meshmap record: skipping node entry: %s", exc)
    return out


class Recording:
    """A background recording: holds the port, keeps the subscription up, writes the db.

    One worker thread owns the database. The interface's reader thread only queues raw
    `FromRadio` bytes. A dropped serial link or failed open is retried with backoff. The node
    drops the subscription at every config request, so it is sent again after each config dump
    (a TCP link the library reconnects by itself does one).
    """

    def __init__(
        self,
        port: str | None,
        db: str | Path,
        *,
        timeout_s: float = 15.0,
        connect: Callable[..., Any] | None = None,
    ) -> None:
        from . import connection

        self.port = port
        self.db = Path(db).expanduser()
        self.timeout_s = timeout_s
        self._connect = connect or connection.connect
        self.counters = Counters()
        self.writer = MeshMapWriter(self.db, self.counters)
        self.recorder = ReportRecorder(self.writer)
        self._queue: queue.Queue = queue.Queue(maxsize=QUEUE_MAX)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.started_at = time.time()
        self.connected = False
        self.connects = 0
        self.subscribes = 0
        self.resolved_port: str | None = None
        self.last_error: str | None = None

    # -- lifecycle --

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True, name="meshmap-record")
        self._thread.start()

    def stop(self, timeout_s: float = 15.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout_s)

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def status(self) -> dict[str, Any]:
        c = self.counters
        return {
            "running": self.running,
            "port": self.resolved_port or self.port,
            "db": str(self.db),
            "started_at": int(self.started_at),
            "connected": self.connected,
            "connects": self.connects,
            "subscribes": self.subscribes,
            "subscribed": self.recorder.subscribed,
            "our_nodenum": self.recorder.our_nodenum or None,
            "last_report_ms": self.recorder.last_report_ms,
            "reports": c.reports,
            "reports_lost": c.reports_lost,
            "repeats": c.repeats,
            "traceroutes": c.traceroutes,
            "packets_paired": c.packets_paired,
            "packets_unpaired": c.packets_unpaired,
            "remote_reports": c.remote_reports,
            "route_hops": c.route_hops,
            "positions": c.positions,
            "nodedb_rows": c.nodedb_rows,
            "sessions": c.sessions,
            "queue_dropped": c.queue_dropped,
            "write_errors": c.write_errors,
            "last_error": self.last_error,
        }

    # -- worker --

    def _enqueue(self, data: bytes) -> None:
        try:
            self._queue.put_nowait((time.time() * 1000.0, data))
        except queue.Full:
            self.counters.queue_dropped += 1

    def _hook(self, iface: Any) -> None:
        original = iface._handleFromRadio

        def handle(data: bytes) -> Any:
            try:
                return original(data)
            finally:
                self._enqueue(data)

        iface._handleFromRadio = handle

    def _attach(self, iface: Any) -> None:
        """The node's config is in: start (or restart) the streams and note its radio."""
        our = iface.myInfo.my_node_num if getattr(iface, "myInfo", None) else 0
        self.recorder.reset(our)
        params = session_params(iface)
        if params is not None:
            self.writer.record_session(params, int(time.time()))
        iface._sendToRadio(subscription_to_radio(True))
        self.subscribes += 1
        self.writer.snapshot_nodedb(nodedb_nodes(iface), int(time.time() * 1000))
        self.writer.commit()

    def _run(self) -> None:
        backoff = 2.0
        try:
            while not self._stop.is_set():
                try:
                    with self._connect(self.port, timeout_s=self.timeout_s) as iface:
                        backoff = 2.0
                        self.connected = True
                        self.connects += 1
                        self.last_error = None
                        self._hook(iface)
                        self._attach(iface)
                        self._pump(iface)
                except Exception as exc:
                    self.last_error = f"{type(exc).__name__}: {exc}"
                    log.warning("meshmap record: %s", self.last_error)
                finally:
                    self.connected = False
                    self._drain_queue(None)
                    self.writer.commit()
                if self._stop.wait(backoff):
                    break
                backoff = min(backoff * 2, 60.0)
        finally:
            self.writer.close()

    def _pump(self, iface: Any) -> None:
        self.resolved_port = getattr(iface, "devPath", None) or self.port
        next_flush = time.monotonic() + FLUSH_INTERVAL_S
        next_snapshot = time.monotonic() + NODEDB_SNAPSHOT_INTERVAL_S
        next_checkpoint = time.monotonic() + CHECKPOINT_INTERVAL_S
        connected = getattr(iface, "isConnected", None)
        while not self._stop.is_set():
            if connected is not None and not connected.is_set():
                raise RecordError("connection lost")
            if self._drain_queue(1.0):
                self._attach(iface)  # the library reconnected and the node forgot us
            now = time.monotonic()
            if now >= next_flush:
                self.writer.commit()
                next_flush = now + FLUSH_INTERVAL_S
            if now >= next_snapshot:
                self.writer.snapshot_nodedb(nodedb_nodes(iface), int(time.time() * 1000))
                self.writer.commit()
                next_snapshot = now + NODEDB_SNAPSHOT_INTERVAL_S
            if now >= next_checkpoint:
                self.writer.checkpoint()
                next_checkpoint = now + CHECKPOINT_INTERVAL_S

    def _drain_queue(self, wait_s: float | None) -> bool:
        """Feed every queued message to the recorder; True if a config dump completed."""
        completed = False
        block = wait_s is not None
        while True:
            try:
                host_ms, data = self._queue.get(block=block, timeout=wait_s)
            except queue.Empty:
                return completed
            block = False
            try:
                msg = mesh_pb2.FromRadio.FromString(data)
            except Exception:
                continue
            if msg.WhichOneof("payload_variant") == "config_complete_id":
                completed = True
            else:
                self.recorder.handle(msg, host_ms)


# ---------- running recordings --------------------------------------------------

_RECORDINGS: dict[str, Recording] = {}
_RECORDINGS_LOCK = threading.Lock()


def default_db(port: str) -> Path:
    """`<data dir>/meshmap/recorded-<port>.db`, one file per port."""
    from .config import mcp_data_dir

    slug = "".join(c if c.isalnum() else "-" for c in port.removeprefix("/dev/")).strip("-")
    return mcp_data_dir() / "meshmap" / f"recorded-{slug or 'node'}.db"


def start(port: str | None, db: str | None = None) -> Recording:
    """Start recording the node on `port` (auto-selected when None) into `db`."""
    from . import connection

    resolved = connection.resolve_port(port)
    path = Path(db).expanduser() if db else default_db(resolved)
    with _RECORDINGS_LOCK:
        for other_port, other in list(_RECORDINGS.items()):
            if not other.running:
                del _RECORDINGS[other_port]
        if resolved in _RECORDINGS:
            raise RecordError(
                f"{resolved} is already being recorded into {_RECORDINGS[resolved].db}"
            )
        if any(r.db.resolve() == path.resolve() for r in _RECORDINGS.values()):
            raise RecordError(f"{path} is already being written by another recording")
        recording = Recording(resolved, path)
        recording.start()
        _RECORDINGS[resolved] = recording
    return recording


def stop(port: str | None = None) -> list[Recording]:
    """Stop the recording on `port`, or every recording when None."""
    from . import connection

    with _RECORDINGS_LOCK:
        if port is None:
            stopping = list(_RECORDINGS.values())
            _RECORDINGS.clear()
        else:
            resolved = connection.resolve_port(port)
            if resolved not in _RECORDINGS:
                raise RecordError(f"nothing is recording {resolved}")
            stopping = [_RECORDINGS.pop(resolved)]
    for recording in stopping:
        recording.stop()
    return stopping


def recordings() -> list[Recording]:
    with _RECORDINGS_LOCK:
        return list(_RECORDINGS.values())
