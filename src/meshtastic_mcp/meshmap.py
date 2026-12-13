# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Read-only access to a meshtasticd MeshMap database, and the analyses the meshmap tools run.

meshtasticd's MeshMap module records every copy of every frame its radio hears into SQLite
(`MeshMap: Enabled: true` in config.yaml). This module opens that file read-only behind an
authorizer that allows nothing but reads, and derives per-node, per-link, per-relay and
per-traceroute views from it. The MCP tools and the `meshtastic-mcp meshmap` CLI share it.
"""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import statistics
import struct
import time
from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from itertools import groupby, pairwise
from pathlib import Path
from typing import Any
from urllib.parse import quote

DB_ENV = "MESHTASTIC_MCP_MESHMAP_DB"
DEFAULT_DB = Path("/var/lib/meshtasticd/meshmap.db")
DB_FILENAME = "meshmap.db"

SCHEMA_VERSION = 3  # the newest meshtasticd writes; v1 and v2 still read
# The column each version adds to rx_frame. A pre-release MeshMap build used v2 and v3 for
# other schemas, so a file missing any marker up to its version is one of those.
SCHEMA_MARKERS = {1: None, 2: "fei_hz", 3: "rssi_n"}
RSSI_SAMPLE_COLUMNS = ("rssi_n", "rssi_min", "rssi_max", "rssi_mean")
NOISE_ROW_MS = 10_000  # meshtasticd's noise bucket (NOISE_BUCKET_MS)
SAMPLED_NOISE_BUCKET_S = 60
BUSY_TIMEOUT_S = 5.0
ANALYSIS_TIME_LIMIT_S = 30.0
QUERY_TIME_LIMIT_S = 10.0
QUERY_MAX_ROWS = 1000
DEFAULT_LIMIT = 50
MAX_LIMIT = 1000

TRACEROUTE_APP = 70
LORA_TRANSPORTS = (1, 2, 3, 4)  # MeshPacket.TransportMechanism LORA .. LORA_ALT3
HEADER_BYTES = 16  # the Meshtastic radio header; rx_frame.size is what follows it
DECODED_STATES = {0: "no_channel", 1: "decoded", 2: "decode_failed"}
TABLES = (
    "rx_frame",
    "node",
    "remote_report",
    "route_hop",
    "position",
    "session",
    "nodedb",
    "rx_corrupt",
)
CLUSTER_GAP_DB = 10.0  # a gap this wide in one relay byte's SNRs suggests two nodes
SPLIT_TOLERANCE_DB = 3.0  # a candidate's own SNR this close to a cluster's mean claims it
# A CRC-failed frame whose SNR lies this far from the own median SNR of every node on its relay
# byte as read: the byte is wrong, or something stronger overlapped.
RELAY_SNR_IMPLAUSIBLE_DB = 10.0
# Two candidates' own SNRs at least this far apart tell their copies apart one by one: each copy
# goes to the candidate whose own SNR is nearest, when within SPLIT_TOLERANCE_DB of it.
SEPARATED_EVIDENCE_DB = 10.0
SATURATION_DB = 5.0  # a median SNR above this no longer tracks signal strength: rank by RSSI
STRONG_SNR_DB = 0.0  # a copy at least this strong makes later copies of its packet redundant
NOISE_SNR_BELOW_DB = -3.0  # rssi - snr reads the noise floor only on copies this weak
NOISE_BUCKET_S = 3600
REPEAT_EXAMPLES = 3
# meshmap_mqtt: a gateway downlinking a packet from MQTT keeps the envelope's hop_start and
# hop_limit (MQTT.cpp onReceiveProto) and rebroadcasts it like any relay, one hop down, under
# its own relay byte. The envelope's hop_limit already counts the origin -> uplink path, so the
# downlink gateway's own copy shows one hop used or more. Each via-MQTT packet's entry copy (the
# earliest with the most hops left) with one hop used names the gateway itself: the origin
# uplinked its own packet. More hops is the gateway or a relay upstream of it. An entry point
# with at least MQTT_GATEWAY_HIGH_PACKETS such packets via a byte that resolves to a node is
# `high` confidence; one such packet, or packets from at least MQTT_GATEWAY_MIN_ORIGINS origins,
# `medium`; any other `low`. No hops used is non-standard: a gateway that does not decrement.
MQTT_BUCKET_S = 3600
MQTT_GATEWAY_HIGH_PACKETS = 2
MQTT_GATEWAY_MIN_ORIGINS = 2
MQTT_GATEWAY_NOTE = "the gateway"
MQTT_UPSTREAM_NOTE = "the gateway, or upstream of it"
MQTT_NONSTANDARD_NOTE = "no hops used: a gateway that doesn't decrement, or non-standard firmware"
MQTT_REINJECTION_NOTE = (
    "the same relay byte carried the packet twice at the same hop limit: MQTT delivered it"
    " twice, or the gateway retransmitted its own copy (e.g. after a missed implicit ACK)"
)
MQTT_IGNORE_NOTE = (
    "a node with lora.ignore_mqtt drops via-MQTT packets (Router.cpp), so a neighbour that never"
    " relays MQTT traffic may simply have that set"
)
# meshmap_mobility: a node's hourly median SNR (RSSI on a saturated link). Hours with fewer than
# MOBILITY_MIN_FRAMES frames are left out; fewer than MOBILITY_MIN_HOURS left is `unknown`. Its
# drift is the larger of the medians' spread and the trend's change across them (slope times the
# hours from the first counted bucket to the last). A drift within STATIONARY_SPREAD_DB is
# `stationary`, above MOBILE_SPREAD_DB `mobile`, and in between `drifting`, as is a change in the
# fewest hops its own packets took between buckets with at least MOBILITY_MIN_FRAMES of them.
# A consistent trend outweighs scatter: with at least MOBILITY_TREND_MIN_BUCKETS counted buckets,
# a trend change of at least MOBILITY_TREND_DB whose linear fit has an R² of at least
# MOBILITY_TREND_R2 is `drifting` whatever the drift.
# Signal confidence: `low` from fewer than MOBILITY_THIN_BUCKETS counted buckets, else `medium`
# with the drift inside MOBILITY_UNCERTAIN_DB or on a change of hops alone, else `high`.
MOBILITY_BUCKET_S = 3600
MOBILITY_MIN_FRAMES = 3
MOBILITY_MIN_HOURS = 2
STATIONARY_SPREAD_DB = 3.0
MOBILE_SPREAD_DB = 10.0
MOBILITY_UNCERTAIN_DB = (2.5, 4.0)  # above the first, up to the second
MOBILITY_THIN_BUCKETS = 4
MOBILITY_TREND_MIN_BUCKETS = 5
MOBILITY_TREND_DB = 2.0
MOBILITY_TREND_R2 = 0.6
SILENT_AFTER_S = 7200  # not heard for this long before the window's end: say so
FIXED_ROLES = frozenset({"ROUTER", "ROUTER_LATE", "CLIENT_BASE"})
FIXED_ROLE_NOTE = "fixed role: likely propagation (e.g. diurnal)"
# The final verdict when only the signal changed: `drifting` and `mobile` need a position, a hop
# change or a sustained ground speed behind them, since a signal alone cannot tell a moved node
# from changing propagation. Every verdict the signal decides alone is at most medium confidence.
SIGNAL_VARYING = "signal varying"
# Nodes the operator declares fixed (`known_fixed`, and KNOWN_FILE beside the database: a JSON
# object of node id to a free-text note). Their verdict is DECLARED_FIXED, and a signal change
# is propagation variation, never drift or movement. Nothing is ever written to the file.
KNOWN_FILE = "meshmap-known.json"
DECLARED_FIXED = "fixed (declared)"
# Declared-fixed nodes as reference links: an undeclared node whose counted bucket medians rise
# and fall with a declared node's (Pearson r of at least PROPAGATION_MIN_R over at least
# PROPAGATION_MIN_SHARED_BUCKETS buckets both counted) is likely seeing the same propagation.
# The caveat cites them; a drifting or mobile verdict then drops one confidence step. Never
# raises confidence.
PROPAGATION_MIN_R = 0.7
PROPAGATION_MIN_SHARED_BUCKETS = 4
SIGNAL_ONLY_NOTE = (
    "its signal alone says mobile; with no position, hop change or sustained ground speed"
    " behind it, that is signal variation, not movement"
)
# A flat signal: at least MOBILITY_FLAT_MIN_BUCKETS counted buckets, R² under MOBILITY_FLAT_R2
# and drift_db at most MOBILITY_FLAT_DB. It outweighs reported ground speeds.
MOBILITY_FLAT_MIN_BUCKETS = 4
MOBILITY_FLAT_R2 = 0.3
MOBILITY_FLAT_DB = 2.0
# A ground speed counts only when sustained: a median above SPEED_SUSTAINED_M_S over at least
# SPEED_MIN_FIXES fixes that report one. A still GPS receiver reports jitter as speed.
SPEED_MIN_FIXES = 3
SPEED_SUSTAINED_M_S = 1.0
SPEED_JITTER_NOTE = "GPS speed reports inconsistent with a flat signal (likely jitter)"
# Positions at this precision or coarser are cells of hundreds of metres or more.
COARSE_PRECISION_BITS = 16
# meshmap_reach: band edges (km) for the distance from us to each sender heard directly.
REACH_BANDS_KM = (10.0, 40.0)
REACH_BANDS_MI = (6.0, 25.0)
REACH_BANDS = {"km": REACH_BANDS_KM, "mi": REACH_BANDS_MI}
METRES_PER_UNIT = {"km": 1000.0, "mi": 1609.344}
REACH_MODES = ("origin", "direct")
REACH_MODE_LABELS = {
    "origin": "origin reach: packets that reached us via the mesh, by their origin's distance",
    "direct": "direct reach: frames heard straight from their sender, by its distance",
}
REACH_MODE_NOTES = {
    "origin": "origin mode: each packet (sender, packet id) that reached us over LoRa, any hops,"
    " not via MQTT, counts once at its first copy's hour, by its origin's distance; hops are the"
    " fewest any copy took; senders are the origins",
    "direct": "direct mode: frames heard directly (no hops used, not via MQTT): the sender"
    " transmitted each to us; a relayed copy says nothing of how far its sender reaches",
}
REACH_MAX_BANDS = 8
# Positions. A node moved when two of its fixes lie further apart than their precision
# uncertainties plus POSITION_SLACK_M, the wander of a still GPS receiver's fixes.
POSITION_SLACK_M = 30.0
SAME_CELL_NOTE = "same or adjacent precision cell"  # distance_uncertainty_m >= distance_m
# Distances from us, unless precise_distances, are rounded to DISTANCE_STEP units (km or mi)
# with an uncertainty of at least that, rounded up to it: enough to place a node in a band,
# too coarse to locate our node from several distances. fspl comes from the coarse figures.
DISTANCE_STEP = 0.5
FSPL_WITHIN_NOTE = "distance within its uncertainty"  # then no fspl at all
LOC_MANUAL = 1  # meshtastic_Position_LocSource LOC_MANUAL: set by hand
# A fix time this far after we received it (or after the NodeDB snapshot) is a sender clock
# running ahead: ages count from the receive (snapshot) time instead.
CLOCK_AHEAD_S = 600
EARTH_RADIUS_M = 6_371_008.8  # mean Earth radius
METRES_PER_DEGREE = math.pi * EARTH_RADIUS_M / 180
SPEED_OF_LIGHT_M_S = 299_792_458.0
DRIFT_CAVEAT = (
    "a change of a few dB over hours fits slow movement and equally a fixed node under changing"
    " propagation (temperature, humidity, foliage, traffic, a nearby transmitter); SNR alone"
    " cannot tell them apart"
)
# Nominal LoRa demodulation floor (SNR, dB) by spreading factor, from Semtech's datasheets.
DECODE_FLOOR_DB = {7: -7.5, 8: -10.0, 9: -12.5, 10: -15.0, 11: -17.5, 12: -20.0}
# CRC-failed frames (rx_corrupt): a good copy within CORRUPT_WINDOW_S that differs in at most
# CORRUPT_MAX_ERROR_FRACTION of the compared bits, with every other packet's best copy at least
# CORRUPT_RUNNER_UP_FACTOR times as far, is the frame's packet.
CORRUPT_WINDOW_S = 60.0
CORRUPT_MAX_ERROR_FRACTION = 0.125
CORRUPT_RUNNER_UP_FACTOR = 2
CORRUPT_BUCKET_S = 3600
# Hours of frames before a corrupt query's end that per-node relay SNR baselines read (0: the
# whole database); a node's own SNR does not depend on the window asked about.
CORRUPT_BASELINE_HOURS = 48.0
CORRUPT_BASELINE_MAX_HOURS = 8760.0
BURST_DENSE_BITS = 3  # error bits in one LoRa block that make a burst on their own
CORRUPT_TIERS = ("matched", "unverified", "header_error", "no_bytes")
CORRUPT_PATTERNS = ("burst", "scattered", "mixed", "clean")

_NO_SESSION_NOTE = (
    "no session row yet, so our own node and the modem settings are unknown (every self flag "
    "is false)"
)


class MeshMapError(Exception):
    """The database cannot be opened, read or queried; the message says why and what to do."""


class SchemaVersionError(MeshMapError):
    """A meshmap database with a schema version other than the one this build reads."""


# ---------- opening ---------------------------------------------------------


def resolve_db(db: str | os.PathLike[str] | None = None) -> Path:
    """`db`, else `$MESHTASTIC_MCP_MESHMAP_DB`, else meshtasticd's default; a directory means
    the `meshmap.db` inside it, as meshtasticd's `MeshMap: DBPath` does."""
    raw = db or os.environ.get(DB_ENV) or DEFAULT_DB
    path = Path(raw).expanduser()
    return path / DB_FILENAME if path.is_dir() else path


def _owner_group(path: Path) -> str | None:
    try:
        import grp

        return grp.getgrgid(path.stat().st_gid).gr_name
    except (ImportError, KeyError, OSError):
        return None


def _permission_error(path: Path, detail: str) -> MeshMapError:
    group = _owner_group(path) or "meshtasticd"
    return MeshMapError(
        f"cannot read {path} ({detail}). meshtasticd owns it: add this user to its group "
        f"(sudo usermod -aG {group} $USER, then log in again) so the file, its -wal and -shm "
        f"files and their directory are readable, or copy it with "
        f"`sudo sqlite3 {path} '.backup /tmp/meshmap.db'` and pass that path as db"
    )


def _authorize(
    action: int, arg1: str | None, arg2: str | None, _db: str | None, _src: str | None
) -> int:
    if action in _ALLOWED_ACTIONS:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_PRAGMA:
        name = (arg1 or "").lower()
        if name in _INFO_PRAGMAS or (name in _READ_PRAGMAS and arg2 is None):
            return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


_ALLOWED_ACTIONS = frozenset(
    {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}
)
# Pragmas whose argument names a table or index, and pragmas that are reads only without a value.
_INFO_PRAGMAS = frozenset({"table_info", "table_xinfo", "index_list", "index_info", "index_xinfo"})
_READ_PRAGMAS = frozenset({"user_version", "page_count", "page_size"})


def _open_raw(path: Path) -> sqlite3.Connection:
    if not path.exists():
        raise MeshMapError(
            f"no meshmap database at {path}. Enable it in meshtasticd's config.yaml "
            f"(MeshMap: Enabled: true), or pass db / set {DB_ENV} to a copy"
        )
    if not os.access(path, os.R_OK):
        raise _permission_error(path, "permission denied")
    uri = f"file:{quote(str(path))}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=BUSY_TIMEOUT_S, check_same_thread=False)
    except sqlite3.OperationalError as exc:
        raise _permission_error(path, str(exc)) from exc
    return conn


def _schema_version(conn: sqlite3.Connection, path: Path) -> int:
    try:
        conn.execute("PRAGMA query_only=ON")
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    except sqlite3.OperationalError as exc:
        if "unable to open" in str(exc) or "readonly" in str(exc):
            raise _permission_error(path, str(exc)) from exc
        raise MeshMapError(f"cannot read {path}: {exc}") from exc
    except sqlite3.DatabaseError as exc:
        raise MeshMapError(f"{path} is not a meshmap database ({exc})") from exc
    if version == 0 or "rx_frame" not in tables:
        raise MeshMapError(
            f"{path} is not a meshmap database (user_version {version}, "
            f"{'no rx_frame table' if 'rx_frame' not in tables else 'no schema version'})"
        )
    columns = {r[1] for r in conn.execute("PRAGMA table_info(rx_frame)")}
    missing = (
        [m for v in range(2, version + 1) if (m := SCHEMA_MARKERS[v]) and m not in columns]
        if version in SCHEMA_MARKERS
        else None
    )
    if missing is None or missing:
        raise SchemaVersionError(
            f"{path} has meshmap schema v{version}"
            f"{' without rx_frame.' + ', '.join(missing) if missing else ''}; this"
            f" meshtastic-mcp reads v1 to v{SCHEMA_VERSION}. A file missing those columns, or"
            f" a v{SCHEMA_VERSION + 1}, comes from a pre-release MeshMap build: move it aside and"
            " let meshtasticd collect a fresh one. Otherwise upgrade meshtastic-mcp"
        )
    return version


def open_db(db: str | os.PathLike[str] | None = None) -> MeshMap:
    """Open the database read-only, with `query_only`, a busy timeout and the read authorizer."""
    path = resolve_db(db)
    conn = _open_raw(path)
    try:
        version = _schema_version(conn, path)
        conn.set_authorizer(_authorize)
    except BaseException:
        conn.close()
        raise
    conn.row_factory = sqlite3.Row
    return MeshMap(conn, path, version)


def resolve_dbs(
    dbs: str | os.PathLike[str] | Iterable[str | os.PathLike[str]] | None,
) -> list[Path]:
    """Databases to read together: each entry a file, or a directory meaning every
    meshmap*.db in it; none, `resolve_db`'s one. Duplicates count once."""
    if dbs is None or isinstance(dbs, str | os.PathLike):
        entries: list[Any] = [] if dbs is None else [dbs]
    else:
        entries = list(dbs)
    if not entries:
        return [resolve_db(None)]
    out: list[Path] = []
    for entry in entries:
        path = Path(entry).expanduser()
        if path.is_dir():
            found = sorted(p for p in path.glob(MERGE_GLOB) if p.is_file())
            if not found:
                raise MeshMapError(f"no {MERGE_GLOB} in {path}")
            out.extend(found)
        else:
            out.append(path)
    return list(dict.fromkeys(p.resolve() for p in out))


# The tables a merge copies, and the columns of rx_frame it leaves out (reach needs neither
# payloads nor CRC-failed frames, traceroutes or remote reports).
MERGE_GLOB = "meshmap*.db"
_MERGE_TABLES = ("session", "node", "nodedb", "position", "rx_frame", "noise")
_MERGE_SKIP = {"rx_frame": {"payload"}}


def open_merged(dbs: Iterable[str | os.PathLike[str]]) -> MeshMap:
    """Several databases of one node read as one, in memory: each packet (sender, packet_id)
    keeps the copies of the database that heard it first, NodeDB and node rows the newest
    (`updated_at`, `last_heard`), positions and sessions every distinct one. `sources` gives
    each database's span. Only `reach` reads a merge."""
    paths = list(dbs)
    opened = [open_db(p) for p in paths]
    try:
        first: dict[tuple[int, int], tuple[int, int]] = {}
        for i, m in enumerate(opened):
            for r in m._rows(
                "SELECT sender, packet_id, MIN(rx_time_ms) FROM rx_frame GROUP BY sender, packet_id"
            ):
                key = (r[0], r[1])
                if key not in first or r[2] < first[key][0]:
                    first[key] = (r[2], i)
        mem = sqlite3.connect(":memory:", check_same_thread=False)
        for r in opened[0]._rows("SELECT name, sql FROM sqlite_master WHERE type = 'table'"):
            if r[0] not in _MERGE_TABLES:
                mem.execute(r[1])  # left empty
        for table in _MERGE_TABLES:
            have = [(m, [c[1] for c in m._rows(f"PRAGMA table_info({table})")]) for m in opened]
            have = [
                (m, [c for c in cols if c not in _MERGE_SKIP.get(table, ())]) for m, cols in have
            ]
            widest = max((cols for _, cols in have), key=len)
            if not widest:
                continue
            mem.execute(f"CREATE TABLE {table}({', '.join(widest)})")
            rows: dict[Any, tuple[Any, ...]] = {}
            for i, (m, cols) in enumerate(have):
                if not cols:
                    continue
                pick = [c if c in cols else "NULL" for c in widest]
                for r in m._rows(f"SELECT {', '.join(pick)} FROM {table}"):
                    row = tuple(r)
                    if table == "rx_frame":
                        sender, pid = row[widest.index("sender")], row[widest.index("packet_id")]
                        if first[(sender, pid)][1] == i:
                            rows[len(rows)] = row
                    elif table in ("nodedb", "node"):
                        num = row[widest.index("nodenum")]
                        newest = widest.index("updated_at" if table == "nodedb" else "last_heard")
                        old = rows.get(num)
                        if old is None or (row[newest] or 0) >= (old[newest] or 0):
                            rows[num] = row
                    elif table == "position":
                        rows.setdefault((row[0], row[1]), row)
                    else:
                        rows.setdefault(row, row)
            marks = ", ".join("?" * len(widest))
            mem.executemany(f"INSERT INTO {table} VALUES ({marks})", rows.values())
        version = max(m.version for m in opened)  # the union holds the newest file's columns
        mem.execute(f"PRAGMA user_version={version}")
        mem.commit()
        mem.execute("PRAGMA query_only=ON")
        mem.set_authorizer(_authorize)
        mem.row_factory = sqlite3.Row
        merged = MeshMap(mem, opened[0].path, version)
        merged.label = " + ".join(str(m.path) for m in opened)
        merged.sources = [m.span() for m in opened]
    finally:
        for m in opened:
            m.close()
    return merged


def run_merged(
    fn: Callable[[MeshMap], dict[str, Any]],
    dbs: str | os.PathLike[str] | Iterable[str | os.PathLike[str]] | None = None,
) -> dict[str, Any]:
    """Run one analysis on `dbs` read together (`resolve_dbs`); one database is opened as is."""
    paths = resolve_dbs(dbs)
    with open_db(paths[0]) if len(paths) == 1 else open_merged(paths) as mm:
        return fn(mm)


# ---------- helpers ---------------------------------------------------------


def node_id(nodenum: int | None) -> str | None:
    return None if nodenum is None else f"!{nodenum & 0xFFFFFFFF:08x}"


def iso_ms(ms: int | None) -> str | None:
    """Epoch ms as an ISO 8601 UTC time, or None."""
    if ms is None:
        return None
    t = datetime.fromtimestamp(ms / 1000, tz=UTC).isoformat(timespec="milliseconds")
    return t.replace("+00:00", "Z")


def _enum_name(enum: Any, value: int | None) -> str | None:
    if value is None:
        return None
    try:
        return str(enum.Name(value))
    except (ValueError, AttributeError):
        return str(value)


def role_name(role: int | None) -> str | None:
    from meshtastic.protobuf import config_pb2

    return _enum_name(config_pb2.Config.DeviceConfig.Role, role)


def location_source_name(source: int | None) -> str | None:
    from meshtastic.protobuf import mesh_pb2

    return _enum_name(mesh_pb2.Position.LocSource, source)


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in metres between two points in degrees, on a sphere of
    EARTH_RADIUS_M."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(a)))


def precision_uncertainty_m(precision_bits: int | None, latitude: float) -> float:
    """How far a position sent at `precision_bits` can lie from the true one, in metres.

    As the firmware truncates it (PositionPrecision.cpp, truncateCoordinate): it keeps the top
    p bits of latitude_i and longitude_i (units of 1e-7 degree) and moves the point to the middle
    of that cell, so each axis is off by at most half a cell, 2^(31 - p) * 1e-7 degrees. This is
    the half-diagonal of the cell at `latitude`. NULL, 0 or 32 and above is full precision: 0."""
    if precision_bits is None or not 0 < precision_bits < 32:
        return 0.0
    half = 2 ** (31 - precision_bits) * 1e-7 * METRES_PER_DEGREE
    return math.hypot(half, half * math.cos(math.radians(latitude)))


def fspl_db(distance_m: float, frequency_mhz: float) -> float:
    """Free-space path loss, 20 log10(4 pi d f / c), in dB."""
    return 20 * math.log10(4 * math.pi * distance_m * frequency_mhz * 1e6 / SPEED_OF_LIGHT_M_S)


def hw_model_name(hw: int | None) -> str | None:
    from meshtastic.protobuf import mesh_pb2

    return _enum_name(mesh_pb2.HardwareModel, hw)


def _preset_name(preset: int | None) -> str | None:
    from meshtastic.protobuf import config_pb2

    return _enum_name(config_pb2.Config.LoRaConfig.ModemPreset, preset)


def _region_name(region: int | None) -> str | None:
    from meshtastic.protobuf import config_pb2

    return _enum_name(config_pb2.Config.LoRaConfig.RegionCode, region)


def stats(values: list[float]) -> dict[str, Any] | None:
    """`{n, mean, median, min, max}` rounded to 0.01, or None for no values."""
    if not values:
        return None
    return {
        "n": len(values),
        "mean": round(statistics.fmean(values), 2),
        "median": round(statistics.median(values), 2),
        "min": round(min(values), 2),
        "max": round(max(values), 2),
    }


def _spread(values: list[float]) -> dict[str, Any] | None:
    """`stats` rounded to 0.1, with `stdev` (null for one value)."""
    if not values:
        return None
    return {
        "n": len(values),
        "mean": round(statistics.fmean(values), 1),
        "median": round(statistics.median(values), 1),
        "min": round(min(values), 1),
        "max": round(max(values), 1),
        "stdev": round(statistics.stdev(values), 1) if len(values) > 1 else None,
    }


def _transmitter(kind: str, key: int, resolver: _Resolver) -> dict[str, Any]:
    """A per-transmitter entry's identity: a direct sender, or a relay byte and its node."""
    if kind == "direct":
        return {
            "kind": kind,
            "nodenum": key,
            "node_id": node_id(key),
            "relay_byte": None,
            "resolved": key,
            "resolved_id": node_id(key),
            "method": "direct",
        }
    res = resolver.whole(key)
    return {
        "kind": kind,
        "nodenum": None,
        "node_id": None,
        "relay_byte": key,
        "resolved": res["resolved"],
        "resolved_id": res["resolved_id"],
        "method": res["method"],
    }


def snr_clusters(
    values: list[float], gap_db: float = CLUSTER_GAP_DB
) -> list[dict[str, Any]] | None:
    """Split SNRs at their widest gap when it is at least `gap_db`: two `{count, mean, min, max}`
    clusters, low first, or None when the values form one cluster."""
    ordered = sorted(values)
    if len(ordered) < 2:
        return None
    gap, i = max((ordered[k + 1] - ordered[k], k) for k in range(len(ordered) - 1))
    if gap < gap_db:
        return None
    return [
        {
            "count": len(part),
            "mean": round(statistics.fmean(part), 2),
            "min": round(min(part), 2),
            "max": round(max(part), 2),
        }
        for part in (ordered[: i + 1], ordered[i + 1 :])
    ]


LORA_CODING_RATES = (5, 6, 7, 8)  # the x of 4/x a LoRa header can carry


def lora_airtime_ms(
    payload_bytes: int,
    spread_factor: int,
    bandwidth_khz: float,
    coding_rate: int,
    preamble_symbols: int,
) -> float:
    """Time on air of one LoRa frame: explicit header, CRC on, low-data-rate optimization when a
    symbol lasts over 16 ms. `coding_rate` is the x in 4/x."""
    tsym = (2**spread_factor) / (bandwidth_khz * 1000.0) * 1000.0
    de = 1 if tsym > 16.0 else 0
    num = 8 * payload_bytes - 4 * spread_factor + 28 + 16
    payload_symbols = 8 + max(math.ceil(num / (4 * (spread_factor - 2 * de))) * coding_rate, 0)
    return (preamble_symbols + 4.25) * tsym + payload_symbols * tsym


def parse_nodenum(value: int | str) -> int:
    """A node number from an int, `!89abcdef`, `0x89abcdef` or a decimal string."""
    if isinstance(value, bool):
        raise MeshMapError(f"not a node number: {value!r}")
    try:
        if isinstance(value, int):
            num = value
        else:
            text = value.strip().lower()
            if text.startswith("!"):
                num = int(text[1:], 16)
            elif text.startswith("0x"):
                num = int(text, 16)
            else:
                num = int(text, 10)
    except ValueError as exc:
        raise MeshMapError(
            f"not a node number: {value!r} (use an integer, !89abcdef or 0x89abcdef)"
        ) from exc
    if not 0 <= num <= 0xFFFFFFFF:
        raise MeshMapError(f"node number out of range: {value!r}")
    return num


def parse_packet_id(value: int | str) -> int:
    """A packet id from an int, `0x...` or a decimal string."""
    if isinstance(value, bool):
        raise MeshMapError(f"not a packet id: {value!r}")
    try:
        if isinstance(value, int):
            num = value
        else:
            text = value.strip().lower()
            num = int(text, 16) if text.startswith("0x") else int(text, 10)
    except ValueError as exc:
        raise MeshMapError(f"not a packet id: {value!r} (use an integer or 0x...)") from exc
    if not 0 <= num <= 0xFFFFFFFF:
        raise MeshMapError(f"packet id out of range: {value!r}")
    return num


def _check_limit(limit: int, cap: int = MAX_LIMIT) -> None:
    if not 1 <= limit <= cap:
        raise MeshMapError(f"limit must be between 1 and {cap}, got {limit}")


def _cell(value: Any) -> Any:
    return value.hex() if isinstance(value, bytes | bytearray | memoryview) else value


_COMMENT = re.compile(r"\A\s*(?:--[^\n]*(?:\n|\Z)|/\*.*?\*/)", re.S)
_RELATIVE = re.compile(r"\A-?\s*(\d+(?:\.\d+)?)\s*([smhd])\Z", re.I)
_UNIT_MS = {"s": 1000, "m": 60_000, "h": 3_600_000, "d": 86_400_000}


def _first_keyword(sql: str) -> str:
    rest = sql
    while True:
        m = _COMMENT.match(rest)
        if not m:
            break
        rest = rest[m.end() :]
    word = re.match(r"\s*([A-Za-z]+)", rest)
    return word.group(1).lower() if word else ""


TimeArg = str | int | None


@dataclass
class Window:
    """A resolved analysis window: inclusive epoch-ms bounds (None: unbounded)."""

    since: TimeArg
    until: TimeArg
    start: int | None
    end: int | None
    notes: list[str] = field(default_factory=list)

    def params(self) -> tuple[int | None, int | None, int | None, int | None]:
        """Bind values for `_in_window()`."""
        return (self.start, self.start, self.end, self.end)


def _in_window(col: str = "rx_time_ms") -> str:
    return f"(? IS NULL OR {col} >= ?) AND (? IS NULL OR {col} <= ?)"


def _own(num: int, evidence: str, value: float | None) -> dict[str, Any]:
    """A candidate with its own SNR and where it came from."""
    return {
        "nodenum": num,
        "node_id": node_id(num),
        "evidence": evidence,
        "evidence_snr": None if value is None else round(value, 2),
    }


class _Resolver:
    """Names the node behind a one-byte relay byte from what the database holds.

    Evidence comes from the whole database, not the analysis window: a node's identity does
    not change with the window."""

    def __init__(self, mm: MeshMap) -> None:
        self.mm = mm
        self.our = mm.our_nodes
        self.our_bytes = frozenset(n & 0xFF for n in mm.our_nodes)
        self.info = mm.node_info()
        self.direct: dict[int, int] = {}
        self.direct_snr: dict[int, float] = {}
        for r in mm._rows(
            f"SELECT sender, COUNT(*), AVG(snr) FROM rx_frame WHERE {_DIRECT} GROUP BY sender"
        ):
            self.direct[r[0]] = r[1]
            if r[2] is not None:
                self.direct_snr[r[0]] = r[2]
        self.traceroute: dict[int, int] = defaultdict(int)
        # Per copy: (rx_time_ms, sender, packet_id) of a traceroute copy -> the node that sent it.
        self.copy_tx: dict[tuple[int, int, int], int] = {}
        self.copy_snr: dict[int, list[float]] = defaultdict(list)
        last: dict[tuple[int, int, int], tuple[int, int | None, float | None]] = {}
        for r in mm._rows(
            "SELECT f.rx_time_ms, f.sender, f.packet_id, f.relay_byte, h.nodenum, f.snr"
            " FROM rx_frame f"
            " JOIN remote_report r ON r.sender = f.sender AND r.packet_id = f.packet_id"
            "  AND r.rx_time_ms = f.rx_time_ms"
            " JOIN route_hop h ON h.sender = f.sender AND h.packet_id = f.packet_id"
            "  AND h.rx_time_ms = f.rx_time_ms"
            "  AND h.direction = (CASE WHEN r.request_id != 0 THEN 1 ELSE 0 END)"
            f" WHERE f.portnum = {TRACEROUTE_APP} AND f.hop_start > f.hop_limit"
            f" AND f.relay_byte IS NOT NULL AND f.relay_byte != 0"
            f" AND f.transport IN {LORA_TRANSPORTS}"  # _RF_LAST_HOP
            " ORDER BY f.rx_time_ms, f.sender, f.packet_id, h.idx"
        ):
            # A relay appends itself to the route it extends (route on a request, route_back on
            # a reply) before rebroadcasting; MeshMap pads a relay that did not with NULL. So the
            # last hop, when it ends in the copy's relay byte, sent us that copy.
            last[(r[0], r[1], r[2])] = (r[3], r[4], r[5])
        for key, (byte, node, snr) in last.items():
            if node is not None and node & 0xFF == byte and node not in self.our:
                self.traceroute[node] += 1
                self.copy_tx[key] = node
                if snr is not None:
                    self.copy_snr[node].append(snr)
        self._cache: dict[int, dict[str, Any]] = {}
        self._whole: dict[int, dict[str, Any]] = {}  # resolved over every copy in the database
        self._repeat_all: dict[int, dict[str, Any]] | None = None
        self.eliminated: set[int] = set()  # bytes split by elimination

    def notes(self, only: Iterable[int] | None = None) -> list[str]:
        """What a result built on this resolver must say about its splits, of the bytes in
        `only` when given."""
        eliminated = self.eliminated if only is None else self.eliminated & set(only)
        if not eliminated:
            return []
        names = ", ".join(f"0x{b:02x}" for b in sorted(eliminated))
        return [
            f"relay byte {names} split by elimination: a proven collision, two candidates and"
            " only one whose own SNR matches a cluster, so the other cluster went to the other"
            " candidate; a third transmitter not in NodeDB cannot be ruled out"
        ]

    def _candidates(self, byte: int) -> list[dict[str, Any]]:
        cands = []
        for num, info in self.info.items():
            if num & 0xFF != byte or num in self.our:
                continue
            cands.append(
                {
                    "nodenum": num,
                    "node_id": node_id(num),
                    "role": info["role"],
                    "role_name": role_name(info["role"]),
                    "traceroute_evidence": self.traceroute.get(num, 0),
                    "direct_evidence": self.direct.get(num, 0),
                    "hops_away": info["hops_away"],
                    "heard_rf": info["heard_rf"],
                }
            )
        cands.sort(
            key=lambda c: (
                -c["traceroute_evidence"],
                -c["direct_evidence"],
                c["hops_away"] if c["hops_away"] is not None else 99,
                c["nodenum"],
            )
        )
        return cands

    def _evidence_snrs(self, num: int) -> list[tuple[str, float]]:
        """How we hear `num` transmit, from copies proven to be its own: the mean SNR of the
        traceroute copies it relayed to us, then of its direct frames. NodeDB's snr and
        hops_away are last-packet values that change with routing, so they are never evidence."""
        out = []
        if self.copy_snr.get(num):
            out.append(("traceroute_copy", statistics.fmean(self.copy_snr[num])))
        if num in self.direct_snr:
            out.append(("direct_snr", self.direct_snr[num]))
        return out

    def _nodedb_tiebreak(self, num: int, mean: float) -> float:
        """How far a 0-hop node's NodeDB snr lies from `mean`: only breaks a tie between
        equally close candidates. Further out NodeDB's snr is the last relay's; never used."""
        info = self.info.get(num, {})
        if info.get("snr") is not None and info.get("hops_away") == 0:
            return abs(float(info["snr"]) - mean)
        return math.inf

    def _nearest(self, cands: list[dict[str, Any]], mean: float) -> dict[str, Any] | None:
        """The candidate whose own SNR lies nearest `mean`, within SPLIT_TOLERANCE_DB; on a tie
        the one whose 0-hop NodeDB snr is nearer. None when no candidate's own SNR is that close."""
        hits = [
            (abs(value - mean), self._nodedb_tiebreak(c["nodenum"], mean), c["nodenum"], src, value)
            for c in cands
            for src, value in self._evidence_snrs(c["nodenum"])
            if abs(value - mean) <= SPLIT_TOLERANCE_DB
        ]
        if not hits:
            return None
        _, _, num, source, value = min(hits)
        return _own(num, source, value)

    def _separated(self, cands: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
        """Each candidate's own SNR (traceroute copies first, else direct frames) when at least
        two candidates have one and every two lie at least SEPARATED_EVIDENCE_DB apart."""
        own = []
        for c in cands:
            evidence = self._evidence_snrs(c["nodenum"])
            if evidence:
                own.append(_own(c["nodenum"], *evidence[0]))
        if len(own) < 2:
            return None
        values = sorted(o["evidence_snr"] for o in own)
        if any(b - a < SEPARATED_EVIDENCE_DB for a, b in pairwise(values)):
            return None
        return own

    @staticmethod
    def _part(index: int, cluster: dict[str, Any], own: dict[str, Any]) -> dict[str, Any]:
        return {
            "cluster": index,
            **own,
            "copies": cluster["count"],
            "snr": {k: cluster[k] for k in ("mean", "min", "max")},
        }

    def _eliminate(
        self, cands: list[dict[str, Any]], clusters: list[dict[str, Any]]
    ) -> list[dict[str, Any]] | None:
        """For a proven collision with exactly two candidates: when only one candidate's own SNR
        lies within SPLIT_TOLERANCE_DB of a cluster's mean, and of one cluster only, give that
        cluster to it and the other cluster to the other candidate. None otherwise."""
        if len(cands) != 2:
            return None
        hits = [
            (abs(value - cluster["mean"]), index, c["nodenum"], source, value)
            for index, cluster in enumerate(clusters)
            for c in cands
            for source, value in self._evidence_snrs(c["nodenum"])
            if abs(value - cluster["mean"]) <= SPLIT_TOLERANCE_DB
        ]
        if len({h[2] for h in hits}) != 1 or len({h[1] for h in hits}) != 1:
            return None
        _, index, num, source, value = min(hits)
        other = next(c["nodenum"] for c in cands if c["nodenum"] != num)
        return [
            self._part(
                i,
                cluster,
                _own(num, source, value) if i == index else _own(other, "elimination", None),
            )
            for i, cluster in enumerate(clusters)
        ]

    @staticmethod
    def cluster_of(res: dict[str, Any], snr: float | None) -> int | None:
        """Which of `res`'s SNR clusters a copy at `snr` falls in; None without clusters. A copy
        with no SNR counts in the main cluster."""
        clusters = res.get("snr_clusters")
        if not clusters:
            return None
        if snr is None:
            return res["main_cluster"]
        return 0 if snr <= (clusters[0]["max"] + clusters[1]["min"]) / 2 else 1

    def attribute(
        self, res: dict[str, Any], snr: float | None, copy: tuple[int, int, int] | None = None
    ) -> tuple[int | None, bool, str | None]:
        """`(node, outlier, how)` for one copy via `res`'s byte, `copy` being its
        (rx_time_ms, sender, packet_id), first match wins:
        - a traceroute copy names its own sender (`how` traceroute_copy);
        - a split by elimination gives each cluster to its node;
        - the anchor takes the main cluster (every copy when the SNRs form one cluster);
        - with `nearest_evidence`, the candidate whose own SNR is nearest, within
          SPLIT_TOLERANCE_DB (`how` snr_nearest);
        - else the resolved node, with `outlier` set for a copy outside the main cluster."""
        node = None if copy is None else self.copy_tx.get(copy)
        if node is not None and node & 0xFF == res["relay_byte"]:
            return node, False, "traceroute_copy"
        index = self.cluster_of(res, snr)
        main = index is None or index == res["main_cluster"]
        parts = res["split_nodes"]
        if parts and index is not None and "elimination" in res["split"]:
            return parts[index]["nodenum"], False, None
        if main and res["anchor"]:
            return res["anchor"]["nodenum"], False, None
        if res["nearest_evidence"] and snr is not None:
            dist, num = min(
                (abs(snr - o["evidence_snr"]), o["nodenum"]) for o in res["nearest_evidence"]
            )
            if dist <= SPLIT_TOLERANCE_DB:
                return num, False, "snr_nearest"
        return res["resolved"], not main, None

    def resolve(
        self,
        byte: int,
        snrs: list[float] | None = None,
        repeats: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """`{relay_byte, resolved, resolved_id, method, candidates, possible_collision,
        collision_proven, repeat_in_packet, snr_clusters, main_cluster, split, split_nodes,
        our_byte}` for one relay byte; `snrs` (the copies' SNRs in the window) enables the
        cluster check and the split, and `repeats` (from `MeshMap._repeats`) proves a
        collision."""
        base = self._cache.get(byte)
        if base is None:
            cands = self._candidates(byte)
            resolved: int | None = None
            traced = [c for c in cands if c["traceroute_evidence"]]
            direct = [c for c in cands if c["direct_evidence"]]
            nodedb_direct = [c for c in cands if c["hops_away"] == 0 and c["heard_rf"]]
            if traced:
                method = "traceroute" if len(traced) == 1 else "ambiguous"
                resolved = traced[0]["nodenum"] if len(traced) == 1 else None
            elif direct:
                method = "direct_sender" if len(direct) == 1 else "ambiguous"
                resolved = direct[0]["nodenum"] if len(direct) == 1 else None
            elif len(nodedb_direct) == 1:
                method, resolved = "nodedb_direct", nodedb_direct[0]["nodenum"]
            elif len(cands) == 1:
                method, resolved = "sole_candidate", cands[0]["nodenum"]
            else:
                method = "ambiguous" if cands else "no_candidate"
            evidenced = sum(1 for c in cands if c["traceroute_evidence"] or c["direct_evidence"])
            base = self._cache[byte] = {
                "relay_byte": byte,
                "resolved": resolved,
                "resolved_id": node_id(resolved),
                "method": method,
                "candidates": cands,
                "_evidenced": evidenced,
                "our_byte": byte in self.our_bytes,
            }
        out = {k: v for k, v in base.items() if k != "_evidenced"}
        clusters = snr_clusters(snrs) if snrs else None
        out["snr_clusters"] = clusters
        out["repeat_in_packet"] = repeats
        out["collision_proven"] = repeats is not None
        out["possible_collision"] = (
            clusters is not None or base["_evidenced"] >= 2 or repeats is not None
        )
        cands = base["candidates"]
        main = 0
        out["main_cluster"] = None
        out["anchor"] = None
        out["nearest_evidence"] = self._separated(cands)
        out["split"] = None
        out["split_nodes"] = None
        if not snrs:
            return out
        if clusters is not None:
            # The larger cluster is the main one; on a tie, the stronger.
            out["main_cluster"] = main = 0 if clusters[0]["count"] > clusters[1]["count"] else 1
        # The anchor: the candidate whose own SNR matches the main cluster (every copy when the
        # SNRs form one cluster) sent it, proof of a collision or not.
        anchor = out["anchor"] = self._nearest(
            cands, clusters[main]["mean"] if clusters else statistics.fmean(snrs)
        )
        parts: list[dict[str, Any]] | None = None
        if clusters is not None and anchor and out["nearest_evidence"]:
            # Own SNRs far apart: the other cluster goes to the candidate nearest it, if another.
            other = self._nearest(
                [c for c in cands if c["nodenum"] != anchor["nodenum"]],
                clusters[1 - main]["mean"],
            )
            mine = {o["nodenum"] for o in out["nearest_evidence"]}
            if other and other["nodenum"] in mine and anchor["nodenum"] in mine:
                owners = {main: anchor, 1 - main: other}
                parts = [self._part(i, c, owners[i]) for i, c in enumerate(clusters)]
        if parts is None and clusters is not None and repeats is not None:
            parts = self._eliminate(cands, clusters)
            if parts is not None:
                self.eliminated.add(byte)
        if parts is not None:
            out["split"] = "+".join(sorted({p["evidence"] for p in parts}))
            out["split_nodes"] = parts
        owner = parts[main] if parts is not None else anchor
        if owner is not None and out["resolved"] != owner["nodenum"]:
            out["resolved"], out["resolved_id"] = owner["nodenum"], owner["node_id"]
            elim = owner["evidence"] == "elimination"
            out["method"] = "snr_split_by_elimination" if elim else "snr_anchor"
        return out

    def whole(self, byte: int) -> dict[str, Any]:
        """`byte` resolved over every copy in the database, for a single copy's row."""
        res = self._whole.get(byte)
        if res is None:
            snrs = [
                r[0]
                for r in self.mm._rows(
                    f"SELECT snr FROM rx_frame WHERE {_RELAYED} AND relay_byte = ?"
                    " AND snr IS NOT NULL",
                    (byte,),
                )
            ]
            if self._repeat_all is None:
                self._repeat_all = self.mm._repeats(self.mm.window(None, None))
            res = self._whole[byte] = self.resolve(byte, snrs, self._repeat_all.get(byte))
        return res

    def short(
        self, byte: int, copy: tuple[int, int, int] | None = None, snr: float | None = None
    ) -> dict[str, Any]:
        """The resolution without candidates or SNR clusters, for one copy's row: `copy`
        (rx_time_ms, sender, packet_id) and `snr` attribute it as links do."""
        r = self.whole(byte)
        out = {k: r[k] for k in ("relay_byte", "resolved", "resolved_id", "method", "our_byte")}
        node, _, how = self.attribute(r, snr, copy)
        if node != r["resolved"] or how:
            out.update(resolved=node, resolved_id=node_id(node), method=how or r["method"])
        return out


# ---------- CRC-failed frames -----------------------------------------------

# The radio header (PacketHeader in firmware src/mesh/RadioInterface.h), little-endian: to, from,
# id, flags, channel hash, next_hop, relay_node. flags: bits 0-2 hop_limit, bit 3 want_ack,
# bit 4 via_mqtt, bits 5-7 hop_start.
_PACKET_HEADER = struct.Struct("<IIIBBBB")
_FLAGS_BYTE, _RELAY_BYTE = 12, 15
# Bits a relay may change between copies of one packet: hop_limit, next_hop and relay_node.
# Everything else in the header, and the encrypted payload byte for byte, is the same in every
# copy, so a good copy predicts every other bit of a corrupt one.
_HEADER_MASK = b"\xff" * 12 + b"\xf8"


def _good_frame(r: sqlite3.Row) -> tuple[bytes, bytes]:
    """A good copy's whole frame rebuilt from its header columns and `payload`, and the mask of
    the bits every copy of its packet shares (the channel hash only when the row has it)."""
    hop_start = r["hop_start"] or 0  # NULL: a pre-2.3 sender, whose header carries 0
    flags = (
        (hop_start << 5) & 0xE0 | (0x08 if r["want_ack"] else 0) | (0x10 if r["via_mqtt"] else 0)
    )
    channel = r["channel_hash"]
    header = _PACKET_HEADER.pack(
        r["destination"] & 0xFFFFFFFF,
        r["sender"] & 0xFFFFFFFF,
        r["packet_id"] & 0xFFFFFFFF,
        flags,
        (channel or 0) & 0xFF,
        0,
        0,
    )
    payload = bytes(r["payload"])
    mask = _HEADER_MASK + bytes((0x00 if channel is None else 0xFF, 0, 0)) + b"\xff" * len(payload)
    return header + payload, mask


def _set_bits(diff: bytes) -> list[int]:
    """Offsets of the set bits in `diff`: byte * 8 + bit, bit 0 the least significant."""
    return [b * 8 + k for b, v in enumerate(diff) if v for k in range(8) if v >> k & 1]


@dataclass(frozen=True)
class LoraLayout:
    """When each bit of a frame is on air, in LoRa explicit-header framing.

    The preamble lasts `preamble_symbols` + 4.25 symbols. Block 0 is 8 symbols at CR 4/8 and
    carries SF-2 nibbles: the 5 header nibbles, then the first SF-7 payload nibbles. Each later
    block is 4+CR symbols (`coding_rate`, the x in 4/x) and carries SF-2*DE nibbles, DE being
    low data rate optimisation (symbols over 16 ms). Each byte goes low nibble first. The
    interleaver spreads a block's nibbles over all its symbols, so a block is the resolution."""

    spread_factor: int
    bandwidth_khz: float
    coding_rate: int
    preamble_symbols: int

    @classmethod
    def of(cls, session: dict[str, Any] | None) -> LoraLayout | None:
        if session is None:
            return None
        return cls(
            session["spread_factor"],
            session["bandwidth_khz"],
            session["coding_rate"],
            session["preamble_symbols"],
        )

    @property
    def symbol_ms(self) -> float:
        return float(2**self.spread_factor / self.bandwidth_khz)

    @property
    def ldro(self) -> int:
        return 1 if self.symbol_ms > 16.0 else 0

    @property
    def block_ms(self) -> float:
        """A block after the first."""
        return self.coding_rate * self.symbol_ms

    def block_of_bit(self, bit: int) -> int:
        """The block carrying frame bit `bit` (byte * 8 + bit, bit 0 least significant)."""
        nibble = bit // 8 * 2 + (1 if bit % 8 >= 4 else 0)
        first = max(self.spread_factor - 7, 0)
        if nibble < first:
            return 0
        return 1 + (nibble - first) // (self.spread_factor - 2 * self.ldro)

    def block_span_ms(self, block: int) -> tuple[float, float]:
        """A block's start and end, in ms from the start of the frame's preamble."""
        start = (self.preamble_symbols + 4.25) * self.symbol_ms
        if block == 0:
            return start, start + 8 * self.symbol_ms
        start += (8 + (block - 1) * self.coding_rate) * self.symbol_ms
        return start, start + self.block_ms


def error_pattern(block_bits: dict[int, int]) -> str:
    """`burst`: the errored blocks form one run of consecutive blocks, at least 2 long or with
    at least BURST_DENSE_BITS error bits; `scattered`: single-bit errors in blocks none of which
    are adjacent; `mixed` otherwise; `clean` with no errors."""
    if not block_bits:
        return "clean"
    runs: list[list[int]] = []
    for block in sorted(block_bits):
        if runs and block == runs[-1][-1] + 1:
            runs[-1].append(block)
        else:
            runs.append([block])
    if len(runs) == 1 and (len(runs[0]) >= 2 or sum(block_bits.values()) >= BURST_DENSE_BITS):
        return "burst"
    if all(len(run) == 1 for run in runs) and all(v == 1 for v in block_bits.values()):
        return "scattered"
    return "mixed"


def _packet_ref(sender: int, packet_id: int) -> dict[str, Any]:
    return {
        "sender": sender,
        "sender_id": node_id(sender),
        "packet_id": packet_id,
        "packet_id_hex": f"0x{packet_id:08x}",
    }


def _header_as_read(raw: bytes) -> dict[str, Any]:
    to, frm, pid, flags, channel, next_hop, relay = _PACKET_HEADER.unpack_from(raw)
    return {
        "to": to,
        "to_id": node_id(to),
        "from": frm,
        "from_id": node_id(frm),
        "packet_id": pid,
        "packet_id_hex": f"0x{pid:08x}",
        "hop_start": flags >> 5,
        "hop_limit": flags & 0x07,
        "want_ack": bool(flags & 0x08),
        "via_mqtt": bool(flags & 0x10),
        "channel_hash": channel,
        "next_hop_byte": next_hop,
        "relay_byte": relay,
    }


def _declare_fixed(e: dict[str, Any], note: str | None, source: str) -> None:
    """Make a mobility entry DECLARED_FIXED: its signal change is propagation variation, never
    drift or movement. Its evidence and signal fields stay."""
    e["declared_fixed"] = {"note": note, "source": source}
    caveat = "declared fixed" + (f" ({note})" if note else "")
    if e["spread_db"] is not None:
        unit = "RSSI" if e["metric"] == "rssi" else "SNR"
        caveat += (
            f"; {unit} varied {e['spread_db']:g} dB over {e['covered_h']:g} h: propagation"
            " variation"
        )
    e.update(verdict=DECLARED_FIXED, basis="declared", confidence="high", caveat=caveat)


def _moves_with_declared(entries: list[dict[str, Any]]) -> None:
    """Cite the declared-fixed nodes each undeclared, changing node's signal moves with
    (PROPAGATION_*): `moves_with` [{id, r, shared_buckets}], strongest first, and a caveat."""

    def medians(e: dict[str, Any]) -> dict[int, float]:
        return {b["start_ms"]: b["median"] for b in e["buckets"] if b["counted"]}

    refs = [(e["id"], medians(e)) for e in entries if e["declared_fixed"] is not None]
    if not refs:
        return
    for e in entries:
        # Declared nodes are "fixed (declared)"; a change their fixes show is not propagation.
        if e["basis"] == "position" or e["verdict"] not in (SIGNAL_VARYING, "drifting", "mobile"):
            continue
        mine = medians(e)
        found = []
        for ref_id, ref in refs:
            shared = sorted(set(mine) & set(ref))
            if len(shared) < PROPAGATION_MIN_SHARED_BUCKETS:
                continue
            try:
                r = statistics.correlation([mine[t] for t in shared], [ref[t] for t in shared])
            except statistics.StatisticsError:  # a constant series has no correlation
                continue
            if r >= PROPAGATION_MIN_R:
                found.append({"id": ref_id, "r": round(r, 2), "shared_buckets": len(shared)})
        if not found:
            continue
        found.sort(key=lambda m: (-m["r"], m["id"]))
        e["moves_with"] = found
        cited = ", ".join(f"{m['id']} (declared fixed), r={m['r']:g}" for m in found)
        e["caveat"] = "; ".join(
            filter(None, [e["caveat"], f"likely propagation: moves with {cited}"])
        )
        if e["verdict"] in ("drifting", "mobile"):
            e["confidence"] = {"high": "medium", "medium": "low"}.get(
                e["confidence"], e["confidence"]
            )


class MeshMap:
    """An open, read-only meshmap database. Use `open_db`, ideally as a context manager."""

    def __init__(self, conn: sqlite3.Connection, path: Path, version: int) -> None:
        self.conn = conn
        self.path = path
        self.label = str(path)  # the `db` results name: this path, or a merge's paths
        self.sources: list[dict[str, Any]] | None = None  # the databases a merge read
        self.version = version
        self.sessions: list[dict[str, Any]] = self._load_sessions()
        self.our_nodes: frozenset[int] = frozenset(s["our_nodenum"] for s in self.sessions)
        self._session_starts_ms = [s["started_at"] * 1000 for s in self.sessions]
        self._newest: int | None = None
        self._newest_read = False
        self._info: dict[int, dict[str, Any]] | None = None
        # A v1 database written before MeshMap kept CRC-failed frames lacks both.
        self.tables = frozenset(
            r[0] for r in self._rows("SELECT name FROM sqlite_master WHERE type = 'table'")
        )
        self.has_corrupt = "rx_corrupt" in self.tables
        frame_columns = {r[1] for r in self._rows("PRAGMA table_info(rx_frame)")}
        self.has_payload = "payload" in frame_columns
        # rx_frame.cr, the coding rate each LoRa copy's header carried, came after payload.
        self.cr_column = "cr" if "cr" in frame_columns else "NULL AS cr"
        # Schema v2: the chip's frequency error estimate per frame, in both frame tables.
        self.has_fei = "fei_hz" in frame_columns
        self.fei_column = "fei_hz" if self.has_fei else "NULL AS fei_hz"
        # Schema v3: RSSI sampled during each frame's airtime, and the noise table of all samples.
        self.has_rssi_samples = "rssi_n" in frame_columns
        self.rssi_sample_columns = ", ".join(
            c if self.has_rssi_samples else f"NULL AS {c}" for c in RSSI_SAMPLE_COLUMNS
        )
        self.has_noise = "noise" in self.tables
        # Positions: the position table as MeshMap writes it, and NodeDB's stored positions.
        self.has_positions = "position" in self.tables and any(
            r[1] == "packet_id" for r in self._rows("PRAGMA table_info(position)")
        )
        self.has_nodedb_positions = any(
            r[1] == "precision_bits" for r in self._rows("PRAGMA table_info(nodedb)")
        )
        self._nodedb_fixes: dict[int, sqlite3.Row] | None = None
        self._relay_bytes: dict[tuple[int, int], frozenset[int]] = {}
        self._corrupt: dict[tuple[int, float, float], dict[str, Any]] = {}
        self._nodedb_cache: frozenset[int] | None = None
        self._channel_cache: frozenset[int] | None = None

    def __enter__(self) -> MeshMap:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self.conn.close()

    # ---- plumbing

    def _arm(self, limit_s: float) -> None:
        deadline = time.monotonic() + limit_s
        self.conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 10_000)

    def _rows(
        self, sql: str, params: tuple[Any, ...] = (), *, limit_s: float = ANALYSIS_TIME_LIMIT_S
    ) -> Iterator[sqlite3.Row]:
        self._arm(limit_s)
        try:
            yield from self.conn.execute(sql, params)
        except sqlite3.OperationalError as exc:
            if "interrupted" in str(exc):
                raise MeshMapError(
                    f"stopped after {limit_s:g} s; narrow since/until, or analyse a snapshot"
                ) from exc
            raise MeshMapError(f"query failed: {exc}") from exc

    def _one(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Row:
        return next(self._rows(sql, params))

    def _load_sessions(self) -> list[dict[str, Any]]:
        out = []
        for r in self._rows("SELECT * FROM session ORDER BY started_at"):
            s = dict(r)
            s["our_node_id"] = node_id(s["our_nodenum"])
            s["modem_preset_name"] = _preset_name(s["modem_preset"])
            s["region_name"] = _region_name(s["region"])
            out.append(s)
        return out

    def session_at(self, rx_time_ms: int) -> dict[str, Any] | None:
        """The session in effect at a frame; frames before the first session get the first."""
        if not self.sessions:
            return None
        i = bisect_right(self._session_starts_ms, rx_time_ms) - 1
        return self.sessions[max(i, 0)]

    def frame_airtime_ms(self, rx_time_ms: int, size: int, cr: int | None = None) -> float | None:
        """Time on air from the session's SF, bandwidth and preamble, at coding rate 4/`cr`
        (the copy's own, from its LoRa header) when that is 5-8, else the session's."""
        s = self.session_at(rx_time_ms)
        if s is None:
            return None
        return lora_airtime_ms(
            size + HEADER_BYTES,
            s["spread_factor"],
            s["bandwidth_khz"],
            cr if cr in LORA_CODING_RATES else s["coding_rate"],
            s["preamble_symbols"],
        )

    def copy_airtime_ms(
        self, rx_time_ms: int, size: int, recorded: int | None, cr: int | None = None
    ) -> float | None:
        """A copy's airtime: `rx_frame.airtime_ms` when meshtasticd wrote it, else computed at
        the copy's `rx_frame.cr` when known, else the session's coding rate."""
        if recorded is not None:
            return float(recorded)
        return self.frame_airtime_ms(rx_time_ms, size, cr)

    def corrupt_airtime_ms(self, rx_time_ms: int, size: int, recorded: int | None) -> float | None:
        """A CRC-failed frame's airtime; its `size` counts the whole frame, header included."""
        return self.copy_airtime_ms(rx_time_ms, size - HEADER_BYTES, recorded)

    def newest_ms(self) -> int | None:
        """The newest frame's rx time: relative window bounds count back from it."""
        if not self._newest_read:
            self._newest = self._one("SELECT MAX(rx_time_ms) FROM rx_frame")[0]
            self._newest_read = True
        return self._newest

    def span(self) -> dict[str, Any]:
        """This database's path, frame count and first and last frame times."""
        r = self._one("SELECT COUNT(*), MIN(rx_time_ms), MAX(rx_time_ms) FROM rx_frame")
        return {
            "db": str(self.path),
            "frames": r[0],
            "first_ms": r[1],
            "last_ms": r[2],
            "first_iso": iso_ms(r[1]),
            "last_iso": iso_ms(r[2]),
        }

    def _time_ms(self, value: TimeArg, name: str, notes: list[str]) -> int | None:
        if value is None:
            return None
        if isinstance(value, bool):
            raise MeshMapError(f"{name} must be a time, got {value!r}")
        if isinstance(value, int | float):
            return int(value)
        text = value.strip()
        if re.fullmatch(r"\d+", text):
            return int(text)
        rel = _RELATIVE.match(text)
        if rel:
            newest = self.newest_ms()
            notes.append(
                f"{name} {text!r} counts back from the newest frame "
                f"({iso_ms(newest) or 'none yet'}), not from now"
            )
            if newest is None:
                return None
            return int(newest - float(rel.group(1)) * _UNIT_MS[rel.group(2).lower()])
        try:
            dt = datetime.fromisoformat(text)
        except ValueError as exc:
            raise MeshMapError(
                f"{name} must be relative (-2h, -30m, -1d), ISO 8601 or epoch ms; got {text!r}"
            ) from exc
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
            notes.append(f"{name} {text!r} has no zone; read as UTC")
        return int(dt.timestamp() * 1000)

    def window(self, since: TimeArg = None, until: TimeArg = None) -> Window:
        """Resolve `since`/`until` into inclusive epoch-ms bounds."""
        notes: list[str] = []
        start = self._time_ms(since, "since", notes)
        end = self._time_ms(until, "until", notes)
        if start is not None and end is not None and start > end:
            raise MeshMapError(f"since ({iso_ms(start)}) is after until ({iso_ms(end)})")
        return Window(since, until, start, end, notes)

    def _notes(self, w: Window | None = None) -> list[str]:
        notes = [] if self.sessions else [_NO_SESSION_NOTE]
        return notes + (w.notes if w is not None else [])

    def _header(self, w: Window) -> dict[str, Any]:
        return {
            "db": self.label,
            "schema_version": self.version,
            "since": w.since,
            "until": w.until,
            "window_start_ms": w.start,
            "window_end_ms": w.end,
            "window_start_iso": iso_ms(w.start),
            "window_end_iso": iso_ms(w.end),
        }

    def node_info(self) -> dict[int, dict[str, Any]]:
        """Every nodenum the database knows, from `nodedb` ahead of `node`, plus
        traceroute hops: `{role, hw_model, long_name, short_name, hops_away, heard_rf, snr,
        nodedb_last_heard_ms}`. Our own node is included: its nodedb row carries our names."""
        if self._info is not None:
            return self._info
        empty = {
            "role": None,
            "hw_model": None,
            "long_name": None,
            "short_name": None,
            "hops_away": None,
            "heard_rf": None,
            "snr": None,
            "nodedb_last_heard_ms": None,
        }
        info: dict[int, dict[str, Any]] = {}
        for r in self._rows(
            "SELECT nodenum FROM route_hop WHERE nodenum IS NOT NULL GROUP BY nodenum"
        ):
            info[r[0]] = dict(empty)
        for r in self._rows("SELECT nodenum, role, hw_model FROM node"):
            entry = info.setdefault(r[0], dict(empty))
            entry.update(role=r[1], hw_model=r[2])
        for r in self._rows(
            "SELECT nodenum, long_name, short_name, hw_model, role, hops_away, heard_rf, snr,"
            " last_heard FROM nodedb"
        ):
            entry = info.setdefault(r["nodenum"], dict(empty))
            for key in ("long_name", "short_name", "hops_away", "snr"):
                entry[key] = r[key]
            # NULL is "NodeDB never stamped this node"; 0 means the same, not 1970.
            entry["nodedb_last_heard_ms"] = r["last_heard"] * 1000 if r["last_heard"] else None
            entry["heard_rf"] = bool(r["heard_rf"])
            for key in ("role", "hw_model"):
                if r[key] is not None:
                    entry[key] = r[key]
        self._info = info
        return info

    # ---- positions

    def _fixes(self, w: Window) -> dict[int, list[sqlite3.Row]]:
        """Each node's position rows received in `w`, oldest first."""
        out: dict[int, list[sqlite3.Row]] = defaultdict(list)
        if not self.has_positions:
            return out
        for r in self._rows(
            f"SELECT * FROM position WHERE {_in_window()} ORDER BY rx_time_ms, packet_id",
            w.params(),
        ):
            out[r["nodenum"]].append(r)
        return out

    def _nodedb_fix(self, num: int) -> sqlite3.Row | None:
        """NodeDB's stored position for `num`, if it has one."""
        if self._nodedb_fixes is None:
            self._nodedb_fixes = {}
            if self.has_nodedb_positions:
                for r in self._rows(
                    "SELECT nodenum, latitude_i, longitude_i, altitude, position_time,"
                    " location_source, precision_bits, updated_at FROM nodedb"
                    " WHERE latitude_i IS NOT NULL AND longitude_i IS NOT NULL"
                    " AND NOT (latitude_i = 0 AND longitude_i = 0)"
                ):
                    self._nodedb_fixes[r["nodenum"]] = r
        return self._nodedb_fixes.get(num)

    def _ref_ms(self, w: Window) -> int | None:
        """The time positions' ages count from: the window's end, else the newest frame."""
        return w.end if w.end is not None else self.newest_ms()

    def _fix(self, r: sqlite3.Row, ref_ms: int | None) -> dict[str, Any]:
        """A `position` or `nodedb` row as degrees, with its precision, source and age. A fix
        time more than CLOCK_AHEAD_S after the receive time (NodeDB: the snapshot's) is a clock
        running ahead: `clock_ahead`, and the age counts from that time instead."""
        lat = r["latitude_i"] * 1e-7
        columns = r.keys()  # a sqlite3.Row's `in` tests values, not columns
        from_position = "packet_id" in columns
        rx_ms = r["rx_time_ms"] if from_position else None
        fix_s = r["pos_time"] if from_position else r["position_time"]
        fix_ms = fix_s * 1000 if fix_s else None
        known_ms = rx_ms if from_position else r["updated_at"]
        ahead = (
            fix_ms is not None and known_ms is not None and fix_ms > known_ms + CLOCK_AHEAD_S * 1000
        )
        seen = rx_ms if rx_ms is not None else known_ms if ahead else fix_ms
        return {
            "source": "position" if from_position else "nodedb",
            "latitude": round(lat, 7),
            "longitude": round(r["longitude_i"] * 1e-7, 7),
            "altitude": r["altitude"],
            "precision_bits": r["precision_bits"],
            "uncertainty_m": round(precision_uncertainty_m(r["precision_bits"], lat), 1),
            "location_source": r["location_source"],
            "location_source_name": location_source_name(r["location_source"]),
            "ground_speed": r["ground_speed"] if from_position else None,
            "rx_time_ms": rx_ms,
            "fix_time_ms": fix_ms,
            "clock_ahead": ahead,
            "age_s": None if seen is None or ref_ms is None else round((ref_ms - seen) / 1000, 1),
        }

    def _position(
        self, num: int | None, fixes: dict[int, list[sqlite3.Row]], ref_ms: int | None
    ) -> dict[str, Any] | None:
        """A node's latest position: its newest position row in the window, else NodeDB's.
        Our own node has only NodeDB's."""
        if num is None:
            return None
        rows = [] if num in self.our_nodes else fixes.get(num, [])
        if rows:
            return self._fix(rows[-1], ref_ms)
        stored = self._nodedb_fix(num)
        return None if stored is None else self._fix(stored, ref_ms)

    def _our_position(self, ref_ms: int | None) -> dict[str, Any] | None:
        """Our node's NodeDB position, as of the session in effect at `ref_ms`."""
        num = self._our_node(ref_ms) if ref_ms is not None else None
        for n in [num, *sorted(self.our_nodes)]:
            if n is not None and self._nodedb_fix(n) is not None:
                return self._position(n, {}, ref_ms)
        return None

    @staticmethod
    def _distance(a: dict[str, Any] | None, b: dict[str, Any] | None) -> dict[str, Any]:
        """`{distance_m, distance_uncertainty_m, distance_note}` between two positions; nulls
        without both. An uncertainty at least the distance puts the two in the same or adjacent
        precision cells: the distance only says they are within the uncertainty."""
        if a is None or b is None:
            return {"distance_m": None, "distance_uncertainty_m": None, "distance_note": None}
        d = round(haversine_m(a["latitude"], a["longitude"], b["latitude"], b["longitude"]), 1)
        u = round(a["uncertainty_m"] + b["uncertainty_m"], 1)
        return {
            "distance_m": d,
            "distance_uncertainty_m": u,
            "distance_note": SAME_CELL_NOTE if u and u >= d else None,
        }

    @staticmethod
    def _path_loss(d: float | None, u: float | None, freq: float | None) -> dict[str, Any]:
        """`fspl_db` over `d` when its uncertainty `u` is under half of it; `fspl_db_range`, the
        loss at d - u (at least 1 m) and at d + u, when u is from half of d up to d; neither once
        u reaches d, when the distance only bounds how far apart the two are (`fspl_note`)."""
        none = {"fspl_db": None, "fspl_db_range": None, "fspl_note": None}
        if d is None or u is None or not freq or not (d or u):
            return none
        if u >= d:
            return {**none, "fspl_note": FSPL_WITHIN_NOTE}
        if u < d / 2:
            return {**none, "fspl_db": round(fspl_db(d, freq), 1)}
        near, far = round(fspl_db(max(d - u, 1.0), freq), 1), round(fspl_db(d + u, freq), 1)
        return {**none, "fspl_db_range": [near, far]}

    def _describe(self, num: int) -> dict[str, Any]:
        i = self.node_info().get(num, {})
        return {
            "role": i.get("role"),
            "role_name": role_name(i.get("role")),
            "hw_model": i.get("hw_model"),
            "hw_model_name": hw_model_name(i.get("hw_model")),
            "long_name": i.get("long_name"),
            "short_name": i.get("short_name"),
            "nodedb_last_heard_ms": i.get("nodedb_last_heard_ms"),
        }

    def _our_node(self, rx_time_ms: int) -> int | None:
        s = self.session_at(rx_time_ms)
        return None if s is None else int(s["our_nodenum"])

    # ---- analyses

    def summary(self) -> dict[str, Any]:
        tables = {t: self._one(f"SELECT COUNT(*) FROM {t}")[0] for t in TABLES if t in self.tables}
        span = self._one("SELECT MIN(rx_time_ms), MAX(rx_time_ms) FROM rx_frame")
        by_state = dict.fromkeys(DECODED_STATES.values(), 0)
        for r in self._rows("SELECT decoded, COUNT(*) FROM rx_frame GROUP BY decoded"):
            by_state[DECODED_STATES.get(r[0], str(r[0]))] = r[1]
        ours = sorted(self.our_nodes)
        is_self = f"sender IN ({','.join('?' * len(ours))})" if ours else "0"
        senders = self._one(
            f"SELECT COUNT(DISTINCT sender) FROM rx_frame WHERE NOT ({is_self})", tuple(ours)
        )[0]
        self_frames = (
            self._one(f"SELECT COUNT(*) FROM rx_frame WHERE {is_self}", tuple(ours))[0]
            if self.sessions
            else None
        )
        first, last = span[0], span[1]
        return {
            "db": str(self.path),
            "schema_version": self.version,
            "sessions": self.sessions,
            "our_nodenums": ours,
            "first_rx_ms": first,
            "last_rx_ms": last,
            "first_rx_iso": iso_ms(first),
            "last_rx_iso": iso_ms(last),
            "span_hours": None if first is None else round((last - first) / 3_600_000, 2),
            "tables": tables,
            "frames_by_decoded": by_state,
            "senders": senders,
            "self_frames": self_frames,
            "notes": self._notes() + self._corrupt_notes(),
        }

    def _corrupt_notes(self) -> list[str]:
        if not self.has_corrupt:
            return [
                "no rx_corrupt table: this database predates MeshMap keeping CRC-failed frames,"
                " so meshmap_corrupt has nothing to read"
            ]
        if not self.has_payload:
            return ["rx_frame has no payload column, so no CRC-failed frame can be matched"]
        return []

    def nodes(
        self, since: TimeArg = None, until: TimeArg = None, limit: int = DEFAULT_LIMIT
    ) -> dict[str, Any]:
        _check_limit(limit)
        w = self.window(since, until)
        nodes: dict[int, dict[str, Any]] = {}
        for r in self._rows(
            "SELECT sender, SUM(via_mqtt = 0) AS originated,"
            f" SUM(via_mqtt = 1 AND {_RF_LAST_HOP}) AS mqtt,"
            f" SUM(via_mqtt = 0 AND {_RF_LAST_HOP}) AS rf,"
            " MIN(rx_time_ms) AS first_ms, MAX(rx_time_ms) AS last_ms,"
            " SUM(decoded = 2) AS failures"
            f" FROM rx_frame WHERE {_in_window()} GROUP BY sender",
            w.params(),
        ):
            if r["sender"] in self.our_nodes:
                continue
            nodes[r["sender"]] = {
                "nodenum": r["sender"],
                "node_id": node_id(r["sender"]),
                **self._describe(r["sender"]),
                "first_heard_ms": r["first_ms"],
                "last_heard_ms": r["last_ms"],
                "frames_originated": r["originated"],
                "via_mqtt_frames": r["mqtt"],
                "_rf": r["rf"],
                "mqtt_only": False,
                "direct": {"count": 0, "snr": None, "rssi": None},
                "decode_failures": r["failures"],
                "packets": 0,
                "undecoded_packets": 0,
                "all_undecoded": False,
                "hop_starts": [],
                "pre_2_3": False,
            }
        for r in self._rows(
            f"SELECT sender, hop_start FROM rx_frame WHERE via_mqtt = 0 AND {_in_window()}"
            " GROUP BY sender, hop_start ORDER BY sender, hop_start",
            w.params(),
        ):
            n = nodes.get(r["sender"])
            if n is not None:
                n["hop_starts"].append(r["hop_start"])
                n["pre_2_3"] = n["pre_2_3"] or r["hop_start"] is None
        for r in self._rows(
            "SELECT sender, MAX(decoded = 1) AS any_decoded FROM rx_frame"
            f" WHERE {_in_window()} GROUP BY sender, packet_id",
            w.params(),
        ):
            n = nodes.get(r["sender"])
            if n is not None:
                n["packets"] += 1
                n["undecoded_packets"] += not r["any_decoded"]
        snr: dict[int, list[float]] = defaultdict(list)
        rssi: dict[int, list[float]] = defaultdict(list)
        count: dict[int, int] = defaultdict(int)
        for r in self._rows(
            f"SELECT sender, snr, rssi FROM rx_frame WHERE {_DIRECT} AND {_in_window()}",
            w.params(),
        ):
            count[r["sender"]] += 1
            if r["snr"] is not None:
                snr[r["sender"]].append(r["snr"])
            if r["rssi"] is not None:
                rssi[r["sender"]].append(r["rssi"])
        resolver = _Resolver(self)
        tx, span, _, mqtt = self._transmitted(w, resolver)
        through = self._mqtt_gateways(w, resolver, tx.keys())["origins"]
        for num in tx.keys() - nodes.keys():
            # A relay we heard but whose own packets never reached us: still a neighbour.
            nodes[num] = {
                "nodenum": num,
                "node_id": node_id(num),
                **self._describe(num),
                "first_heard_ms": span[num][0],
                "last_heard_ms": span[num][1],
                "frames_originated": 0,
                "via_mqtt_frames": 0,
                "_rf": 0,
                "mqtt_only": False,
                "direct": {"count": 0, "snr": None, "rssi": None},
                "decode_failures": 0,
                "packets": 0,
                "undecoded_packets": 0,
                "all_undecoded": False,
                "hop_starts": [],
                "pre_2_3": False,
            }
        hops = self._origin_hops(w)
        fixes, ref = self._fixes(w), self._ref_ms(w)
        for num, n in nodes.items():
            n["position"] = self._position(num, fixes, ref)
            n["direct"] = {"count": count[num], "snr": stats(snr[num]), "rssi": stats(rssi[num])}
            n["all_undecoded"] = n["packets"] > 0 and n["undecoded_packets"] == n["packets"]
            heard = tx.get(num, Counter())
            n["neighbour"] = bool(heard)
            n["transmitted"] = dict(sorted(heard.items()))
            n["relayed_copies"] = sum(heard.values()) - heard["direct"]
            n["via_mqtt_copies"] = mqtt.get(num, 0)
            rf = self._rf_evidence(num, n.pop("_rf"), bool(heard))
            n["mqtt_only"] = n["via_mqtt_frames"] > 0 and rf is None
            n["mqtt_gateways"] = through[num]["gateway_ids"] if num in through else []
            n["origin_hops"] = hops.get(num, [])
        ranked = sorted(nodes.values(), key=lambda n: (-n["frames_originated"], n["nodenum"]))
        notes = self._notes(w)
        only = sum(n["mqtt_only"] for n in nodes.values())
        if only:
            notes.append(
                f"{only} node{'s' if only != 1 else ''} seen only via MQTT (mqtt_only): a"
                " gateway downlinked every frame we heard from it, we never heard it transmit"
                " and NodeDB never heard it over RF, so it is not known to be on our RF mesh;"
                " mqtt_gateways names the entry point it came through"
            )
        notes += _mqtt_note(sum(mqtt.values()))
        dark = sum(1 for n in ranked if n["all_undecoded"])
        if dark:
            notes.append(
                f"all_undecoded for {dark} of {len(ranked)} senders: no copy of their packets"
                " decoded through any relay, so a channel or key we do not share (or PKI direct"
                " messages), not a weak link; frames failing CRC go to rx_corrupt, never rx_frame"
            )
        return {
            **self._header(w),
            "total": len(ranked),
            "truncated": len(ranked) > limit,
            "nodes": ranked[:limit],
            "notes": notes,
        }

    def _transmitted(
        self, w: Window, resolver: _Resolver
    ) -> tuple[
        dict[int, Counter[str]], dict[int, list[int]], dict[int, list[float]], dict[int, int]
    ]:
        """Per node, the LoRa frames in `w` it transmitted to us, by how we know: `direct` (its
        own, no hops used, not via MQTT) or the relay-byte method that named it as a copy's
        relay, a via-MQTT gateway's rebroadcast included (outliers left out); the epoch ms of
        the first and last; their SNRs, its own; and how many carried via_mqtt."""
        rows = list(
            self._rows(
                "SELECT sender, packet_id, rx_time_ms, hop_start, hop_limit, relay_byte, snr,"
                f" via_mqtt FROM rx_frame WHERE {_RF_LAST_HOP} AND {_in_window()}",
                w.params(),
            )
        )
        resolved = _resolve_bytes(rows, resolver, self._repeats(w))
        counts: dict[int, Counter[str]] = defaultdict(Counter)
        span: dict[int, list[int]] = {}
        snrs: dict[int, list[float]] = defaultdict(list)
        mqtt: dict[int, int] = defaultdict(int)
        for r in rows:
            hs, hl, t = r["hop_start"], r["hop_limit"], r["rx_time_ms"]
            if hs is not None and hs == hl and not r["via_mqtt"]:
                node, how = r["sender"], "direct"
            elif _relayed(r):
                res = resolved.get(r["relay_byte"]) or resolver.resolve(r["relay_byte"])
                found, outlier, by = resolver.attribute(
                    res, r["snr"], (t, r["sender"], r["packet_id"])
                )
                if found is None or outlier:
                    continue
                node, how = found, by or res["method"]
            else:
                continue
            if node in self.our_nodes:
                continue
            counts[node][how] += 1
            mqtt[node] += r["via_mqtt"]
            first, last = span.get(node, (t, t))
            span[node] = [min(first, t), max(last, t)]
            if r["snr"] is not None:
                snrs[node].append(r["snr"])
        return counts, span, snrs, mqtt

    def _origin_hops(self, w: Window) -> dict[int, list[int]]:
        """Per sender, the hop counts its own packets took to reach us over LoRa in `w`."""
        out: dict[int, list[int]] = defaultdict(list)
        for r in self._rows(
            "SELECT sender, hop_start - hop_limit AS hops FROM rx_frame"
            f" WHERE hop_start IS NOT NULL AND hop_limit IS NOT NULL"
            f" AND {_ORIGIN_RF} AND {_in_window()}"
            " GROUP BY sender, hops ORDER BY sender, hops",
            w.params(),
        ):
            out[r["sender"]].append(r["hops"])
        return out

    def links(
        self, since: TimeArg = None, until: TimeArg = None, limit: int = DEFAULT_LIMIT
    ) -> dict[str, Any]:
        _check_limit(limit)
        w = self.window(since, until)
        resolver = _Resolver(self)
        repeats = self._repeats(w)
        links: dict[tuple[Any, ...], dict[str, Any]] = {}

        def add(
            key: tuple[Any, ...],
            base: dict[str, Any],
            snr_db: float | None,
            at_ms: int,
            copy: tuple[int, int, int] | None = None,
            mqtt: bool = False,
        ) -> None:
            link = links.get(key)
            if link is None:
                link = links[key] = {
                    **base,
                    "samples": 0,
                    "via_mqtt_copies": 0,
                    "_snr": [],
                    "first_seen_ms": at_ms,
                    "last_seen_ms": at_ms,
                }
            link["samples"] += 1
            link["via_mqtt_copies"] += mqtt
            link.setdefault("_copies", []).append((snr_db, at_ms, copy, mqtt))
            if snr_db is not None:
                link["_snr"].append(snr_db)
            link["first_seen_ms"] = min(link["first_seen_ms"], at_ms)
            link["last_seen_ms"] = max(link["last_seen_ms"], at_ms)

        for r in self._rows(
            f"SELECT sender, snr, rx_time_ms FROM rx_frame WHERE {_DIRECT} AND {_in_window()}",
            w.params(),
        ):
            if r["sender"] in self.our_nodes:
                continue
            dst = self._our_node(r["rx_time_ms"])
            add(
                ("direct", r["sender"], dst),
                self._link("direct", r["sender"], dst),
                r["snr"],
                r["rx_time_ms"],
            )

        for r in self._rows(
            "SELECT relay_byte, snr, rx_time_ms, sender, packet_id, via_mqtt FROM rx_frame"
            f" WHERE {_RELAYED} AND relay_byte != 0 AND {_in_window()}",
            w.params(),
        ):
            dst = self._our_node(r["rx_time_ms"])
            key = ("relay", r["relay_byte"], dst)
            base = (
                {}
                if key in links
                else {**self._link("relay", None, dst), "relay_byte": r["relay_byte"]}
            )
            add(
                key,
                base,
                r["snr"],
                r["rx_time_ms"],
                (r["rx_time_ms"], r["sender"], r["packet_id"]),
                bool(r["via_mqtt"]),
            )

        seen: set[tuple[Any, ...]] = set()
        for path in self._paths(w):
            prev = path["origin"]
            for hop in path["hops"]:
                node = hop["nodenum"]
                if prev is not None and node is not None and prev != node:
                    sample = (path["trip"], path["direction"], prev, node)
                    if sample not in seen:
                        seen.add(sample)
                        add(
                            ("traceroute", prev, node),
                            self._link("traceroute", prev, node),
                            hop["snr_db"],
                            path["rx_time_ms"],
                        )
                prev = node

        out = []
        keys = (
            "method",
            "candidates",
            "possible_collision",
            "collision_proven",
            "repeat_in_packet",
            "snr_clusters",
            "anchor",
            "nearest_evidence",
            "split",
            "split_nodes",
            "our_byte",
        )
        for link in links.values():
            snrs = link.pop("_snr")
            copies = link.pop("_copies")
            if link["evidence"] != "relay":
                link["snr"] = stats(snrs)
                out.append(link)
                continue
            res = resolver.resolve(link["relay_byte"], snrs, repeats.get(link["relay_byte"]))
            # A split byte is two links, one per node, each with its own copies.
            # A traceroute copy names its own transmitter, so a part may be such copies alone.
            parts: dict[int | None, list[tuple[float | None, int, str | None, bool]]] = defaultdict(
                list
            )
            for snr_db, at_ms, ref, mqtt in copies:
                src, _, how = resolver.attribute(res, snr_db, ref)
                parts[src].append((snr_db, at_ms, how, mqtt))
            for src, mine in sorted(parts.items(), key=lambda kv: -len(kv[1])):
                part = dict(link, **{k: res[k] for k in keys})
                hows = {how for _, _, how, _ in mine}
                if None not in hows:
                    # Only copies its own route or SNR named: say how, not how the byte resolved.
                    part["method"] = (
                        "traceroute_copy" if hows == {"traceroute_copy"} else "snr_nearest"
                    )
                part.update(
                    src=src,
                    src_id=node_id(src),
                    src_self=False,
                    samples=len(mine),
                    via_mqtt_copies=sum(m for *_, m in mine),
                    first_seen_ms=min(t for _, t, _, _ in mine),
                    last_seen_ms=max(t for _, t, _, _ in mine),
                    snr=stats([v for v, _, _, _ in mine if v is not None]),
                )
                out.append(part)
        out.sort(key=lambda link: (-link["samples"], link["evidence"]))
        return {
            **self._header(w),
            "total": len(out),
            "truncated": len(out) > limit,
            "links": out[:limit],
            "notes": self._notes(w)
            + resolver.notes()
            + _mqtt_note(sum(link["via_mqtt_copies"] for link in out)),
        }

    def _link(self, evidence: str, src: int | None, dst: int | None) -> dict[str, Any]:
        return {
            "evidence": evidence,
            "src": src,
            "src_id": node_id(src),
            "src_self": src in self.our_nodes,
            "dst": dst,
            "dst_id": node_id(dst),
            "dst_self": dst is not None and dst in self.our_nodes,
        }

    def _paths(self, w: Window) -> Iterator[dict[str, Any]]:
        """Each direction of each traceroute copy as `{origin, hops, trip, ...}`, oldest first.

        A request's forward route starts at its sender; a reply's forward route at the reply's
        destination (the requester) and its return route at the reply's sender. `trip` names
        the journey a route describes, so a request copy and its reply share it.

        A decoded copy with no remote_report row had an empty payload, which only a request
        no relay has touched yet can have (a reply always carries the destination's SNR), so
        it is a request copy with no hops."""
        current: dict[str, Any] | None = None
        for r in self._rows(
            "SELECT r.rx_time_ms, r.sender, r.destination, r.packet_id, r.request_id,"
            " h.direction, h.idx, h.nodenum, h.snr_q4"
            " FROM remote_report r LEFT JOIN route_hop h"
            "  ON h.sender = r.sender AND h.packet_id = r.packet_id AND h.rx_time_ms = r.rx_time_ms"
            f" WHERE r.portnum = {TRACEROUTE_APP} AND {_in_window('r.rx_time_ms')}"
            " UNION ALL"
            " SELECT f.rx_time_ms, f.sender, f.destination, f.packet_id, 0, NULL, NULL, NULL, NULL"
            f" FROM rx_frame f WHERE f.portnum = {TRACEROUTE_APP} AND f.decoded = 1"
            f" AND {_in_window('f.rx_time_ms')} AND NOT EXISTS (SELECT 1 FROM remote_report r"
            "  WHERE r.sender = f.sender AND r.packet_id = f.packet_id"
            "  AND r.rx_time_ms = f.rx_time_ms)"
            " ORDER BY 1, 2, 4, 6, 7",
            (*w.params(), *w.params()),
        ):
            direction = r["direction"]
            key = (r["rx_time_ms"], r["sender"], r["packet_id"], direction)
            if current is None or current["_key"] != key:
                if current is not None:
                    yield current
                reply = r["request_id"] != 0
                if direction == 1:
                    origin, trip = r["sender"], (r["sender"], r["packet_id"])
                elif reply:
                    origin, trip = r["destination"], (r["destination"], r["request_id"])
                else:
                    origin, trip = r["sender"], (r["sender"], r["packet_id"])
                current = {
                    "_key": key,
                    "_row": dict(r),
                    "rx_time_ms": r["rx_time_ms"],
                    "direction": direction,
                    "origin": origin,
                    "trip": trip,
                    "hops": [],
                }
            if r["idx"] is not None:
                q4 = r["snr_q4"]
                current["hops"].append(
                    {"nodenum": r["nodenum"], "snr_db": None if q4 is None else q4 / 4}
                )
        if current is not None:
            yield current

    def _outbound(self, w: Window) -> dict[tuple[int, int], list[float]]:
        """How each neighbour heard us, from traceroutes: `{(neighbour, our node): [snr_db]}`.

        A route hop's SNR was measured by that hop's node, so a hop right after our node is
        the neighbour hearing us, as in our own request's first hop. Every copy of a request and
        of its reply repeats the hops measured so far, so each (trip, direction, prev, node)
        counts once: a node measures one reception of a trip from one previous hop."""
        out: dict[tuple[int, int], list[float]] = defaultdict(list)
        seen: set[tuple[Any, ...]] = set()
        for path in self._paths(w):
            prev = path["origin"]
            for hop in path["hops"]:
                node = hop["nodenum"]
                key = (path["trip"], path["direction"], prev, node)
                if (
                    prev in self.our_nodes
                    and node is not None
                    and hop["snr_db"] is not None
                    and key not in seen
                ):
                    seen.add(key)
                    out[(node, prev)].append(hop["snr_db"])
                prev = node
        return out

    def _observed(self, w: Window) -> dict[tuple[int, int], list[tuple[float | None, int]]]:
        """Links between other nodes from the traceroutes we overheard: `{(prev, node):
        [(snr_db, rx_time_ms)]}`, each the SNR `node` measured hearing `prev`. Both ends are
        full node numbers, neither ours (our own links are measured directly); a hop left
        unknown (NULL) breaks the chain on both its sides. Each (trip, direction, prev, node)
        counts once, as in `_outbound`. A to-and-back pair stays two entries."""
        out: dict[tuple[int, int], list[tuple[float | None, int]]] = defaultdict(list)
        seen: set[tuple[Any, ...]] = set()
        for path in self._paths(w):
            prev = path["origin"]
            for hop in path["hops"]:
                node = hop["nodenum"]
                key = (path["trip"], path["direction"], prev, node)
                if (
                    prev is not None
                    and node is not None
                    and prev != node
                    and prev not in self.our_nodes
                    and node not in self.our_nodes
                    and key not in seen
                ):
                    seen.add(key)
                    out[(prev, node)].append((hop["snr_db"], path["rx_time_ms"]))
                prev = node
        return out

    def _repeats(self, w: Window) -> dict[int, dict[str, Any]]:
        """`{relay_byte: {packets, examples}}` for each byte that relayed one packet twice.

        A node relays a packet once, so two copies of one packet via one byte prove that two
        nodes share it. A next-hop relay retransmits its own copy unchanged, so a repeat counts
        only when the copies' hop limits differ or none of them names a next hop. Via-MQTT
        copies prove nothing: MQTT can deliver one packet to a gateway twice, or the gateway
        retransmit its own copy, and each is relayed afresh."""
        groups: dict[tuple[int, int, int], list[sqlite3.Row]] = defaultdict(list)
        for r in self._rows(
            "WITH relayed AS (SELECT relay_byte, sender, packet_id, rx_time_ms, hop_limit,"
            f" next_hop_byte, snr FROM rx_frame WHERE {_RELAYED} AND via_mqtt = 0"
            f" AND relay_byte != 0 AND {_in_window()})"
            " SELECT * FROM relayed WHERE (relay_byte, sender, packet_id) IN"
            " (SELECT relay_byte, sender, packet_id FROM relayed"
            "  GROUP BY relay_byte, sender, packet_id HAVING COUNT(*) > 1)"
            " ORDER BY rx_time_ms",
            w.params(),
        ):
            groups[(r["relay_byte"], r["sender"], r["packet_id"])].append(r)
        out: dict[int, dict[str, Any]] = {}
        for (byte, sender, pid), copies in groups.items():
            if len({c["hop_limit"] for c in copies}) == 1 and any(
                c["next_hop_byte"] for c in copies
            ):
                continue  # may be one next-hop relay retransmitting
            e = out.setdefault(byte, {"packets": 0, "examples": []})
            e["packets"] += 1
            if len(e["examples"]) < REPEAT_EXAMPLES:
                e["examples"].append(
                    {
                        "sender": sender,
                        "sender_id": node_id(sender),
                        "packet_id": pid,
                        "packet_id_hex": f"0x{pid:08x}",
                        "snr": [c["snr"] for c in copies],
                        "hop_limit": [c["hop_limit"] for c in copies],
                        "dt_ms": copies[-1]["rx_time_ms"] - copies[0]["rx_time_ms"],
                    }
                )
        return out

    def relays(
        self, since: TimeArg = None, until: TimeArg = None, limit: int = DEFAULT_LIMIT
    ) -> dict[str, Any]:
        _check_limit(limit)
        w = self.window(since, until)
        resolver = _Resolver(self)
        repeats = self._repeats(w)
        relays: dict[int, dict[str, Any]] = {}
        unknown = no_airtime = 0
        airtime_known = bool(self.sessions)

        def entry(byte: int) -> dict[str, Any]:
            e = relays.get(byte)
            if e is None:
                e = relays[byte] = {
                    "relay_byte": byte,
                    "copies": 0,
                    "first_copies": 0,
                    "sole_copies": 0,
                    "redundant_copies": 0,
                    "redundant_after_strong": 0,
                    "self_echoes": 0,
                    "via_mqtt_copies": 0,
                    "traceroutes_appended": 0,
                    "traceroutes_not_appended": 0,
                    "_appended_by": set(),
                    "_delays": [],
                    "_snr": [],
                    "_hops": defaultdict(int),
                    "_timed": False,
                    "airtime_ms": None,
                    "redundant_airtime_ms": None,
                    "via_mqtt_airtime_ms": None,
                }
            return e

        def spend(e: dict[str, Any], key: str, airtime: float | None) -> None:
            if airtime is not None:
                e[key] = (e[key] or 0.0) + airtime

        rows = self._rows(
            "SELECT sender, packet_id, rx_time_ms, hop_start, hop_limit, relay_byte, snr, size,"
            f" airtime_ms, {self.cr_column}, via_mqtt FROM rx_frame WHERE {_RF_LAST_HOP}"
            f" AND {_in_window()} ORDER BY sender, packet_id, rx_time_ms",
            w.params(),
        )
        for (sender, _), group in groupby(rows, key=lambda r: (r["sender"], r["packet_id"])):
            copies = list(group)
            first_ms = copies[0]["rx_time_ms"]
            strong = False  # an earlier copy of this packet was at STRONG_SNR_DB or better
            for i, r in enumerate(copies):
                was_strong = strong
                strong = strong or (r["snr"] is not None and r["snr"] >= STRONG_SNR_DB)
                hs, hl = r["hop_start"], r["hop_limit"]
                if hs is None or hl is None or hs <= hl:
                    continue  # direct, or a pre-2.3 sender whose relay is unknown
                if not r["relay_byte"]:
                    unknown += 1
                    continue
                e = entry(r["relay_byte"])
                e["copies"] += 1
                e["via_mqtt_copies"] += r["via_mqtt"]
                airtime = self.copy_airtime_ms(r["rx_time_ms"], r["size"], r["airtime_ms"], r["cr"])
                airtime_known = airtime_known or airtime is not None
                no_airtime += airtime is None
                e["_timed"] = e["_timed"] or airtime is not None
                spend(e, "airtime_ms", airtime)
                if r["via_mqtt"]:
                    spend(e, "via_mqtt_airtime_ms", airtime)
                if r["snr"] is not None:
                    e["_snr"].append(r["snr"])
                e["_hops"][str(hl)] += 1
                if sender in self.our_nodes:
                    e["self_echoes"] += 1
                elif i == 0:
                    e["first_copies"] += 1
                    e["sole_copies"] += len(copies) == 1
                else:
                    e["redundant_copies"] += 1
                    e["redundant_after_strong"] += was_strong
                    e["_delays"].append(r["rx_time_ms"] - first_ms)
                    spend(e, "redundant_airtime_ms", airtime)

        for a in self._route_append(w).values():
            if a["appended"] is not None:
                e = entry(a["relay_byte"])
                e["traceroutes_appended" if a["appended"] else "traceroutes_not_appended"] += 1
                if a["node"] is not None:
                    e["_appended_by"].add(a["node"])
        out = []
        corrupt = self._corrupt_relay_counts(w)
        for e in relays.values():
            e["corrupt_copies"] = corrupt.pop(e["relay_byte"], 0)
            yes, no = e["traceroutes_appended"], e["traceroutes_not_appended"]
            e["traceroutes_appended_by"] = [node_id(n) for n in sorted(e.pop("_appended_by"))]
            e["route_append"] = (
                None if not yes + no else "mixed" if yes and no else "appends" if yes else "never"
            )
            heard = e["first_copies"] + e["redundant_copies"]
            delays = e.pop("_delays")
            snrs = e.pop("_snr")
            res = resolver.resolve(e["relay_byte"], snrs, repeats.get(e["relay_byte"]))
            e.update(res)
            e["outlier_copies"] = (
                res["snr_clusters"][1 - res["main_cluster"]]["count"]
                if res["snr_clusters"] and not res["split_nodes"]
                else 0
            )
            e["redundant_fraction"] = round(e["redundant_copies"] / heard, 3) if heard else None
            e["median_delay_ms"] = statistics.median(delays) if delays else None
            e["snr"] = stats(snrs)
            e["hop_limit_left"] = dict(sorted(e.pop("_hops").items()))
            timed = e.pop("_timed")
            for k in ("airtime_ms", "redundant_airtime_ms", "via_mqtt_airtime_ms"):
                if e[k] is not None:
                    e[k] = round(e[k], 1)
                elif timed:
                    e[k] = 0.0
            out.append(e)
        out.sort(
            key=lambda e: (
                -(e["redundant_airtime_ms"] or 0),
                -e["redundant_copies"],
                e["relay_byte"],
            )
        )
        notes = self._notes(w)
        if self.sessions and self.sessions[0]["started_at"] * 1000 > (
            self._one("SELECT MIN(rx_time_ms) FROM rx_frame")[0] or 0
        ):
            notes.append(
                "frames older than the first session row use its modem settings for airtime"
            )
        if airtime_known and no_airtime:
            notes.append(
                f"{no_airtime} relayed copies have no airtime_ms and no session row to compute"
                " it from; airtime leaves them out"
            )
        if any(e["route_append"] in ("never", "mixed") for e in out):
            notes.append(_NO_APPEND_NOTE)
        return {
            **self._header(w),
            "airtime_available": airtime_known,
            "unknown_relay_copies": unknown,
            "corrupt_copies_unlisted": sum(corrupt.values()),
            "total": len(out),
            "truncated": len(out) > limit,
            "relays": out[:limit],
            "notes": notes + resolver.notes() + _mqtt_note(sum(e["via_mqtt_copies"] for e in out)),
        }

    def traceroutes(
        self,
        since: TimeArg = None,
        until: TimeArg = None,
        limit: int = DEFAULT_LIMIT,
        unknown_only: bool = False,
        per_copy: bool = False,
    ) -> dict[str, Any]:
        """Traceroutes grouped by trip (one request and its replies), newest first; with
        `per_copy`, each copy heard as well."""
        _check_limit(limit)
        w = self.window(since, until)
        ours = self.our_nodes
        copies: dict[tuple[int, int, int], dict[str, Any]] = {}
        trips: dict[tuple[int, int], dict[str, Any]] = {}
        appends = self._route_append(w)
        for path in self._paths(w):
            row = path["_row"]
            key = (row["rx_time_ms"], row["sender"], row["packet_id"])
            self._trip(trips, path, key, appends)
            tr = copies.get(key)
            if tr is None:
                tr = copies[key] = {
                    "rx_time_ms": row["rx_time_ms"],
                    "sender": row["sender"],
                    "sender_id": node_id(row["sender"]),
                    "sender_self": row["sender"] in ours,
                    "destination": row["destination"],
                    "destination_id": node_id(row["destination"]),
                    "destination_self": row["destination"] in ours,
                    "packet_id": row["packet_id"],
                    "request_id": row["request_id"],
                    "is_reply": row["request_id"] != 0,
                    "relay_byte": appends[key]["relay_byte"] if key in appends else None,
                    "relay_appended": appends[key]["appended"] if key in appends else None,
                    "towards": None,
                    "back": None,
                    "unknown_hops": 0,
                }
            if path["direction"] is None:
                continue  # a copy with no hops recorded
            hops = self._route_hops(path, key, appends)
            tr["unknown_hops"] += sum(h["unknown"] for h in hops)
            tr["towards" if path["direction"] == 0 else "back"] = {
                "origin": path["origin"],
                "origin_id": node_id(path["origin"]),
                "origin_self": path["origin"] in ours,
                "hops": hops,
            }
        trip_list = []
        for t in trips.values():
            t.pop("_copies")
            ranks = t.pop("_rank")
            last_reply = t.pop("_last_reply")
            for way in ("forward", "back"):
                t[way] = ranks[way][1] if way in ranks else None
            # A forward route from a request copy ends at the last relay we overheard.
            t["partial"] = "forward" in ranks and not ranks["forward"][0][0]
            received = ranks["back"][2] if "back" in ranks else last_reply
            if t["origin_self"] and received is not None:
                us = self._received_hop(received)
                if us is not None:
                    t["back"] = [*(t["back"] or []), us]
            t["unknown_hops"] = sum(
                h["unknown"] for way in ("forward", "back") for h in t[way] or []
            )
            if t["unknown_hops"] or not unknown_only:
                trip_list.append(t)
        trip_list.sort(key=lambda t: -t["last_ms"])
        out = {
            **self._header(w),
            "unknown_only": unknown_only,
            "total": len(trip_list),
            "truncated": len(trip_list) > limit,
            "trips": trip_list[:limit],
            "notes": self._notes(w)
            + (_UNKNOWN_HOP_NOTE if any(t["unknown_hops"] for t in trip_list) else []),
        }
        if per_copy:
            for key, tr in copies.items():
                us = self._received_hop(key) if tr["is_reply"] and tr["destination_self"] else None
                if us is not None:
                    if tr["back"] is None:
                        tr["back"] = {
                            "origin": tr["sender"],
                            "origin_id": tr["sender_id"],
                            "origin_self": tr["sender_self"],
                            "hops": [],
                        }
                    tr["back"]["hops"].append(us)
            each = [t for t in copies.values() if t["unknown_hops"] or not unknown_only]
            each.reverse()
            out["copies_total"] = len(each)
            out["copies"] = each[:limit]
        return out

    def _route_append(self, w: Window) -> dict[tuple[int, int, int], dict[str, Any]]:
        """Whether the relay that sent us each relayed traceroute copy added itself to the
        route the copy travels (route on a request, route_back on a reply): `{(rx_time_ms,
        sender, packet_id): {relay_byte, appended}}`. A relay appends itself before
        rebroadcasting, and MeshMap pads a relay that did not with NULL, so the route holds a
        node ending in the relay byte (True) or ends in NULL (False). None when it cannot
        tell: no route recorded, or one ending in another node."""
        out: dict[tuple[int, int, int], dict[str, Any]] = {}
        rows = self._rows(
            "SELECT f.rx_time_ms, f.sender, f.packet_id, f.relay_byte, h.idx, h.nodenum"
            " FROM rx_frame f"
            " JOIN remote_report r ON r.sender = f.sender AND r.packet_id = f.packet_id"
            "  AND r.rx_time_ms = f.rx_time_ms"
            " LEFT JOIN route_hop h ON h.sender = f.sender AND h.packet_id = f.packet_id"
            "  AND h.rx_time_ms = f.rx_time_ms"
            "  AND h.direction = (CASE WHEN r.request_id != 0 THEN 1 ELSE 0 END)"
            f" WHERE f.portnum = {TRACEROUTE_APP} AND f.hop_start > f.hop_limit"
            " AND f.relay_byte IS NOT NULL AND f.relay_byte != 0"
            f" AND f.transport IN {LORA_TRANSPORTS} AND {_in_window('f.rx_time_ms')}"
            " ORDER BY f.rx_time_ms, f.sender, f.packet_id, h.idx",
            w.params(),
        )
        for key, group in groupby(rows, key=lambda r: (r[0], r[1], r[2])):
            g = list(group)
            byte = g[0][3]
            route = [r[5] for r in g if r[4] is not None]
            appended: bool | None = None
            named = [n for n in route if n is not None and n & 0xFF == byte]
            if named:
                appended = True
            elif route and route[-1] is None:
                appended = False
            out[key] = {
                "relay_byte": byte,
                "appended": appended,
                "node": named[-1] if named else None,
            }
        return out

    def _route_hops(
        self,
        path: dict[str, Any],
        copy: tuple[int, int, int],
        appends: dict[tuple[int, int, int], dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """One direction of one traceroute copy as hop dicts. When the copy's relay did not add
        itself, the unknown hop it left (the last of the direction the copy travels) carries
        that relay's byte."""
        ours = self.our_nodes
        hops = [
            {
                "nodenum": h["nodenum"],
                "node_id": node_id(h["nodenum"]),
                "snr_db": h["snr_db"],
                "unknown": h["nodenum"] is None,
                "self": h["nodenum"] in ours,
                "source": "route",
            }
            for h in path["hops"]
        ]
        travelling = 1 if path["_row"]["request_id"] != 0 else 0
        a = appends.get(copy)
        if a is not None and a["appended"] is False and path["direction"] == travelling:
            hops[-1]["relay_byte"] = a["relay_byte"]
        return hops

    def _received_hop(self, copy: tuple[int, int, int]) -> dict[str, Any] | None:
        """Our node as the last hop of a reply addressed to us, with the SNR we heard that copy
        at (its `rx_frame` row); None when no LoRa copy was logged."""
        rx_time_ms, sender, packet_id = copy
        row = next(
            self._rows(
                "SELECT destination, snr FROM rx_frame WHERE rx_time_ms = ? AND sender = ?"
                f" AND packet_id = ? AND {_RF_LAST_HOP} LIMIT 1",
                (rx_time_ms, sender, packet_id),
            ),
            None,
        )
        if row is None:
            return None
        return {
            "nodenum": row[0],
            "node_id": node_id(row[0]),
            "snr_db": row[1],
            "unknown": False,
            "self": True,
            "source": "rx_frame",
        }

    def _trip(
        self,
        trips: dict[tuple[int, int], dict[str, Any]],
        path: dict[str, Any],
        copy: tuple[int, int, int],
        appends: dict[tuple[int, int, int], dict[str, Any]],
    ) -> None:
        """Fold one direction of one traceroute copy into its trip: the requester and the
        request's packet id, shared by the request's copies and its replies'. Each route kept
        is the fullest seen: the forward route from a reply (which carries it complete) over a
        request copy, then the most hops, then the most known. The copy each route came from is
        kept, and the newest reply copy."""
        row, ours = path["_row"], self.our_nodes
        reply = row["request_id"] != 0
        origin, target = (
            (row["destination"], row["sender"]) if reply else (row["sender"], row["destination"])
        )
        request_id = row["request_id"] if reply else row["packet_id"]
        t = trips.get((origin, request_id))
        if t is None:
            t = trips[(origin, request_id)] = {
                "origin": origin,
                "origin_id": node_id(origin),
                "origin_self": origin in ours,
                "destination": target,
                "destination_id": node_id(target),
                "destination_self": target in ours,
                "request_id": request_id,
                "answered": False,
                "copies": 0,
                "request_copies": 0,
                "reply_copies": 0,
                "first_ms": row["rx_time_ms"],
                "last_ms": row["rx_time_ms"],
                "_copies": set(),
                "_rank": {},
                "_last_reply": None,
            }
        if copy not in t["_copies"]:
            t["_copies"].add(copy)
            t["copies"] += 1
            t["reply_copies" if reply else "request_copies"] += 1
            t["answered"] = t["answered"] or reply
            t["last_ms"] = row["rx_time_ms"]  # paths come oldest first
            if reply:
                t["_last_reply"] = copy
        if path["direction"] is None:
            return
        hops = self._route_hops(path, copy, appends)
        way = "forward" if path["direction"] == 0 else "back"
        rank = (reply, len(hops), sum(not h["unknown"] for h in hops))
        if way not in t["_rank"] or rank > t["_rank"][way][0]:
            t["_rank"][way] = (rank, hops, copy)

    def topology(
        self, since: TimeArg = None, until: TimeArg = None, precise_distances: bool = False
    ) -> dict[str, Any]:
        """Our node, the neighbours we hear transmit, and the origins they carry, as a graph.
        Link distances are coarse (DISTANCE_STEP km), and our own position's coordinates are
        withheld, unless `precise_distances`."""
        w = self.window(since, until)
        resolver = _Resolver(self)
        nodes: dict[str, dict[str, Any]] = {}
        links: dict[tuple[str, str, str], dict[str, Any]] = {}

        def real(num: int, kind: str) -> str:
            key = node_id(num) or ""
            n = nodes.get(key)
            if n is None:
                n = nodes[key] = {
                    "id": key,
                    "nodenum": num,
                    "node_id": key,
                    "kind": kind,
                    "self": num in self.our_nodes,
                    **self._describe(num),
                    "frames_originated": 0,
                    "pre_2_3": False,
                }
            elif _KIND_RANK[kind] < _KIND_RANK[n["kind"]]:
                n["kind"] = kind
            return key

        def us(at_ms: int) -> str:
            num = self._our_node(at_ms)
            if num is not None:
                return real(num, "self")
            if SELF_ID not in nodes:
                nodes[SELF_ID] = {
                    "id": SELF_ID,
                    "nodenum": None,
                    "node_id": None,
                    "kind": "self",
                    "self": True,
                    **self._describe(-1),
                    "frames_originated": 0,
                    "pre_2_3": False,
                }
            return SELF_ID

        def neighbour_link(src: str, dst: str) -> dict[str, Any]:
            key = (src, dst, "neighbour")
            link = links.get(key)
            if link is None:
                link = links[key] = {
                    "source": src,
                    "target": dst,
                    "kind": "neighbour",
                    "frames": 0,
                    "direct_frames": 0,
                    "relayed_frames": 0,
                    "self_echoes": 0,
                    "outlier_frames": 0,
                    "via_mqtt_copies": 0,
                    "_snr": [],
                    "_out": [],
                    "_bytes": {},
                }
            return link

        rows = list(
            self._rows(
                "SELECT sender, packet_id, rx_time_ms, hop_start, hop_limit, relay_byte, snr,"
                f" via_mqtt FROM rx_frame WHERE {_RF_LAST_HOP}"
                f" AND {_in_window()} ORDER BY rx_time_ms",
                w.params(),
            )
        )
        resolved = _resolve_bytes(rows, resolver, self._repeats(w))

        def via(r: sqlite3.Row, target: str) -> tuple[dict[str, Any], str, bool]:
            byte = r["relay_byte"]
            res = resolved.get(byte) or resolver.resolve(byte)
            node, outlier, _ = resolver.attribute(
                res, r["snr"], (r["rx_time_ms"], r["sender"], r["packet_id"])
            )
            nb = self._neighbour(byte, res, node, nodes, real)
            link = neighbour_link(nb, target)
            if res["possible_collision"] or res["split"]:
                link["_bytes"][byte] = res
            link["relayed_frames"] += 1
            return link, nb, outlier

        for r in rows:
            sender, hs, hl = r["sender"], r["hop_start"], r["hop_limit"]
            target = us(r["rx_time_ms"])
            outlier = False
            if sender in self.our_nodes or r["via_mqtt"]:
                # Our own packet coming back, or one a gateway downlinked from MQTT: the copy
                # tells us who transmitted it to us, nothing about its origin.
                if _relayed(r):
                    link, _, outlier = via(r, target)
                    link["self_echoes"] += sender in self.our_nodes
                    link["via_mqtt_copies"] += r["via_mqtt"]
                    link["frames"] += 1
                    if outlier:
                        link["outlier_frames"] += 1
                    elif r["snr"] is not None:
                        link["_snr"].append(r["snr"])
                continue
            if hs is None or hl is None:
                key = real(sender, "origin")
                nodes[key]["frames_originated"] += 1
                nodes[key]["pre_2_3"] = True
                continue
            if hs == hl:
                key = real(sender, "neighbour")
                nodes[key]["frames_originated"] += 1
                link = neighbour_link(key, target)
                link["direct_frames"] += 1
            elif r["relay_byte"]:
                key = real(sender, "origin")
                nodes[key]["frames_originated"] += 1
                link, nb, outlier = via(r, target)
                if nb != key:
                    pkey = (key, nb, "path")
                    path = links.get(pkey)
                    if path is None:
                        path = links[pkey] = {
                            "source": key,
                            "target": nb,
                            "kind": "path",
                            "count": 0,
                            "_hops": set(),
                        }
                    path["count"] += 1
                    path["_hops"].add(hs - hl)
            else:
                key = real(sender, "origin")
                nodes[key]["frames_originated"] += 1
                continue
            link["frames"] += 1
            if outlier:
                link["outlier_frames"] += 1
            elif r["snr"] is not None:
                link["_snr"].append(r["snr"])

        through = self._mqtt_gateways(w, resolver)
        for num, o in through["origins"].items():
            if not o["mqtt_only"]:
                continue
            # Heard only through a gateway: drawn behind its entry point, not as an RF node.
            key = real(num, "mqtt_only")
            for gw, count in o["gateways"].items():
                if gw in nodes:
                    links[(key, gw, "mqtt")] = {
                        "source": key,
                        "target": gw,
                        "kind": "mqtt",
                        "count": count,
                        "gateway": through["gateways"][gw]["gateway_packets"] > 0,
                        "note": through["gateways"][gw]["note"],
                    }

        observed = self._observed(w)
        for (a, b), samples in observed.items():
            # Measured by b hearing a, in a traceroute neither of our nodes took part in.
            src, dst = real(a, "route_only"), real(b, "route_only")
            back = observed.get((b, a), [])
            links[(src, dst, "observed")] = {
                "source": src,
                "target": dst,
                "kind": "observed",
                "count": len(samples),
                "snr": stats([v for v, _ in samples if v is not None]),
                "reverse_snr": stats([v for v, _ in back if v is not None]),
                "first_seen_ms": min(t for _, t in samples),
                "last_seen_ms": max(t for _, t in samples),
            }

        for (node, us_num), snrs in self._outbound(w).items():
            heard = links.get((node_id(node) or "", node_id(us_num) or "", "neighbour"))
            if heard is not None:
                heard["_out"].extend(snrs)

        out_links = []
        for link in links.values():
            if link["kind"] == "neighbour":
                link["snr"] = stats(link.pop("_snr"))
                link["outbound_snr"] = stats(link.pop("_out"))
                flagged = link.pop("_bytes")
                link["possible_collision"] = any(r["possible_collision"] for r in flagged.values())
                link["collision_proven"] = any(r["collision_proven"] for r in flagged.values())
                if flagged:
                    byte, res = min(flagged.items())
                    link["relay_byte"] = byte
                    link["candidates"] = [c["node_id"] for c in res["candidates"]]
                    link["repeat_in_packet"] = res["repeat_in_packet"]
                    link["snr_clusters"] = res["snr_clusters"]
                    link["split"] = res["split"]
            elif link["kind"] == "path":
                link["hops_used"] = sorted(link.pop("_hops"))
            out_links.append(link)
        out_links.sort(key=lambda k: (_LINK_RANK[k["kind"]], k["source"], k["target"]))
        hops = self._origin_hops(w)
        fixes, ref = self._fixes(w), self._ref_ms(w)
        sent, direct = _own_packets(rows)
        traced = _traceroute_copies(w, resolver)
        relayed: Counter[str] = Counter()
        for link in out_links:
            if link["kind"] == "neighbour":
                relayed[link["source"]] += link["relayed_frames"]
        for n in nodes.values():
            if n["kind"] in ("neighbour", "ambiguous_neighbour"):
                num = n["nodenum"]
                byte = n["relay_byte"] if num is None else num & 0xFF
                res = resolved.get(byte) or resolver.resolve(byte)
                n["neighbour_evidence"] = _neighbour_evidence(
                    num, byte, sent, direct, relayed[n["id"]], traced, res
                )
            n["origin_hops"] = [] if n["self"] else hops.get(n["nodenum"], [])
            o = through["origins"].get(n["nodenum"])
            n["mqtt_gateways"] = o["gateway_ids"] if o else []
            n["position"] = self._position(n["nodenum"], fixes, ref)
        for link in out_links:
            a, b = nodes[link["source"]]["position"], nodes[link["target"]]["position"]
            link.update(_coarse(self._distance(a, b), precise_distances))
            link["position_source"] = {
                "source": None if a is None else a["source"],
                "target": None if b is None else b["source"],
            }
        if not precise_distances:
            for n in nodes.values():
                if n["self"]:
                    n["position"] = _withheld(n["position"])
        out_nodes = sorted(nodes.values(), key=lambda n: (_KIND_RANK[n["kind"]], n["id"]))
        counts = {k: sum(1 for n in out_nodes if n["kind"] == k) for k in _KIND_RANK}
        return {
            **self._header(w),
            "node_counts": counts,
            "precise_distances": precise_distances,
            "nodes": out_nodes,
            "links": out_links,
            "notes": self._notes(w)
            + resolver.notes()
            + _mqtt_note(sum(k.get("via_mqtt_copies", 0) for k in out_links))
            + _mqtt_only_note(counts["mqtt_only"]),
        }

    def _neighbour(
        self,
        byte: int,
        res: dict[str, Any],
        node: int | None,
        nodes: dict[str, dict[str, Any]],
        real: Callable[[int, str], str],
    ) -> str:
        if node is not None:
            return real(node, "neighbour")
        key = f"relay:0x{byte:02x}"
        if key not in nodes:
            nodes[key] = {
                "id": key,
                "nodenum": None,
                "node_id": None,
                "kind": "ambiguous_neighbour",
                "self": False,
                **self._describe(-1),
                "frames_originated": 0,
                "pre_2_3": False,
                "relay_byte": byte,
                "method": res["method"],
                "candidates": [c["node_id"] for c in res["candidates"]],
            }
        return key

    def link_quality(
        self,
        since: TimeArg = None,
        until: TimeArg = None,
        limit: int = DEFAULT_LIMIT,
        precise_distances: bool = False,
    ) -> dict[str, Any]:
        """How well we hear each neighbour transmit, and how well it hears us, best first.
        Distances, and the path loss over them, are coarse unless `precise_distances`."""
        _check_limit(limit)
        w = self.window(since, until)
        rows = list(
            self._rows(
                "SELECT sender, packet_id, rx_time_ms, hop_start, hop_limit, relay_byte, snr, rssi,"
                f" via_mqtt, {self.cr_column} FROM rx_frame WHERE {_RF_LAST_HOP}"
                f" AND {_in_window()} ORDER BY rx_time_ms",
                w.params(),
            )
        )
        resolver = _Resolver(self)
        resolved = _resolve_bytes(rows, resolver, self._repeats(w))
        notes = self._notes(w)
        sf = nominal = None
        newest = self.session_at(rows[-1]["rx_time_ms"]) if rows else None
        if newest is not None:
            sf = newest["spread_factor"]
            nominal = DECODE_FLOOR_DB.get(sf)
            times = (r["rx_time_ms"] for r in rows)
            sfs = {s["spread_factor"] for s in map(self.session_at, times) if s}
            if len(sfs) > 1:
                notes.append(
                    f"the window spans spreading factors {sorted(sfs)}; the nominal floor is"
                    f" SF{sf}'s, the newest"
                )
        # Every rx_frame row passed the radio's CRC, so each one demodulated.
        observed = min((r["snr"] for r in rows if r["snr"] is not None), default=None)
        floor, source = nominal, None if nominal is None else "nominal"
        if observed is not None and (nominal is None or observed < nominal):
            floor, source = observed, "observed"

        links: dict[str, dict[str, Any]] = {}
        sent, sent_direct = _own_packets(rows)
        traced = _traceroute_copies(w, resolver)

        def entry(node: int | None, byte: int) -> dict[str, Any]:
            key = node_id(node) or f"relay:0x{byte:02x}"
            e = links.get(key)
            if e is None:
                e = links[key] = {
                    "id": key,
                    "nodenum": node,
                    "node_id": node_id(node),
                    "kind": "neighbour" if node is not None else "ambiguous_neighbour",
                    **self._describe(-1 if node is None else node),
                    "relay_byte": byte,
                    "frames": 0,
                    "direct_frames": 0,
                    "relayed_frames": 0,
                    "self_echoes": 0,
                    "outlier_frames": 0,
                    "via_mqtt_copies": 0,
                    "possible_collision": False,
                    "collision_proven": False,
                    "_snr": [],
                    "_rssi": [],
                    "_cr": Counter(),
                }
            return e

        for r in rows:
            sender, hs, hl, byte = r["sender"], r["hop_start"], r["hop_limit"], r["relay_byte"]
            ours, mqtt = sender in self.our_nodes, bool(r["via_mqtt"])
            if hs is None or hl is None:
                continue  # a pre-2.3 sender: no hop or relay fields
            outlier = False
            if hs == hl and not ours and not mqtt:
                e = entry(sender, sender & 0xFF)
                e["direct_frames"] += 1
            elif _relayed(r):
                res = resolved.get(byte) or resolver.resolve(byte)
                node, outlier, _ = resolver.attribute(
                    res, r["snr"], (r["rx_time_ms"], sender, r["packet_id"])
                )
                e = entry(node, byte)
                e["relayed_frames"] += 1
                e["self_echoes"] += ours
                e["via_mqtt_copies"] += mqtt
                e["possible_collision"] = e["possible_collision"] or res["possible_collision"]
                e["collision_proven"] = e["collision_proven"] or res["collision_proven"]
            else:
                continue
            e["frames"] += 1
            if outlier:
                e["outlier_frames"] += 1
                continue
            if r["snr"] is not None:
                e["_snr"].append(r["snr"])
            if r["rssi"] is not None:
                e["_rssi"].append(r["rssi"])
            if r["cr"] is not None:
                e["_cr"][r["cr"]] += 1

        outbound: dict[int, list[float]] = defaultdict(list)
        for (node, _), snrs in self._outbound(w).items():
            outbound[node].extend(snrs)
        hops = self._origin_hops(w)
        fixes, ref = self._fixes(w), self._ref_ms(w)
        our_pos = self._our_position(ref)
        at = self.session_at(ref) if ref is not None else None
        freq = None if at is None else at["frequency_mhz"]
        # A neighbour that heard us in a traceroute but sent nothing we heard in the window.
        one_sided = 0
        for num in sorted(outbound):
            if num not in self.our_nodes and (node_id(num) or "") not in links:
                entry(num, num & 0xFF)
                one_sided += 1
        out = []
        for e in links.values():
            snrs, num = e.pop("_snr"), e["nodenum"]
            e["coding_rates"] = [{"cr": cr, "frames": n} for cr, n in sorted(e.pop("_cr").items())]
            snr, rssi = stats(snrs), stats(e.pop("_rssi"))
            out_snr = stats(outbound.get(num, [])) if num is not None else None
            packets = sent.get(num, set()) if num is not None else set()
            direct = len(packets & sent_direct.get(num, set())) if num is not None else 0
            saturated = snr is not None and snr["median"] > SATURATION_DB
            byte = e["relay_byte"]
            e["neighbour_evidence"] = _neighbour_evidence(
                num,
                byte,
                sent,
                sent_direct,
                e["relayed_frames"],
                traced,
                resolved.get(byte) or resolver.resolve(byte),
            )
            e.update(
                outbound_only=e["frames"] == 0,
                snr=snr,
                snr_stddev=round(statistics.pstdev(snrs), 2) if snrs else None,
                rssi=rssi,
                saturated=saturated,
                rank_by="rssi" if saturated and rssi is not None else "snr",
                margin_db=None if snr is None or floor is None else round(snr["median"] - floor, 2),
                below_nominal_floor=None
                if nominal is None or not e["frames"]
                else sum(v < nominal for v in snrs),
                direct_delivery={
                    "origin_packets": len(packets),
                    "direct_packets": direct,
                    "ratio": round(direct / len(packets), 3),
                }
                if packets
                else None,
                outbound_snr=out_snr,
                asymmetry_db=round(snr["median"] - out_snr["median"], 2)
                if snr is not None and out_snr is not None
                else None,
                origin_hops=[] if num is None else hops.get(num, []),
            )
            theirs = self._position(num, fixes, ref)
            span = _coarse(self._distance(our_pos, theirs), precise_distances)
            e.update(
                position=theirs,
                **span,
                position_source={
                    "ours": None if our_pos is None else our_pos["source"],
                    "theirs": None if theirs is None else theirs["source"],
                },
                frequency_mhz=freq,
                **self._path_loss(span["distance_m"], span["distance_uncertainty_m"], freq),
                rssi_median=None if rssi is None else rssi["median"],
            )
            out.append(e)
        out.sort(key=_quality_rank)
        if one_sided:
            notes.append(
                f"{one_sided} node{'s' if one_sided != 1 else ''} heard us in traceroutes but"
                " sent nothing we heard in the window (outbound_only): inbound fields are null"
            )
        return {
            **self._header(w),
            "spread_factor": sf,
            "nominal_floor_db": nominal,
            "observed_floor_db": observed,
            "floor_db": floor,
            "floor_source": source,
            "saturation_db": SATURATION_DB,
            "precise_distances": precise_distances,
            "total": len(out),
            "truncated": len(out) > limit,
            "links": out[:limit],
            "notes": notes + resolver.notes() + _mqtt_note(sum(e["via_mqtt_copies"] for e in out)),
        }

    def noise_floor(
        self,
        since: TimeArg = None,
        until: TimeArg = None,
        snr_below: float = NOISE_SNR_BELOW_DB,
        bucket_s: int = NOISE_BUCKET_S,
    ) -> dict[str, Any]:
        """RSSI - SNR over the weak copies, overall and per time bucket: the noise floor."""
        if not 60 <= bucket_s <= 604_800:
            raise MeshMapError(f"bucket_s must be between 60 and 604800, got {bucket_s}")
        w = self.window(since, until)
        span_ms = bucket_s * 1000
        noise: list[float] = []
        buckets: dict[int, list[float]] = defaultdict(list)
        strong = mqtt = 0
        for r in self._rows(
            "SELECT rx_time_ms, snr, rssi, via_mqtt FROM rx_frame WHERE snr IS NOT NULL"
            f" AND rssi IS NOT NULL AND {_RF_LAST_HOP} AND {_in_window()}",
            w.params(),
        ):
            if r["snr"] >= snr_below:
                strong += 1
                continue
            mqtt += r["via_mqtt"]
            noise.append(r["rssi"] - r["snr"])
            buckets[r["rx_time_ms"] // span_ms * span_ms].append(noise[-1])
        notes = self._notes(w) + _mqtt_note(mqtt)
        if not noise:
            notes.append(
                f"no copy below {snr_below:g} dB SNR in the window; on stronger copies SNR"
                " saturates, so rssi - snr does not read the noise floor"
            )
        return {
            **self._header(w),
            "snr_below": snr_below,
            "bucket_s": bucket_s,
            "copies": len(noise),
            "via_mqtt_copies": mqtt,
            "strong_copies": strong,
            "noise_dbm": stats(noise),
            "buckets": [
                {"start_ms": t, "start_iso": iso_ms(t), "noise_dbm": stats(v)}
                for t, v in sorted(buckets.items())
            ],
            "notes": notes,
        }

    def _heard_us_last(self, w: Window) -> dict[int, tuple[int, float]]:
        """Per node, the latest traceroute hop at which it heard our node: `(rx ms, snr_db)`."""
        out: dict[int, tuple[int, float]] = {}
        for path in self._paths(w):
            prev = path["origin"]
            for hop in path["hops"]:
                node = hop["nodenum"]
                if (
                    prev in self.our_nodes
                    and node is not None
                    and hop["snr_db"] is not None
                    and (node not in out or path["rx_time_ms"] >= out[node][0])
                ):
                    out[node] = (path["rx_time_ms"], hop["snr_db"])
                prev = node
        return out

    def mobility(
        self,
        since: TimeArg = None,
        until: TimeArg = None,
        limit: int = DEFAULT_LIMIT,
        bucket_s: int = MOBILITY_BUCKET_S,
        known_fixed: Iterable[int | str] | None = None,
    ) -> dict[str, Any]:
        """Whether each neighbour stays put: stationary, signal varying, drifting, mobile or
        unknown (or fixed (declared), for `known_fixed` and KNOWN_FILE's nodes), with the
        hourly SNR (or RSSI) it rests on, the hops and relays its own packets took, and its role."""
        _check_limit(limit)
        if not 60 <= bucket_s <= 604_800:
            raise MeshMapError(f"bucket_s must be between 60 and 604800, got {bucket_s}")
        known, known_path, known_found = self.known_fixed(known_fixed)
        w = self.window(since, until)
        span_ms = bucket_s * 1000
        rows = list(
            self._rows(
                "SELECT sender, packet_id, rx_time_ms, hop_start, hop_limit, relay_byte, snr, rssi,"
                f" via_mqtt FROM rx_frame WHERE {_RF_LAST_HOP}"
                f" AND {_in_window()} ORDER BY rx_time_ms",
                w.params(),
            )
        )
        resolver = _Resolver(self)
        resolved = _resolve_bytes(rows, resolver, self._repeats(w))
        frames: dict[int, list[sqlite3.Row]] = defaultdict(list)  # transmitted by the node
        hops: dict[int, dict[int, tuple[int, int]]] = defaultdict(dict)  # pid: (first ms, min)
        relays: dict[int, Counter[str]] = defaultdict(Counter)
        for r in rows:
            sender, hs, hl = r["sender"], r["hop_start"], r["hop_limit"]
            if hs is None or hl is None:
                continue  # a pre-2.3 sender: no hop or relay fields
            node: int | None = None
            via = "direct"
            if hs == hl and not r["via_mqtt"]:
                node = sender
            elif _relayed(r):
                res = resolved.get(r["relay_byte"]) or resolver.resolve(r["relay_byte"])
                found, outlier, _ = resolver.attribute(
                    res, r["snr"], (r["rx_time_ms"], sender, r["packet_id"])
                )
                node = None if outlier else found
                via = node_id(found) or f"relay:0x{r['relay_byte']:02x}"
            if node is not None and node not in self.our_nodes:
                frames[node].append(r)
            if hs < hl or r["via_mqtt"]:
                continue  # a via-MQTT copy's hops start at the gateway, not at its origin
            relays[sender][via] += 1
            first, fewest = hops[sender].get(r["packet_id"], (r["rx_time_ms"], hs - hl))
            hops[sender][r["packet_id"]] = (first, min(fewest, hs - hl))
        end = rows[-1]["rx_time_ms"] if rows else None
        heard_us = self._heard_us_last(w)
        fixes, ref = self._fixes(w), self._ref_ms(w)
        out = []
        for num in frames:
            e = self._mobility_entry(
                num, frames[num], hops.get(num, {}), relays.get(num), heard_us, end, span_ms
            )
            stored = self._nodedb_fix(num)
            self._position_verdict(
                e,
                [self._fix(r, ref) for r in fixes.get(num, [])],
                None if stored is None else self._fix(stored, ref),
            )
            if num in known:
                _declare_fixed(e, **known[num])
            out.append(e)
        _moves_with_declared(out)
        order = {
            "mobile": 0,
            "drifting": 1,
            SIGNAL_VARYING: 2,
            "stationary": 3,
            DECLARED_FIXED: 4,
            "unknown": 5,
        }
        out.sort(key=lambda e: (order[e["verdict"]], e["id"]))
        return {
            **self._header(w),
            "bucket_s": bucket_s,
            "thresholds": {
                "min_frames_per_bucket": MOBILITY_MIN_FRAMES,
                "min_buckets": MOBILITY_MIN_HOURS,
                "stationary_spread_db": STATIONARY_SPREAD_DB,
                "mobile_spread_db": MOBILE_SPREAD_DB,
                "uncertain_band_db": list(MOBILITY_UNCERTAIN_DB),
                "thin_below_buckets": MOBILITY_THIN_BUCKETS,
                "trend_min_buckets": MOBILITY_TREND_MIN_BUCKETS,
                "trend_min_db": MOBILITY_TREND_DB,
                "trend_min_r2": MOBILITY_TREND_R2,
                "saturation_db": SATURATION_DB,
                "silent_after_s": SILENT_AFTER_S,
                "fixed_roles": sorted(FIXED_ROLES),
                "position_slack_m": POSITION_SLACK_M,
                "flat_min_buckets": MOBILITY_FLAT_MIN_BUCKETS,
                "flat_max_r2": MOBILITY_FLAT_R2,
                "flat_max_db": MOBILITY_FLAT_DB,
                "speed_min_fixes": SPEED_MIN_FIXES,
                "speed_sustained_m_s": SPEED_SUSTAINED_M_S,
                "coarse_precision_bits": COARSE_PRECISION_BITS,
                "propagation_min_r": PROPAGATION_MIN_R,
                "propagation_min_shared_buckets": PROPAGATION_MIN_SHARED_BUCKETS,
            },
            "known_file": str(known_path),
            "known_file_found": known_found,
            "known_fixed": [
                {
                    "id": node_id(num),
                    "nodenum": num,
                    **k,
                    "heard": any(e["nodenum"] == num for e in out),
                }
                for num, k in sorted(known.items())
            ],
            "total": len(out),
            "truncated": len(out) > limit,
            "nodes": out[:limit],
            "notes": self._notes(w) + _mqtt_note(sum(e["via_mqtt_copies"] for e in out)),
        }

    def known_fixed(
        self, extra: Iterable[int | str] | None = None
    ) -> tuple[dict[int, dict[str, Any]], Path, bool]:
        """Nodes declared fixed: KNOWN_FILE beside the database (a JSON object of node id to a
        free-text note; missing is fine, malformed is an error) merged with `extra`. Returns
        `({nodenum: {note, source}}, file path, whether the file exists)`; `source` is file,
        parameter or file+parameter."""
        path = self.path.parent / KNOWN_FILE
        out: dict[int, dict[str, Any]] = {}
        try:
            text: str | None = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            text = None
        except (OSError, UnicodeDecodeError) as exc:
            raise MeshMapError(f"cannot read {path}: {exc}") from exc
        if text is not None:
            shape = 'a JSON object of node id to note, e.g. {"!0e807cf0": "permanent install"}'
            try:
                data = json.loads(text)
            except json.JSONDecodeError as exc:
                raise MeshMapError(f"{path} is not valid JSON ({exc}); expected {shape}") from exc
            if not isinstance(data, dict) or not all(isinstance(v, str) for v in data.values()):
                raise MeshMapError(f"{path} must be {shape}")
            for key, note in data.items():
                try:
                    num = parse_nodenum(key)
                except MeshMapError as exc:
                    raise MeshMapError(f"{path}: {exc}") from exc
                out[num] = {"note": note, "source": "file"}
        for value in extra or ():
            num = parse_nodenum(value)
            if num in out:
                out[num]["source"] = "file+parameter"
            else:
                out[num] = {"note": None, "source": "parameter"}
        return out, path, text is not None

    @staticmethod
    def _position_verdict(
        e: dict[str, Any], fixes: list[dict[str, Any]], stored: dict[str, Any] | None
    ) -> None:
        """Let a node's positions overrule its signal verdict, strongest first: two fixes further
        apart than their uncertainties plus POSITION_SLACK_M is mobile; a sustained ground speed
        (SPEED_*) with a signal that is not flat is drifting; two or more fixes finer than
        COARSE_PRECISION_BITS otherwise are stationary at their precision; a position set by
        hand (LOC_MANUAL) is stationary unless the signal says mobile. Drifting and mobile need
        a position, a hop change or a sustained speed behind them: a signal change alone is
        SIGNAL_VARYING. Sets `confidence`, which a signal alone or a ground speed caps at
        medium."""
        signal, conf = e["verdict"], e["signal_confidence"]
        e["signal_verdict"] = signal
        e["declared_fixed"] = None
        e["moves_with"] = []
        latest = fixes[-1] if fixes else stored
        speeds = [f["ground_speed"] for f in fixes if f["ground_speed"] is not None]
        median = statistics.median(speeds) if speeds else None
        e["position"] = (
            None
            if latest is None
            else {
                "fixes": len(fixes),
                "latest": latest,
                "moved_m": None,
                "allowed_m": None,
                "max_ground_speed": max(speeds, default=None),
                "median_ground_speed": median,
                "speed_fixes": len(speeds),
            }
        )
        verdict, basis, caveats = signal, "signal", [e["caveat"]] if e["caveat"] else []
        confidence = conf
        speed_backed = False
        if latest is not None:
            pos = e["position"]
            best: tuple[float, float, float, dict[str, Any], dict[str, Any]] | None = None
            for i, a in enumerate(fixes):
                for b in fixes[i + 1 :]:
                    d = haversine_m(a["latitude"], a["longitude"], b["latitude"], b["longitude"])
                    allowed = a["uncertainty_m"] + b["uncertainty_m"] + POSITION_SLACK_M
                    if best is None or d - allowed > best[0]:
                        best = (d - allowed, d, allowed, a, b)
            if best is not None:
                pos["moved_m"], pos["allowed_m"] = round(best[1], 1), round(best[2], 1)
            spread = max((f["uncertainty_m"] for f in fixes), default=latest["uncertainty_m"])
            bits = min((f["precision_bits"] or 32 for f in fixes), default=32)
            at = f"±{spread:g} m" + (
                f" (precision {bits} bits)" if bits < 32 else " (full precision)"
            )
            coarse = bool(fixes) and bits <= COARSE_PRECISION_BITS
            speed = pos["max_ground_speed"]
            sustained = (
                len(speeds) >= SPEED_MIN_FIXES
                and median is not None
                and median > SPEED_SUSTAINED_M_S
            )
            told = (
                f"up to {speed} m/s, median {median:g} m/s over {len(speeds)} fixes"
                if speeds
                else ""
            )
            if speed and e["signal_flat"]:
                e["evidence"].insert(0, f"{SPEED_JITTER_NOTE}: {told}")
            elif speed and not sustained:
                e["evidence"].insert(
                    0,
                    f"ground speed {told}: ignored, not a median above {SPEED_SUSTAINED_M_S:g}"
                    f" m/s over at least {SPEED_MIN_FIXES} fixes",
                )
            if best is not None and best[0] > 0:
                _, d, allowed, a, b = best
                verdict, basis, caveats, confidence = "mobile", "position", [], "high"
                e["evidence"].insert(
                    0,
                    f"moved {d:.0f} m between fixes at {iso_ms(a['rx_time_ms'])} and"
                    f" {iso_ms(b['rx_time_ms'])}, beyond the {allowed:.0f} m their precision and"
                    " GPS wander allow",
                )
            elif sustained and not e["signal_flat"]:
                e["evidence"].insert(0, f"ground speed {told}")
                speed_backed = True
                if signal == "mobile":
                    basis = "signal+speed"
                else:  # a ground speed alone never makes a node mobile
                    basis, verdict = "speed", "drifting"
                    confidence = "medium" if conf in ("high", "medium") else "low"
                    caveats = [
                        f"it reported a ground speed {told}, but its fixes agree to {at}; a still"
                        " GPS can report a speed"
                    ]
            elif len(fixes) > 1 and not coarse:
                verdict, basis, caveats = "stationary", "position", []
                e["evidence"].insert(
                    0, f"its {len(fixes)} fixes agree within their precision: stationary to {at}"
                )
                confidence = "medium" if signal in ("drifting", "mobile") else "high"
                if signal in ("drifting", "mobile"):
                    caveats.append(
                        f"its signal alone says {signal}; movement within {at} cannot be ruled out"
                    )
            elif latest["location_source"] == LOC_MANUAL:
                basis = "location_source"
                confidence = "low" if conf == "low" else "medium"
                e["evidence"].insert(0, "its position is set by hand (LOC_MANUAL)")
                if signal == "mobile":
                    caveats.append("its position is set by hand (LOC_MANUAL), a sign it is fixed")
                else:
                    verdict, caveats = "stationary", []
                    if signal == "drifting":
                        caveats.append("its signal alone says drifting")
            if coarse and basis != "position":
                if len(fixes) > 1:
                    e["evidence"].append(f"its {len(fixes)} fixes agree within {at}")
                caveats.append(
                    f"precision {bits} bits: its position cannot show movement within its"
                    f" ±{spread:g} m cell; below that, ground speed is the only position input,"
                    " and the least reliable"
                )
        hops_changed = len(set(e["hops_used"]["fewest_per_bucket"])) > 1
        moving = verdict in ("drifting", "mobile")
        if moving and hops_changed and basis in ("signal", "signal+speed"):
            basis += "+hops"
        elif verdict == "mobile" and speed_backed and not hops_changed:
            confidence = "medium" if confidence == "high" else confidence
        elif moving and basis in ("signal", "signal+speed", "location_source"):
            if verdict == "mobile":
                caveats.append(SIGNAL_ONLY_NOTE)
            verdict = SIGNAL_VARYING
            if e["role_hint"] == "fixed":
                caveats.append(FIXED_ROLE_NOTE)
        if basis == "signal":  # the signal alone decided it, on every path and for every role
            confidence = "medium" if confidence == "high" else confidence
        if e["role_hint"] == "fixed" and verdict in ("drifting", "mobile"):
            caveats.append(f"its role ({e['role_name']}) suggests a fixed node")
        e.update(
            verdict=verdict,
            basis=basis,
            confidence=confidence,
            caveat="; ".join(caveats) or None,
        )

    def _mobility_entry(
        self,
        num: int,
        frames: list[sqlite3.Row],
        hops: dict[int, tuple[int, int]],
        relays: Counter[str] | None,
        heard_us: dict[int, tuple[int, float]],
        end: int | None,
        span_ms: int,
    ) -> dict[str, Any]:
        """One node's mobility verdict from the frames it transmitted and its own packets."""
        describe = self._describe(num)
        snrs = [r["snr"] for r in frames if r["snr"] is not None]
        rssis = [r["rssi"] for r in frames if r["rssi"] is not None]
        saturated = bool(snrs) and statistics.median(snrs) > SATURATION_DB
        metric = "rssi" if saturated and rssis else "snr"
        per: dict[int, list[float]] = defaultdict(list)
        for r in frames:
            if r[metric] is not None:
                per[r["rx_time_ms"] // span_ms * span_ms].append(r[metric])
        series = [(t, len(v), round(statistics.median(v), 2)) for t, v in sorted(per.items())]
        counted = [(t, m) for t, n, m in series if n >= MOBILITY_MIN_FRAMES]
        medians = [m for _, m in counted]
        spread = trend = trend_change = drift = r2 = None
        if len(counted) >= 2:
            spread = round(max(medians) - min(medians), 2)
            xs = [(t - counted[0][0]) / 3_600_000 for t, _ in counted]
            fit = statistics.linear_regression(xs, medians)
            slope = fit.slope
            trend = round(slope, 2)
            trend_change = round(abs(slope) * xs[-1], 2)
            drift = max(spread, trend_change)
            mean = statistics.fmean(medians)
            ss_tot = sum((m - mean) ** 2 for m in medians)
            ss_res = sum(
                (m - fit.intercept - slope * x) ** 2 for x, m in zip(xs, medians, strict=True)
            )
            r2 = round(1 - ss_res / ss_tot, 3) if ss_tot else 0.0
        by_bucket: dict[int, list[int]] = defaultdict(list)
        for first, n in hops.values():
            by_bucket[first // span_ms * span_ms].append(n)
        per_packet = [n for _, n in hops.values()]
        hours_hops = [min(v) for _, v in sorted(by_bucket.items()) if len(v) >= MOBILITY_MIN_FRAMES]
        unit = "RSSI" if metric == "rssi" else "SNR"
        evidence: list[str] = []
        caveats: list[str] = []
        confidence: str | None = None
        if len(counted) < MOBILITY_MIN_HOURS:
            verdict = "unknown"
            evidence.append(
                f"{len(counted)} bucket(s) with at least {MOBILITY_MIN_FRAMES} frames; need"
                f" {MOBILITY_MIN_HOURS}"
            )
        else:
            assert spread is not None and trend is not None and drift is not None
            evidence.append(
                f"bucket median {unit} spans {spread:g} dB ({min(medians):g} to {max(medians):g})"
                f" over {len(counted)} buckets, trend {trend:+g} dB/h ({trend_change:g} dB across"
                " them)"
            )
            low, high = MOBILITY_UNCERTAIN_DB
            confidence = "medium" if low < drift <= high else "high"
            if drift > MOBILE_SPREAD_DB:
                verdict = "mobile"
            elif drift > STATIONARY_SPREAD_DB:
                verdict = "drifting"
                caveats.append(DRIFT_CAVEAT)
            else:
                verdict = "stationary"
            assert trend_change is not None and r2 is not None
            if (
                verdict == "stationary"
                and len(counted) >= MOBILITY_TREND_MIN_BUCKETS
                and trend_change >= MOBILITY_TREND_DB
                and r2 >= MOBILITY_TREND_R2
            ):
                verdict = "drifting"
                caveats.append(DRIFT_CAVEAT)
                evidence.append(
                    f"a consistent trend: {trend_change:g} dB across {len(counted)} buckets, R²"
                    f" {r2:g}"
                )
            if verdict == "stationary" and len(set(hours_hops)) > 1:
                verdict, confidence = "drifting", "medium"
                caveats.append(
                    "the fewest hops its packets took changed between buckets"
                    f" ({hours_hops}); a fixed node's path also changes as relays come and go"
                )
        if saturated:
            evidence.append(
                f"saturated: median SNR above {SATURATION_DB:g} dB"
                + (", so RSSI is used" if metric == "rssi" else ", and no RSSI to use instead")
            )
        if len(set(hours_hops)) > 1 and verdict != "drifting":
            evidence.append(f"fewest hops per bucket: {hours_hops}")
        if confidence is not None and len(counted) < MOBILITY_THIN_BUCKETS:
            confidence = "low"
            evidence.append(f"thin: {len(counted)} counted buckets, under {MOBILITY_THIN_BUCKETS}")
        role = describe["role_name"]
        if role in FIXED_ROLES:
            evidence.append(f"role {role} suggests a fixed node")
        last_ms = max(r["rx_time_ms"] for r in frames)
        silent = None if end is None else round((end - last_ms) / 3_600_000, 2)
        heard = heard_us.get(num)
        after = heard is not None and heard[0] > last_ms
        if end is not None and end - last_ms >= SILENT_AFTER_S * 1000:
            evidence.append(f"not heard for {silent:g} h before the window's end")
        if after:
            assert heard is not None
            evidence.append(
                f"it heard us at {heard[1]:+g} dB in a traceroute at {iso_ms(heard[0])}, after"
                " we last heard it"
            )
        first_ms = min(r["rx_time_ms"] for r in frames)
        return {
            "id": node_id(num),
            "nodenum": num,
            "node_id": node_id(num),
            **describe,
            "role_hint": "fixed" if role in FIXED_ROLES else None,
            "verdict": verdict,
            "signal_confidence": confidence,
            "caveat": "; ".join(caveats) or None,
            "evidence": evidence,
            "metric": metric,
            "saturated": saturated,
            "frames": len(frames),
            "via_mqtt_copies": sum(r["via_mqtt"] for r in frames),
            "first_ms": first_ms,
            "last_ms": last_ms,
            "covered_h": round((last_ms - first_ms) / 3_600_000, 2),
            "silent_h": silent,
            "buckets": [
                {
                    "start_ms": t,
                    "start_iso": iso_ms(t),
                    "n": n,
                    "median": m,
                    "counted": n >= MOBILITY_MIN_FRAMES,
                }
                for t, n, m in series
            ],
            "spread_db": spread,
            "trend_db_per_h": trend,
            "trend_change_db": trend_change,
            "trend_r2": r2,
            "drift_db": drift,
            "signal_flat": drift is not None
            and r2 is not None
            and len(counted) >= MOBILITY_FLAT_MIN_BUCKETS
            and r2 < MOBILITY_FLAT_R2
            and drift <= MOBILITY_FLAT_DB,
            "hops_used": {
                "packets": len(per_packet),
                "values": sorted(set(per_packet)),
                "variance": round(statistics.pvariance(per_packet), 3) if per_packet else None,
                "fewest_per_bucket": hours_hops,
            },
            "relays": [{"via": k, "copies": v} for k, v in (relays or Counter()).most_common()],
            "heard_us_after": {"rx_time_ms": heard[0], "snr_db": heard[1]}
            if after and heard is not None
            else None,
        }

    def packet(self, sender: int | str, packet_id: int | str) -> dict[str, Any]:
        """Every copy of one packet our radio heard, first first."""
        snd, pid = parse_nodenum(sender), parse_packet_id(packet_id)
        resolver = _Resolver(self)
        is_self = snd in self.our_nodes
        copies: list[dict[str, Any]] = []
        first: int | None = None
        for r in self._rows(
            "SELECT rx_time_ms, destination, hop_start, hop_limit, relay_byte, snr, rssi, size,"
            " via_mqtt, transport, decoded, portnum FROM rx_frame"
            " WHERE sender = ? AND packet_id = ? ORDER BY rx_time_ms",
            (snd, pid),
        ):
            lora = r["transport"] in LORA_TRANSPORTS
            hs, hl = r["hop_start"], r["hop_limit"]
            relayed = lora and _relayed(r)
            if lora and first is None:
                first = r["rx_time_ms"]
            copies.append(
                {
                    "rx_time_ms": r["rx_time_ms"],
                    "rx_time_iso": iso_ms(r["rx_time_ms"]),
                    "delay_ms": None if first is None or not lora else r["rx_time_ms"] - first,
                    "first": lora
                    and r["rx_time_ms"] == first
                    and not any(c["first"] for c in copies),
                    "destination": r["destination"],
                    "destination_id": node_id(r["destination"]),
                    "hop_start": hs,
                    "hop_limit": hl,
                    "hops_used": None if hs is None or hl is None else hs - hl,
                    "direct": lora and hs is not None and hs == hl and not r["via_mqtt"],
                    "nonstandard_hops": lora and hs is not None and hs == hl and r["via_mqtt"] == 1,
                    "relay": resolver.short(r["relay_byte"], (r["rx_time_ms"], snd, pid), r["snr"])
                    if relayed
                    else None,
                    "snr": r["snr"],
                    "rssi": r["rssi"],
                    "size": r["size"],
                    "via_mqtt": bool(r["via_mqtt"]),
                    "transport": r["transport"],
                    "decoded": DECODED_STATES.get(r["decoded"], str(r["decoded"])),
                    "portnum": r["portnum"],
                    "self_echo": is_self,
                }
            )
        if not copies:
            raise MeshMapError(f"no copy of packet 0x{pid:08x} from {node_id(snd)} in {self.path}")
        lora_copies = [c for c in copies if c["transport"] in LORA_TRANSPORTS]
        mqtt = sum(c["via_mqtt"] for c in lora_copies)
        relays = sorted({c["relay"]["relay_byte"] for c in copies if c["relay"]})
        return {
            "db": str(self.path),
            "schema_version": self.version,
            "sender": snd,
            "sender_id": node_id(snd),
            "self": is_self,
            "packet_id": pid,
            "packet_id_hex": f"0x{pid:08x}",
            "copy_count": len(copies),
            "lora_copies": len(lora_copies),
            "via_mqtt_copies": mqtt,
            "extra_copies": len(lora_copies) if is_self else max(len(lora_copies) - 1, 0),
            "relay_bytes": relays,
            "first_rx_ms": first,
            "copies": copies,
            "notes": self._notes() + _mqtt_note(mqtt),
        }

    def redundancy(
        self, since: TimeArg = None, until: TimeArg = None, limit: int = DEFAULT_LIMIT
    ) -> dict[str, Any]:
        """Copies per packet over LoRa: how much of what we heard was repeats."""
        _check_limit(limit)
        w = self.window(since, until)
        packets: dict[tuple[int, int], dict[str, Any]] = {}
        mqtt = self._one(
            f"SELECT COUNT(*) FROM rx_frame WHERE NOT ({_RF_LAST_HOP}) AND {_in_window()}",
            w.params(),
        )[0]
        via_mqtt = 0
        for r in self._rows(
            "SELECT sender, packet_id, rx_time_ms, relay_byte, hop_start, hop_limit, via_mqtt"
            f" FROM rx_frame WHERE {_RF_LAST_HOP} AND {_in_window()} ORDER BY rx_time_ms",
            w.params(),
        ):
            via_mqtt += r["via_mqtt"]
            key = (r["sender"], r["packet_id"])
            p = packets.get(key)
            if p is None:
                p = packets[key] = {
                    "sender": r["sender"],
                    "sender_id": node_id(r["sender"]),
                    "self": r["sender"] in self.our_nodes,
                    "packet_id": r["packet_id"],
                    "packet_id_hex": f"0x{r['packet_id']:08x}",
                    "copies": 0,
                    "direct_copies": 0,
                    "via_mqtt_copies": 0,
                    "_relays": set(),
                    "first_rx_ms": r["rx_time_ms"],
                    "last_rx_ms": r["rx_time_ms"],
                }
            p["copies"] += 1
            p["via_mqtt_copies"] += r["via_mqtt"]
            p["last_rx_ms"] = r["rx_time_ms"]
            hs, hl = r["hop_start"], r["hop_limit"]
            if hs is not None and hs == hl and not r["via_mqtt"]:
                p["direct_copies"] += 1
            elif hs is not None and hl is not None and r["relay_byte"]:
                p["_relays"].add(r["relay_byte"])
        rows = []
        frames = extra = self_frames = 0
        histogram: dict[str, int] = defaultdict(int)
        for p in packets.values():
            p["relay_bytes"] = sorted(p.pop("_relays"))
            p["extra_copies"] = p["copies"] if p["self"] else p["copies"] - 1
            p["span_ms"] = p["last_rx_ms"] - p["first_rx_ms"]
            if p["self"]:
                self_frames += p["copies"]
            else:
                frames += p["copies"]
                extra += p["extra_copies"]
                histogram[str(p["copies"])] += 1
            rows.append(p)
        rows.sort(key=lambda p: (-p["copies"], p["first_rx_ms"]))
        remote_packets = sum(1 for p in rows if not p["self"])
        return {
            **self._header(w),
            "frames": frames,
            "packets": remote_packets,
            "extra_copies": extra,
            "extra_fraction": round(extra / frames, 3) if frames else None,
            "self_echo_frames": self_frames,
            "via_mqtt_copies": via_mqtt,
            "mqtt_frames_excluded": mqtt,
            "copies_histogram": dict(sorted(histogram.items(), key=lambda kv: int(kv[0]))),
            "summary_line": (
                f"{extra} of {frames} LoRa frames from other nodes were extra copies"
                f" ({remote_packets} packets); {self_frames} more were echoes of our own"
            ),
            "total": len(rows),
            "truncated": len(rows) > limit,
            "packet_list": rows[:limit],
            "notes": self._notes(w) + _mqtt_note(via_mqtt),
        }

    # ---- via-MQTT gateways

    def _rf_evidence(self, num: int, rf_frames: int, neighbour: bool) -> str | None:
        """How we know `num` is on our RF mesh, or None: LoRa frames of its own not via MQTT
        (`rf_frames`), frames it transmitted to us (`neighbour`), or NodeDB heard it over RF."""
        if rf_frames:
            return "rf_frames"
        if neighbour:
            return "neighbour"
        if self.node_info().get(num, {}).get("heard_rf"):
            return "nodedb_heard_rf"
        return None

    def _mqtt_gateways(
        self, w: Window, resolver: _Resolver, neighbours: Iterable[int] | None = None
    ) -> dict[str, Any]:
        """Each via-MQTT packet in `w`, its entry copy, and the entry points they share.

        A gateway rebroadcasts a packet downlinked from MQTT one hop down from the envelope's
        hop_limit, under its own relay byte, and each relay after it lowers hop_limit again. So
        a packet's entry copy, the earliest with the most hops left, with one hop used came
        from the gateway itself (the origin uplinked its own packet); with more, from the
        gateway or a relay upstream of it. No hops used is non-standard. Its relay byte is
        attributed as links do (`id` is the node, or relay:0xNN unresolved). Same-byte copies
        at one hop limit within a packet are re-injections, never a collision.

        `{copies, packets: [...], gateways: {id: {...}}, origins: {nodenum: {gateways,
        gateway_ids, mqtt_only, rf, packets, first_ms, last_ms}}, unknown_entry_packets}`."""
        rows = list(
            self._rows(
                "SELECT sender, packet_id, rx_time_ms, hop_start, hop_limit, relay_byte,"
                f" next_hop_byte, snr, via_mqtt FROM rx_frame WHERE {_RF_LAST_HOP}"
                f" AND {_in_window()} ORDER BY rx_time_ms",
                w.params(),
            )
        )
        resolved = _resolve_bytes(rows, resolver, self._repeats(w))
        if neighbours is None:
            neighbours = self._transmitted(w, resolver)[0].keys()
        neighbour_set = set(neighbours)
        rf: Counter[int] = Counter()
        by_packet: dict[tuple[int, int], list[sqlite3.Row]] = defaultdict(list)
        for r in rows:
            if r["via_mqtt"]:
                by_packet[(r["sender"], r["packet_id"])].append(r)
            else:
                rf[r["sender"]] += 1
        packets: list[dict[str, Any]] = []
        gateways: dict[str, dict[str, Any]] = {}
        origins: dict[int, dict[str, Any]] = {}
        unknown = 0
        for (sender, pid), copies in by_packet.items():
            placed = [
                c for c in copies if c["hop_start"] is not None and c["hop_limit"] is not None
            ]
            if not placed:
                unknown += 1
                continue
            most = max(c["hop_limit"] for c in placed)
            entry = next(c for c in placed if c["hop_limit"] == most)
            byte = entry["relay_byte"]
            if not byte:
                unknown += 1
                continue
            res = resolved.get(byte) or resolver.resolve(byte)
            node, _, how = resolver.attribute(res, entry["snr"], (entry["rx_time_ms"], sender, pid))
            key = node_id(node) or f"relay:0x{byte:02x}"
            hops = entry["hop_start"] - entry["hop_limit"]
            same: dict[tuple[int, int], list[sqlite3.Row]] = defaultdict(list)
            for c in placed:
                if c["relay_byte"]:
                    same[(c["relay_byte"], c["hop_limit"])].append(c)
            reinjections = [
                {
                    "relay_byte": b,
                    "hop_limit": hl,
                    "copies": len(cs),
                    "dt_ms": cs[-1]["rx_time_ms"] - cs[0]["rx_time_ms"],
                }
                for (b, hl), cs in same.items()
                if len(cs) > 1 and not any(c["next_hop_byte"] for c in cs)
            ]
            p = {
                "sender": sender,
                "sender_id": node_id(sender),
                "self": sender in self.our_nodes,
                "packet_id": pid,
                "packet_id_hex": f"0x{pid:08x}",
                "copies": len(copies),
                "hop_start": entry["hop_start"],
                "first_rx_ms": copies[0]["rx_time_ms"],
                "entry": {
                    "rx_time_ms": entry["rx_time_ms"],
                    "rx_time_iso": iso_ms(entry["rx_time_ms"]),
                    "relay_byte": byte,
                    "hop_limit": entry["hop_limit"],
                    "hops_used": hops,
                    "uplink_hops_min": hops - 1 if hops >= 1 else None,
                    "nonstandard_hops": hops == 0,
                    "snr": entry["snr"],
                    "gateway": key,
                    "resolved": node,
                    "resolved_id": node_id(node),
                    "method": how or res["method"],
                    "note": _entry_note(hops),
                },
                "reinjections": reinjections,
            }
            packets.append(p)
            g = gateways.get(key)
            if g is None:
                g = gateways[key] = {
                    "id": key,
                    "nodenum": node,
                    "node_id": node_id(node),
                    "short_name": None,
                    "long_name": None,
                    "relay_byte": byte,
                    "candidates": [c["node_id"] for c in res["candidates"]],
                    "_methods": Counter(),
                    "packets": 0,
                    "_origins": defaultdict(list),
                    "gateway_packets": 0,
                    "nonstandard_packets": 0,
                    "_hops": set(),
                    "_reinjected": [],
                }
                if node is not None:
                    d = self._describe(node)
                    g["short_name"], g["long_name"] = d["short_name"], d["long_name"]
            g["_methods"][how or res["method"]] += 1
            g["packets"] += 1
            g["_origins"][sender].append(p)
            g["gateway_packets"] += hops == 1
            g["nonstandard_packets"] += hops == 0
            g["_hops"].add(hops)
            g["_reinjected"] += [
                {"sender_id": node_id(sender), "packet_id_hex": p["packet_id_hex"], **e}
                for e in reinjections
            ]
            if sender not in self.our_nodes:
                o = origins.setdefault(sender, {"gateways": Counter(), "packets": 0})
                o["gateways"][key] += 1
                o["packets"] += 1
        total = len(packets)
        for g in gateways.values():
            hops_seen = sorted(g.pop("_hops"))
            proven = g["gateway_packets"]
            origin_rows = g.pop("_origins")
            n_origins = len(origin_rows)
            method = g.pop("_methods").most_common(1)[0][0]
            g["method"] = method
            g["share"] = round(g["packets"] / total, 3)
            g["origins"] = n_origins
            g["hops_used"] = hops_seen
            g["uplink_hops_min"] = [h - 1 for h in hops_seen if h >= 1]
            g["nonstandard_hops"] = g["nonstandard_packets"] > 0
            # One hop used proves the gateway; else two or more mean it or one upstream of it.
            g["note"] = _entry_note(1 if proven else hops_seen[-1])
            such = proven if g["nodenum"] is not None else 0
            if such >= MQTT_GATEWAY_HIGH_PACKETS:
                confidence = "high"
            elif such or n_origins >= MQTT_GATEWAY_MIN_ORIGINS:
                confidence = "medium"
            else:
                confidence = "low"
            g["confidence"] = confidence
            evidence = [
                f"{g['packets']} via-MQTT packet{'s' if g['packets'] != 1 else ''} from"
                f" {n_origins} origin{'s' if n_origins != 1 else ''} entered at relay byte"
                f" 0x{g['relay_byte']:02x}"
            ]
            if proven:
                evidence.append(
                    f"{proven} entered with one hop used: an origin uplinked its own packet and"
                    " this node put it on air"
                )
            elif any(h >= 2 for h in hops_seen):
                evidence.append(
                    f"fewest hops used at entry {min(h for h in hops_seen if h >= 2)}: the"
                    " gateway with the origin further from its uplink, or a relay upstream of it"
                )
            if g["nonstandard_hops"]:
                evidence.append(f"{g['nonstandard_packets']} entered with {MQTT_NONSTANDARD_NOTE}")
            evidence.append(
                f"relay byte resolved by {method}"
                if g["nodenum"] is not None
                else f"relay byte unresolved ({method}, {len(g['candidates'])} candidates)"
            )
            g["evidence"] = evidence
            reinjected = g.pop("_reinjected")
            g["reinjections"] = {
                "packets": len({(e["sender_id"], e["packet_id_hex"]) for e in reinjected}),
                "examples": reinjected[:REPEAT_EXAMPLES],
            }
            g["mqtt_only"], g["also_rf"] = [], []
            for num, rows_of in origin_rows.items():
                if num in self.our_nodes:
                    continue
                how_rf = self._rf_evidence(num, rf[num], num in neighbour_set)
                d = self._describe(num)
                entry_row = {
                    "id": node_id(num),
                    "nodenum": num,
                    "short_name": d["short_name"],
                    "long_name": d["long_name"],
                    "packets": len(rows_of),
                    "first_heard_ms": min(p["first_rx_ms"] for p in rows_of),
                    "last_heard_ms": max(p["entry"]["rx_time_ms"] for p in rows_of),
                }
                if how_rf is None:
                    g["mqtt_only"].append(entry_row)
                else:
                    g["also_rf"].append({**entry_row, "rf": how_rf})
            for k in ("mqtt_only", "also_rf"):
                g[k].sort(key=lambda e: (-e["packets"], e["nodenum"]))
        for num, o in origins.items():
            o["rf"] = self._rf_evidence(num, rf[num], num in neighbour_set)
            o["mqtt_only"] = o["rf"] is None
            o["gateway_ids"] = sorted(
                o["gateways"], key=lambda k: (-o["gateways"][k], -gateways[k]["packets"], k)
            )
        return {
            "copies": sum(len(c) for c in by_packet.values()),
            "mqtt_bytes": {c["relay_byte"] for cs in by_packet.values() for c in cs},
            "packets": packets,
            "gateways": gateways,
            "origins": origins,
            "unknown_entry_packets": unknown,
        }

    def reach(
        self,
        since: TimeArg = None,
        until: TimeArg = None,
        bands: Iterable[float] | None = None,
        tz_offset_min: int | None = None,
        mode: str = "origin",
        units: str = "km",
        bands_km: Iterable[float] | None = None,
        precise_distances: bool = False,
    ) -> dict[str, Any]:
        """By local hour and by distance band from us, when we hear how far. `origin` mode
        counts the packets that reached us over the mesh (any hops, not via MQTT) by their
        origin's distance; `direct` mode the frames heard straight from their sender. `bands`
        are edges in `units` (km or mi; default REACH_BANDS); `bands_km` the same in km, with
        units km only. Hours are this machine's local time, or UTC plus `tz_offset_min`.
        Distances are coarse (DISTANCE_STEP `units`) unless `precise_distances`; bands are
        placed from the precise ones."""
        if mode not in REACH_MODES:
            raise MeshMapError(f"mode must be one of {', '.join(REACH_MODES)}, got {mode!r}")
        if units not in METRES_PER_UNIT:
            raise MeshMapError(f"units must be km or mi, got {units!r}")
        if bands_km is not None:
            if bands is not None:
                raise MeshMapError("pass bands or bands_km, not both")
            if units != "km":
                raise MeshMapError("bands_km gives edges in km; with units mi, pass bands")
            bands = bands_km
        edges = [float(b) for b in (REACH_BANDS[units] if bands is None else bands)]
        if not 1 <= len(edges) < REACH_MAX_BANDS or any(b <= 0 for b in edges):
            raise MeshMapError(
                f"bands needs 1 to {REACH_MAX_BANDS - 1} positive edges, got {edges}"
            )
        if any(b >= c for b, c in pairwise(edges)):
            raise MeshMapError(f"bands must increase, got {edges}")
        if tz_offset_min is not None and not -720 <= tz_offset_min <= 840:
            raise MeshMapError(f"tz_offset_min must be between -720 and 840, got {tz_offset_min}")
        scale = METRES_PER_UNIT[units]
        w = self.window(since, until)
        fixes, ref = self._fixes(w), self._ref_ms(w)
        ours = self._our_position(ref)

        def km(v: float | None) -> float | None:
            return None if v is None else round(v * scale / 1000, 3)

        bands_out = []
        for i in range(len(edges) + 1):
            lo = None if i == 0 else edges[i - 1]
            hi = None if i == len(edges) else edges[i]
            label = (
                f"<{hi:g} {units}"
                if lo is None
                else f">={lo:g} {units}"
                if hi is None
                else f"{lo:g}-{hi:g} {units}"
            )
            bands_out.append(
                {"label": label, "min": lo, "max": hi, "min_km": km(lo), "max_km": km(hi)}
            )

        def hour_of(ms: int) -> int:
            if tz_offset_min is None:
                return time.localtime(ms / 1000).tm_hour
            return (ms // 60_000 + tz_offset_min) // 60 % 24

        # One entry per packet (sender, packet_id): its first counted copy's time, the copies
        # counted and the fewest hops any of them took.
        where = _DIRECT if mode == "direct" else _ORIGIN_RF
        packets: dict[tuple[int, int], list[Any]] = {}
        for r in self._rows(
            "SELECT sender, packet_id, rx_time_ms, hop_start - hop_limit AS hops FROM rx_frame"
            f" WHERE {where} AND {_in_window()} ORDER BY rx_time_ms",
            w.params(),
        ):
            if r["sender"] in self.our_nodes:
                continue
            p = packets.setdefault((r["sender"], r["packet_id"]), [r["rx_time_ms"], 0, None])
            p[1] += 1
            if r["hops"] is not None and r["hops"] >= 0:
                p[2] = r["hops"] if p[2] is None else min(p[2], r["hops"])
        senders: dict[int, dict[str, Any]] = {}
        cells: dict[tuple[int, int | None], dict[str, Any]] = defaultdict(
            lambda: {"senders": set(), "packets": 0, "frames": 0, "hops": []}
        )
        for (num, _), (first, frames, hops) in packets.items():
            e = senders.get(num)
            if e is None:
                d = self._distance(ours, self._position(num, fixes, ref))
                band: int | None = None
                uncertain = False
                value = err = None
                if d["distance_m"] is not None:
                    value = d["distance_m"] / scale
                    err = (d["distance_uncertainty_m"] or 0) / scale
                    band = bisect_right(edges, value)
                    uncertain = bisect_right(edges, max(value - err, 0)) != bisect_right(
                        edges, value + err
                    )
                    d = _coarse(d, precise_distances, units)
                    value = d["distance_m"] / scale
                    err = d["distance_uncertainty_m"] / scale
                e = senders[num] = {
                    "id": node_id(num),
                    "nodenum": num,
                    "short_name": self._describe(num)["short_name"],
                    **d,
                    "distance": None if value is None else round(value, 3),
                    "distance_uncertainty": None if err is None else round(err, 3),
                    "band": None if band is None else bands_out[band]["label"],
                    "band_uncertain": uncertain,
                    "packets": 0,
                    "frames": 0,
                    "_hops": [],
                    "_band": band,
                }
            e["packets"] += 1
            e["frames"] += frames
            cell = cells[(hour_of(first), e["_band"])]
            cell["senders"].add(num)
            cell["packets"] += 1
            cell["frames"] += frames
            if hops is not None:
                e["_hops"].append(hops)
                cell["hops"].append(hops)

        def count(c: dict[str, Any] | None) -> dict[str, Any]:
            hops = c["hops"] if c else []
            return {
                "senders": len(c["senders"]) if c else 0,
                "packets": c["packets"] if c else 0,
                "frames": c["frames"] if c else 0,
                "hops_min": min(hops, default=None),
                "hops_median": statistics.median(hops) if hops else None,
            }

        hours = [
            {
                "hour": h,
                "bands": [count(cells.get((h, i))) for i in range(len(bands_out))],
                "unplaced": count(cells.get((h, None))),
            }
            for h in range(24)
        ]
        out_senders = sorted(
            senders.values(),
            key=lambda e: (e["distance_m"] is None, -(e["distance_m"] or 0), e["id"]),
        )
        for e in out_senders:
            hops = e.pop("_hops")
            del e["_band"]
            e["hops_min"] = min(hops, default=None)
            e["hops_median"] = statistics.median(hops) if hops else None
        notes = [*self._notes(w), REACH_MODE_NOTES[mode]]
        if ours is None:
            notes.append("our node has no NodeDB position, so every sender is unplaced")
        return {
            **self._header(w),
            "mode": mode,
            "mode_label": REACH_MODE_LABELS[mode],
            "units": units,
            "precise_distances": precise_distances,
            "dbs": self.sources or [self.span()],
            "bands": bands_out,
            "tz_offset_min": tz_offset_min,
            "our_position_known": ours is not None,
            "senders_total": len(senders),
            "packets_total": len(packets),
            "unplaced_senders": sum(1 for e in senders.values() if e["band"] is None),
            "hours": hours,
            "senders": out_senders,
            "notes": notes,
        }

    def mqtt(
        self,
        since: TimeArg = None,
        until: TimeArg = None,
        bucket_s: int = MQTT_BUCKET_S,
        limit: int = DEFAULT_LIMIT,
    ) -> dict[str, Any]:
        """Via-MQTT traffic on our LoRa channel: the gateways it enters through, with the origins
        behind each, per time bucket, and the share of each relay's airtime it takes."""
        _check_limit(limit)
        if not 60 <= bucket_s <= 604_800:
            raise MeshMapError(f"bucket_s must be between 60 and 604800, got {bucket_s}")
        w = self.window(since, until)
        resolver = _Resolver(self)
        found = self._mqtt_gateways(w, resolver)
        packets = found["packets"]
        bucket_ms = bucket_s * 1000
        buckets: dict[int, dict[str, Any]] = {}
        for p in packets:
            start = p["entry"]["rx_time_ms"] // bucket_ms * bucket_ms
            b = buckets.setdefault(
                start, {"packets": 0, "_origin": Counter(), "_gateway": Counter()}
            )
            b["packets"] += 1
            b["_origin"][p["sender_id"]] += 1
            b["_gateway"][p["entry"]["gateway"]] += 1
        copies: Counter[int] = Counter()
        for r in self._rows(
            f"SELECT rx_time_ms FROM rx_frame WHERE via_mqtt = 1 AND {_RF_LAST_HOP}"
            f" AND {_in_window()}",
            w.params(),
        ):
            copies[r[0] // bucket_ms * bucket_ms] += 1
        out_buckets = []
        for start in sorted(buckets.keys() | copies.keys()):
            b = buckets.get(start, {"packets": 0, "_origin": Counter(), "_gateway": Counter()})
            out_buckets.append(
                {
                    "start_ms": start,
                    "start_iso": iso_ms(start),
                    "copies": copies[start],
                    "packets": b["packets"],
                    "by_origin": [
                        {"id": k, "packets": v}
                        for k, v in sorted(b["_origin"].items(), key=lambda kv: (-kv[1], kv[0]))
                    ],
                    "by_gateway": [
                        {"id": k, "packets": v}
                        for k, v in sorted(b["_gateway"].items(), key=lambda kv: (-kv[1], kv[0]))
                    ],
                }
            )
        gateways = sorted(found["gateways"].values(), key=lambda g: (-g["packets"], g["id"]))
        airtime = []
        for e in self.relays(since, until, MAX_LIMIT)["relays"]:
            if not e["via_mqtt_copies"]:
                continue
            total, mq = e["airtime_ms"], e["via_mqtt_airtime_ms"]
            airtime.append(
                {
                    "relay_byte": e["relay_byte"],
                    "resolved_id": e["resolved_id"],
                    "method": e["method"],
                    "copies": e["copies"],
                    "via_mqtt_copies": e["via_mqtt_copies"],
                    "copy_share": round(e["via_mqtt_copies"] / e["copies"], 3),
                    "airtime_ms": total,
                    "via_mqtt_airtime_ms": mq,
                    "airtime_share": round(mq / total, 3) if total and mq is not None else None,
                }
            )
        airtime.sort(key=lambda a: (-a["via_mqtt_copies"], a["relay_byte"]))
        for p in packets:
            p.pop("first_rx_ms")
        # Splits matter here only for bytes that carried via-MQTT traffic.
        notes = self._notes(w) + resolver.notes(found["mqtt_bytes"])
        if found["unknown_entry_packets"]:
            notes.append(
                f"{found['unknown_entry_packets']} via-MQTT packets have no entry point: no hop"
                " fields (pre-2.3) or an unknown relay byte (0)"
            )
        if gateways:
            notes.append(
                "a gateway rebroadcasts a packet from MQTT one hop down from the hop limit the"
                " uplink gateway published, under its own relay byte; a packet's entry is its"
                " earliest copy with the most hops left: one hop used is the gateway itself"
                " (the origin uplinked its own packet), more is the gateway or upstream of it"
            )
        if any(g["nonstandard_hops"] for g in gateways):
            notes.append(f"nonstandard_hops: an entry copy with {MQTT_NONSTANDARD_NOTE}")
        if any(g["reinjections"]["packets"] for g in gateways):
            notes.append(f"reinjections: {MQTT_REINJECTION_NOTE}; not a relay-byte collision")
        if airtime:
            notes.append(f"airtime: {MQTT_IGNORE_NOTE}")
        return {
            **self._header(w),
            "bucket_s": bucket_s,
            "thresholds": {
                "high_gateway_packets": MQTT_GATEWAY_HIGH_PACKETS,
                "min_origins": MQTT_GATEWAY_MIN_ORIGINS,
            },
            "copies": found["copies"],
            "packets": len(packets),
            "unknown_entry_packets": found["unknown_entry_packets"],
            "mqtt_only_origins": sum(1 for o in found["origins"].values() if o["mqtt_only"]),
            "also_rf_origins": sum(1 for o in found["origins"].values() if not o["mqtt_only"]),
            "gateways": gateways,
            "airtime": airtime,
            "buckets": out_buckets,
            "total": len(packets),
            "truncated": len(packets) > limit,
            "packet_list": packets[:limit],
            "notes": notes,
        }

    # ---- CRC-failed frames

    def _corrupt_rows(
        self, start: int | None, end: int | None, *, newest_first: bool = True
    ) -> list[sqlite3.Row]:
        return list(
            self._rows(
                "SELECT rowid AS id, rx_time_ms, size, snr, rssi, airtime_ms, error, header_valid,"
                f" raw, {self.fei_column}, {self.rssi_sample_columns} FROM rx_corrupt"
                f" WHERE {_in_window()}"
                f" ORDER BY rx_time_ms {'DESC' if newest_first else 'ASC'}",
                (start, start, end, end),
            )
        )

    def _relay_bytes_of(self, sender: int, packet_id: int) -> frozenset[int]:
        """The relay bytes of the good LoRa copies of one packet, over the whole database."""
        key = (sender, packet_id)
        got = self._relay_bytes.get(key)
        if got is None:
            got = self._relay_bytes[key] = frozenset(
                r[0]
                for r in self._rows(
                    "SELECT DISTINCT relay_byte FROM rx_frame WHERE sender = ? AND packet_id = ?"
                    f" AND relay_byte IS NOT NULL AND {_RF_LAST_HOP}",
                    key,
                )
            )
        return got

    def _nodedb_nums(self) -> frozenset[int]:
        if self._nodedb_cache is None:
            self._nodedb_cache = frozenset(r[0] for r in self._rows("SELECT nodenum FROM nodedb"))
        return self._nodedb_cache

    def _channel_hashes(self) -> frozenset[int]:
        """Channel hashes of good frames, over the whole database."""
        if self._channel_cache is None:
            self._channel_cache = frozenset(
                r[0]
                for r in self._rows(
                    "SELECT DISTINCT channel_hash FROM rx_frame WHERE channel_hash IS NOT NULL"
                )
            )
        return self._channel_cache

    def _match_raw(
        self, raw: bytes, at_ms: int, window_ms: float, max_fraction: float
    ) -> dict[str, Any]:
        """Compare a CRC-failed frame bit by bit with every good copy of its length within
        `window_ms`, leaving out the bits relays change (`_good_frame`); the corrupt header
        chooses nothing. Copies of one packet count as one candidate, at their closest."""
        value = int.from_bytes(raw, "big")
        best: dict[tuple[int, int], tuple[int, int, int, int | None]] = {}
        if self.has_payload and len(raw) >= HEADER_BYTES:
            for r in self._rows(
                "SELECT sender, destination, packet_id, channel_hash, hop_start, want_ack,"
                " via_mqtt, payload FROM rx_frame WHERE payload IS NOT NULL"
                f" AND length(payload) = ? AND {_RF_LAST_HOP}"
                " AND rx_time_ms BETWEEN ? AND ?",
                (len(raw) - HEADER_BYTES, at_ms - window_ms, at_ms + window_ms),
            ):
                frame, mask = _good_frame(r)
                bits = int.from_bytes(mask, "big")
                diff = (value ^ int.from_bytes(frame, "big")) & bits
                dist = diff.bit_count()
                key = (r["sender"], r["packet_id"])
                if key not in best or dist < best[key][0]:
                    best[key] = (dist, bits.bit_count(), diff, r["hop_start"])
        ranked = sorted(best.items(), key=lambda kv: (kv[1][0], kv[0]))

        def ref(i: int) -> dict[str, Any] | None:
            if i >= len(ranked):
                return None
            (sender, pid), (dist, bits, _, _) = ranked[i]
            return {**_packet_ref(sender, pid), "error_bits": dist, "compared_bits": bits}

        out: dict[str, Any] = {"candidates": len(ranked), "best": ref(0), "runner_up": ref(1)}
        if not ranked:
            out["status"] = "no_candidate"
            return out
        dist, bits, diff, hop_start = ranked[0][1]
        runner = ranked[1][1][0] if len(ranked) > 1 else None
        if dist > bits * max_fraction:
            out["status"] = "too_far"
        elif runner is not None and not (
            runner >= CORRUPT_RUNNER_UP_FACTOR * dist and runner > dist
        ):
            out["status"] = "ambiguous"
        else:
            out["status"] = "matched"
        out["_diff"], out["_hop_start"] = diff, hop_start
        return out

    def _analyse_corrupt(
        self, row: sqlite3.Row, window_ms: float, max_fraction: float
    ) -> dict[str, Any]:
        """One rx_corrupt row: its tier and, when a good copy confirms its packet, where and when
        its errors fell. Keys starting with `_` are internal."""
        key = (row["id"], window_ms, max_fraction)
        cached = self._corrupt.get(key)
        if cached is not None:
            return cached
        t = row["rx_time_ms"]
        e: dict[str, Any] = {
            "_id": row["id"],
            "rx_time_ms": t,
            "rx_time_iso": iso_ms(t),
            "size": row["size"],
            "snr": row["snr"],
            "rssi": row["rssi"],
            "radio_error": row["error"],
            "header_valid": None if row["header_valid"] is None else bool(row["header_valid"]),
        }
        if row["header_valid"] == 0:
            e["tier"] = "header_error"
        elif not row["raw"]:
            # The firmware read no bytes (readData() failed, e.g. an SPI error): nothing to match.
            e["tier"] = "no_bytes"
        else:
            raw = bytes(row["raw"])
            match = self._match_raw(raw, t, window_ms, max_fraction)
            if match["status"] == "matched":
                self._matched(e, raw, match, row["airtime_ms"])
            else:
                hdr = _header_as_read(raw) if len(raw) >= HEADER_BYTES else None
                checks = {
                    "from_in_nodedb": None if hdr is None else hdr["from"] in self._nodedb_nums(),
                    "hops": None if hdr is None else hdr["hop_limit"] <= hdr["hop_start"] <= 7,
                    "channel_hash_seen": None
                    if hdr is None
                    else hdr["channel_hash"] in self._channel_hashes(),
                    "size": row["size"] >= HEADER_BYTES,
                }
                best, runner = match["best"], match["runner_up"]
                ratio = None
                # Two packets always differ in compared bits (sender, id), so best has errors.
                if best is not None and runner is not None and best["error_bits"]:
                    ratio = round(runner["error_bits"] / best["error_bits"], 2)
                e.update(
                    tier="unverified",
                    reason=match["status"],
                    candidates=match["candidates"],
                    best=best,
                    runner_up=runner,
                    best_error_fraction=None
                    if best is None
                    else round(best["error_bits"] / best["compared_bits"], 4),
                    max_error_fraction=max_fraction,
                    runner_up_ratio=ratio,
                    runner_up_factor=CORRUPT_RUNNER_UP_FACTOR,
                    maybe=hdr,
                    checks=checks,
                    plausible=all(v is True for v in checks.values()),
                )
        self._corrupt[key] = e
        return e

    def _matched(
        self, e: dict[str, Any], raw: bytes, match: dict[str, Any], recorded: int | None
    ) -> None:
        best = match["best"]
        sender, pid = best["sender"], best["packet_id"]
        bits = _set_bits(match["_diff"].to_bytes(len(raw), "big"))
        header_bits = sum(1 for b in bits if b < HEADER_BYTES * 8)
        t = e["rx_time_ms"]
        layout = LoraLayout.of(self.session_at(t))
        airtime = self.corrupt_airtime_ms(t, e["size"], recorded)
        block_bits = Counter(layout.block_of_bit(b) for b in bits) if layout else None

        def suspect(first_bit: int, end_bit: int) -> bool:
            """Bits relays change are not compared: trust them only in a block with no errors."""
            if layout is None or block_bits is None:
                return header_bits > 0
            return any(layout.block_of_bit(b) in block_bits for b in range(first_bit, end_bit))

        relay = raw[_RELAY_BYTE]
        relay_suspect = suspect(_RELAY_BYTE * 8, _RELAY_BYTE * 8 + 8)
        seen = relay in self._relay_bytes_of(sender, pid)
        frame_start = None if airtime is None else t - airtime
        blocks = []
        first_error = span = None
        if layout is not None and block_bits:
            for block in sorted(block_bits):
                lo, hi = layout.block_span_ms(block)
                blocks.append(
                    {
                        "block": block,
                        "start_ms": round(lo, 1),
                        "end_ms": round(hi, 1),
                        "error_bits": block_bits[block],
                    }
                )
            if frame_start is not None:
                first_error = frame_start + layout.block_span_ms(min(block_bits))[0]
                span = (first_error, frame_start + layout.block_span_ms(max(block_bits))[1])
        if not bits:
            pattern: str | None = "clean"
        else:
            pattern = None if block_bits is None else error_pattern(block_bits)
        e.update(
            tier="matched",
            **_packet_ref(sender, pid),
            compared_bits=best["compared_bits"],
            runner_up=match["runner_up"],
            error_bits=len(bits),
            header_error_bits=header_bits,
            payload_error_bits=len(bits) - header_bits,
            error_bit_offsets=bits,
            error_byte_offsets=sorted({b // 8 for b in bits}),
            hop_start=match["_hop_start"],
            hop_limit=raw[_FLAGS_BYTE] & 0x07,
            hop_limit_suspect=suspect(_FLAGS_BYTE * 8, _FLAGS_BYTE * 8 + 3),
            relay_byte=relay,
            relay_byte_suspect=relay_suspect,
            relay_byte_seen=seen,
            near_miss=not seen and not relay_suspect,
            airtime_ms=None if airtime is None else round(airtime, 1),
            airtime_source=None
            if airtime is None
            else "recorded"
            if recorded is not None
            else "computed",
            frame_start_ms=None if frame_start is None else round(frame_start),
            blocks=blocks,
            first_error_ms=None if first_error is None else round(first_error),
            first_error_iso=None if first_error is None else iso_ms(round(first_error)),
            pattern=pattern,
            collider=None,
            colliders=[],
            _layout=layout,
            _first_error=first_error,
            _span=span,
        )

    @staticmethod
    def _relay_snr_check(
        e: dict[str, Any], resolver: _Resolver, own: dict[int, list[float]]
    ) -> dict[str, Any]:
        """Whether a corrupt frame's SNR fits a node on its relay byte as read. Each candidate
        on the byte is tested on its own median SNR (frames attributed to it over the baseline
        lookback, so a split byte's clusters stay apart): within RELAY_SNR_IMPLAUSIBLE_DB of the
        frame's fits. Implausible only when no candidate with an own SNR fits: the byte is wrong or
        something stronger overlapped. Attribution is unchanged."""
        if e["tier"] == "matched":
            byte = e["relay_byte"]
        else:
            byte = None if e["maybe"] is None else e["maybe"]["relay_byte"]
        res = None if byte is None else resolver.resolve(byte)
        node = None if res is None else res["resolved"]
        tested: list[tuple[int, float]] = []
        if res is not None:
            others = [c["nodenum"] for c in res["candidates"] if c["nodenum"] != node]
            for num in ([node] if node is not None else []) + others:
                if own.get(num):
                    tested.append((num, round(statistics.median(own[num]), 2)))
        median = next((m for num, m in tested if num == node), None)
        implausible: bool | None = None
        note: str | None = None
        if e["snr"] is not None and tested:
            fits = sorted(
                (abs(e["snr"] - m), num)
                for num, m in tested
                if abs(e["snr"] - m) < RELAY_SNR_IMPLAUSIBLE_DB
            )
            implausible = not fits
            if fits and all(num != node for _, num in fits):
                other = "the other node" if node is not None else "a node"
                note = f"fits {node_id(fits[0][1])}, {other} on 0x{byte:02x}"
        return {
            "relay_resolved_id": node_id(node),
            "relay_own_snr_db": median,
            "relay_candidate_snrs": [{"id": node_id(n), "own_snr_db": m} for n, m in tested],
            "relay_snr_implausible": implausible,
            "relay_snr_note": note,
        }

    def _colliders(
        self, e: dict[str, Any], window_ms: float, max_fraction: float
    ) -> list[dict[str, Any]]:
        """Copies heard, good or corrupt, that started within a block of `e`'s first error or
        were on air during its errored blocks, nearest start first."""
        layout: LoraLayout = e["_layout"]
        first, (lo, hi) = e["_first_error"], e["_span"]
        tol = layout.block_ms
        longest = lora_airtime_ms(
            256,
            layout.spread_factor,
            layout.bandwidth_khz,
            layout.coding_rate,
            layout.preamble_symbols,
        )
        t_lo, t_hi = math.floor(first - tol), math.ceil(max(first + tol, hi) + longest)
        out: list[dict[str, Any]] = []

        def consider(
            kind: str,
            rx_ms: int,
            airtime: float | None,
            ref: dict[str, Any] | None,
            verified: bool,
            relay: int | None,
            snr: float | None,
        ) -> None:
            if airtime is None:
                return
            start = rx_ms - airtime
            overlaps = start < hi and rx_ms > lo
            if not (abs(start - first) <= tol or overlaps):
                return
            ref = ref or dict.fromkeys(("sender", "sender_id", "packet_id", "packet_id_hex"))
            out.append(
                {
                    "kind": kind,
                    "rx_time_ms": rx_ms,
                    "start_ms": round(start),
                    "offset_ms": round(start - first, 1),
                    "overlaps": overlaps,
                    **ref,
                    "relay_byte": relay,
                    "verified": verified,
                    "same_packet": verified
                    and (ref["sender"], ref["packet_id"]) == (e["sender"], e["packet_id"]),
                    "snr": snr,
                }
            )

        for r in self._rows(
            f"SELECT rx_time_ms, sender, packet_id, relay_byte, size, airtime_ms, {self.cr_column},"
            f" snr FROM rx_frame WHERE {_RF_LAST_HOP} AND rx_time_ms BETWEEN ? AND ?",
            (t_lo, t_hi),
        ):
            consider(
                "frame",
                r["rx_time_ms"],
                self.copy_airtime_ms(r["rx_time_ms"], r["size"], r["airtime_ms"], r["cr"]),
                _packet_ref(r["sender"], r["packet_id"]),
                True,
                r["relay_byte"],
                r["snr"],
            )
        for r in self._corrupt_rows(t_lo, t_hi, newest_first=False):
            if r["id"] == e["_id"]:
                continue
            other = self._analyse_corrupt(r, window_ms, max_fraction)
            airtime = self.corrupt_airtime_ms(r["rx_time_ms"], r["size"], r["airtime_ms"])
            maybe = other.get("maybe")
            if other["tier"] == "matched":
                ref: dict[str, Any] | None = _packet_ref(other["sender"], other["packet_id"])
                relay, verified = other["relay_byte"], True
            else:
                ref = None if maybe is None else _packet_ref(maybe["from"], maybe["packet_id"])
                relay, verified = (None if maybe is None else maybe["relay_byte"]), False
            consider("corrupt", r["rx_time_ms"], airtime, ref, verified, relay, r["snr"])
        out.sort(key=lambda c: (abs(c["offset_ms"]), c["rx_time_ms"]))
        return out

    def _baseline_window(self, w: Window, hours: float) -> Window:
        """The frames per-node SNR baselines read: `hours` ending at `w`'s end (the newest
        frame when open), or the whole database when `hours` is 0 or the database is shorter.
        Bounds are clamped to the frames held, so they give the span actually read."""
        first, newest = self._one("SELECT MIN(rx_time_ms), MAX(rx_time_ms) FROM rx_frame")
        if first is None:
            return Window(None, None, None, None)
        if hours == 0:
            return Window(None, None, first, newest)
        end = newest if w.end is None else min(w.end, newest)
        start = max(first, end - round(hours * 3_600_000))
        return Window(None, None, min(start, end), end)

    def _corrupt_relay_counts(self, w: Window) -> Counter[int]:
        """Matched CRC-failed relayed copies per relay byte, with the default match settings.
        Only a relay byte and hop limit in blocks with no detected errors count."""
        counts: Counter[int] = Counter()
        if not self.has_corrupt:
            return counts
        for row in self._corrupt_rows(w.start, w.end):
            e = self._analyse_corrupt(row, CORRUPT_WINDOW_S * 1000, CORRUPT_MAX_ERROR_FRACTION)
            if e["tier"] != "matched" or e["relay_byte_suspect"] or e["hop_limit_suspect"]:
                continue
            hs = e["hop_start"]
            if e["relay_byte"] and hs is not None and hs > e["hop_limit"]:
                counts[e["relay_byte"]] += 1
        return counts

    def corrupt(
        self,
        since: TimeArg = None,
        until: TimeArg = None,
        limit: int = DEFAULT_LIMIT,
        match_window_s: float = CORRUPT_WINDOW_S,
        max_error_fraction: float = CORRUPT_MAX_ERROR_FRACTION,
        bucket_s: int = CORRUPT_BUCKET_S,
        baseline_hours: float = CORRUPT_BASELINE_HOURS,
    ) -> dict[str, Any]:
        """CRC-failed frames (rx_corrupt): matched to a good copy where one confirms the packet,
        with where and when the errors fell and what may have collided; the rest unverified.
        Relay SNR baselines read `baseline_hours` ending at the window's end (0: every frame)."""
        _check_limit(limit)
        if not 0 < match_window_s <= 3600:
            raise MeshMapError(
                f"match_window_s must be above 0 and at most 3600, got {match_window_s}"
            )
        if not 0 < max_error_fraction <= 0.5:
            raise MeshMapError(
                f"max_error_fraction must be above 0 and at most 0.5, got {max_error_fraction}"
            )
        if not 60 <= bucket_s <= 604_800:
            raise MeshMapError(f"bucket_s must be between 60 and 604800, got {bucket_s}")
        if not 0 <= baseline_hours <= CORRUPT_BASELINE_MAX_HOURS:
            raise MeshMapError(
                f"baseline_hours must be 0 (the whole database) to"
                f" {CORRUPT_BASELINE_MAX_HOURS:g}, got {baseline_hours}"
            )
        w = self.window(since, until)
        base = self._baseline_window(w, baseline_hours)
        window_ms = match_window_s * 1000
        notes = self._notes(w) + self._corrupt_notes()
        tiers = dict.fromkeys(CORRUPT_TIERS, 0)
        patterns = dict.fromkeys(CORRUPT_PATTERNS, 0)
        near: Counter[int] = Counter()
        same_packet = untimed = 0
        frames: list[dict[str, Any]] = []
        span_ms = bucket_s * 1000
        buckets: dict[int, dict[str, int]] = defaultdict(lambda: {"corrupt": 0, "good": 0})
        resolver = _Resolver(self)
        own: dict[int, list[float]] | None = None
        for row in self._corrupt_rows(w.start, w.end) if self.has_corrupt else []:
            e = self._analyse_corrupt(row, window_ms, max_error_fraction)
            tiers[e["tier"]] += 1
            buckets[row["rx_time_ms"] // span_ms * span_ms]["corrupt"] += 1
            if e["tier"] == "matched":
                if e["pattern"] is not None:
                    patterns[e["pattern"]] += 1
                if e["near_miss"]:
                    near[e["relay_byte"]] += 1
                if e["pattern"] == "scattered":
                    # Lone bit errors look like noise, not an overlap: no collider to name.
                    e["collider"] = "n/a"
                elif e["_first_error"] is not None:
                    e["colliders"] = self._colliders(e, window_ms, max_error_fraction)
                    e["collider"] = (
                        "same_packet"
                        if any(c["same_packet"] for c in e["colliders"])
                        else "other"
                        if e["colliders"]
                        else "unheard"
                    )
                    same_packet += e["collider"] == "same_packet"
                elif e["error_bits"] and e["_layout"] is None:
                    untimed += 1
            if e["tier"] in ("matched", "unverified"):
                if own is None:
                    own = self._transmitted(base, resolver)[2]
                frames.append(
                    {
                        **{k: v for k, v in e.items() if not k.startswith("_")},
                        **self._relay_snr_check(e, resolver, own),
                    }
                )
        if (
            tiers["unverified"]
            and not tiers["matched"]
            and self.has_payload
            and not list(self._rows("SELECT 1 FROM rx_frame WHERE payload IS NOT NULL LIMIT 1"))
        ):
            notes.append("no rx_frame row has a payload yet, so no frame can be matched")
        if untimed:
            notes.append(
                f"{untimed} matched frames have no session row for their modem settings: their"
                " blocks, pattern and colliders are unknown"
            )
        for r in self._rows(
            f"SELECT rx_time_ms / {span_ms} * {span_ms} AS b, COUNT(*) FROM rx_frame"
            f" WHERE {_RF_LAST_HOP} AND {_in_window()} GROUP BY b",
            w.params(),
        ):
            buckets[r[0]]["good"] += r[1]
        return {
            **self._header(w),
            "match_window_s": match_window_s,
            "max_error_fraction": max_error_fraction,
            "bucket_s": bucket_s,
            "baseline_hours": baseline_hours,
            "baseline_start_ms": base.start,
            "baseline_end_ms": base.end,
            "baseline_start_iso": iso_ms(base.start),
            "baseline_end_iso": iso_ms(base.end),
            "baseline_span_h": (
                None
                if base.start is None or base.end is None
                else round((base.end - base.start) / 3_600_000, 2)
            ),
            "tiers": tiers,
            "patterns": patterns,
            "near_misses_by_relay_byte": {f"0x{b:02x}": n for b, n in sorted(near.items())},
            "same_packet_colliders": same_packet,
            "buckets": [
                {
                    "start_ms": t,
                    "start_iso": iso_ms(t),
                    **b,
                    "corrupt_ratio": round(b["corrupt"] / (b["corrupt"] + b["good"]), 3),
                }
                for t, b in sorted(buckets.items())
            ],
            "total": len(frames),
            "truncated": len(frames) > limit,
            "frames": frames[:limit],
            "notes": notes,
        }

    # ---- per transmitter: frequency error, sampled RSSI

    def _corrupt_transmitter(self, row: sqlite3.Row) -> tuple[str, int] | None:
        """The transmitter of a CRC-failed frame, ("direct", sender) or ("relay_byte", byte),
        when a good copy matches it and the bytes that name it are not in an errored block."""
        c = self._analyse_corrupt(row, CORRUPT_WINDOW_S * 1000, CORRUPT_MAX_ERROR_FRACTION)
        hs = c.get("hop_start")
        if c["tier"] != "matched" or c["hop_limit_suspect"] or hs is None:
            return None
        if hs == c["hop_limit"]:
            return ("direct", c["sender"])
        if hs > c["hop_limit"] and not c["relay_byte_suspect"]:
            return ("relay_byte", c["relay_byte"])
        return None

    def fei(
        self,
        since: TimeArg = None,
        until: TimeArg = None,
        limit: int = DEFAULT_LIMIT,
        min_frames: int = 1,
    ) -> dict[str, Any]:
        """The radio's frequency error estimate (rx_frame/rx_corrupt fei_hz) per transmitter of
        a copy: its sender when heard direct, its relay byte when relayed. Good copies by coding
        rate; CRC-failed frames where a good copy confirms the packet and the transmitter."""
        _check_limit(limit)
        if min_frames < 1:
            raise MeshMapError(f"min_frames must be at least 1, got {min_frames}")
        w = self.window(since, until)
        notes = self._notes(w)
        groups: dict[tuple[str, int], dict[str, Any]] = {}

        def group(kind: str, key: int) -> dict[str, Any]:
            g = groups.get((kind, key))
            if g is None:
                g = groups[(kind, key)] = {"good": [], "by_cr": defaultdict(list), "corrupt": []}
            return g

        counts = {"frames": 0, "frames_with_fei": 0, "corrupt": 0, "corrupt_with_fei": 0}
        unattributed: list[float] = []
        if self.has_fei:
            for kind, col, where in (
                ("direct", "sender", _DIRECT),
                ("relay_byte", "relay_byte", _RELAYED),
            ):
                for r in self._rows(
                    f"SELECT {col} AS k, {self.cr_column}, fei_hz FROM rx_frame"
                    f" WHERE {where} AND fei_hz IS NOT NULL AND {_in_window()}",
                    w.params(),
                ):
                    g = group(kind, r["k"])
                    g["good"].append(r["fei_hz"])
                    if r["cr"] is not None:
                        g["by_cr"][r["cr"]].append(r["fei_hz"])
            for r in self._rows(
                "SELECT COUNT(*), COUNT(fei_hz) FROM rx_frame"
                f" WHERE {_RF_LAST_HOP} AND {_in_window()}",
                w.params(),
            ):
                counts["frames"], counts["frames_with_fei"] = r[0], r[1]
            for row in self._corrupt_rows(w.start, w.end) if self.has_corrupt else []:
                counts["corrupt"] += 1
                if row["fei_hz"] is None:
                    continue
                counts["corrupt_with_fei"] += 1
                tx = self._corrupt_transmitter(row)
                if tx is None:
                    unattributed.append(row["fei_hz"])
                else:
                    group(*tx)["corrupt"].append(row["fei_hz"])
        else:
            notes.append(
                f"schema v{self.version} has no fei_hz: meshtasticd writes it from schema v2"
            )
        if self.has_fei and counts["frames"] and not counts["frames_with_fei"]:
            notes.append(
                "no LoRa copy has fei_hz: the radio does not report it (SX126x only), or the"
                " database was recorded from receive reports, which carry none"
            )
        resolver = _Resolver(self)
        medians = [
            statistics.median(g["good"]) for g in groups.values() if len(g["good"]) >= min_frames
        ]
        common = statistics.median(medians) if medians else None
        entries = []
        for (kind, key), g in groups.items():
            if len(g["good"]) + len(g["corrupt"]) < min_frames:
                continue
            good, bad = g["good"], g["corrupt"]
            e = _transmitter(kind, key, resolver)
            median = statistics.median(good) if good else None
            e.update(
                frames=len(good),
                fei_hz=_spread(good),
                offset_from_common_hz=None
                if median is None or common is None
                else round(median - common, 1),
                by_cr=[
                    {"cr": cr, "frames": len(v), "fei_hz": _spread(v)}
                    for cr, v in sorted(g["by_cr"].items())
                ],
                corrupt_frames=len(bad),
                corrupt_fei_hz=_spread(bad),
                corrupt_minus_good_median_hz=None
                if median is None or not bad
                else round(statistics.median(bad) - median, 1),
            )
            entries.append(e)
        entries.sort(
            key=lambda e: (
                -(e["frames"] + e["corrupt_frames"]),
                e["kind"],
                e["relay_byte"] or e["nodenum"] or 0,
            )
        )
        if medians:
            notes.append(
                "fei_hz is relative to this radio's own crystal: common_offset_hz, the median"
                " of the transmitters' medians, is mostly this radio's offset, and each"
                " transmitter's offset_from_common_hz is its own"
            )
        return {
            **self._header(w),
            "min_frames": min_frames,
            **counts,
            "common_offset_hz": None if common is None else round(common, 1),
            "corrupt_unattributed": len(unattributed),
            "corrupt_unattributed_fei_hz": _spread(unattributed),
            "total": len(entries),
            "truncated": len(entries) > limit,
            "transmitters": entries[:limit],
            "notes": notes,
        }

    def frame_rssi(
        self,
        since: TimeArg = None,
        until: TimeArg = None,
        limit: int = DEFAULT_LIMIT,
        min_frames: int = 1,
    ) -> dict[str, Any]:
        """RSSI sampled during each frame's airtime (schema v3) against the frame's own RSSI:
        rise = rssi_max - rssi, span = rssi_max - rssi_min. Good copies against CRC-failed
        frames, overall and per transmitter (sender when direct, relay byte when relayed)."""
        _check_limit(limit)
        if min_frames < 1:
            raise MeshMapError(f"min_frames must be at least 1, got {min_frames}")
        w = self.window(since, until)
        notes = self._notes(w)
        groups: dict[tuple[str, int], dict[str, list[float]]] = {}

        def group(kind: str, key: int) -> dict[str, list[float]]:
            g = groups.get((kind, key))
            if g is None:
                g = groups[(kind, key)] = {"rise": [], "span": [], "c_rise": [], "c_span": []}
            return g

        counts = {"frames": 0, "frames_sampled": 0, "corrupt": 0, "corrupt_sampled": 0}
        good: dict[str, list[float]] = {"rise": [], "span": [], "n": []}
        bad: dict[str, list[float]] = {"rise": [], "span": [], "n": []}
        sampled = "rssi_n IS NOT NULL AND rssi IS NOT NULL"
        if self.has_rssi_samples:
            for kind, col, where in (
                ("direct", "sender", _DIRECT),
                ("relay_byte", "relay_byte", _RELAYED),
            ):
                for r in self._rows(
                    f"SELECT {col} AS k, rssi, rssi_min, rssi_max FROM rx_frame"
                    f" WHERE {where} AND {sampled} AND {_in_window()}",
                    w.params(),
                ):
                    g = group(kind, r["k"])
                    g["rise"].append(r["rssi_max"] - r["rssi"])
                    g["span"].append(r["rssi_max"] - r["rssi_min"])
            for r in self._rows(
                f"SELECT COUNT(*), COUNT(rssi_n) FROM rx_frame WHERE {_RF_LAST_HOP} AND"
                f" {_in_window()}",
                w.params(),
            ):
                counts["frames"], counts["frames_sampled"] = r[0], r[1]
            for r in self._rows(
                f"SELECT rssi, rssi_n, rssi_min, rssi_max FROM rx_frame WHERE {_RF_LAST_HOP}"
                f" AND {sampled} AND {_in_window()}",
                w.params(),
            ):
                good["rise"].append(r["rssi_max"] - r["rssi"])
                good["span"].append(r["rssi_max"] - r["rssi_min"])
                good["n"].append(r["rssi_n"])
            for row in self._corrupt_rows(w.start, w.end) if self.has_corrupt else []:
                counts["corrupt"] += 1
                if row["rssi_n"] is None or row["rssi"] is None:
                    continue
                counts["corrupt_sampled"] += 1
                rise, span = row["rssi_max"] - row["rssi"], row["rssi_max"] - row["rssi_min"]
                bad["rise"].append(rise)
                bad["span"].append(span)
                bad["n"].append(row["rssi_n"])
                tx = self._corrupt_transmitter(row)
                if tx is not None:
                    group(*tx)["c_rise"].append(rise)
                    group(*tx)["c_span"].append(span)
        else:
            notes.append(
                f"schema v{self.version} has no RSSI samples: meshtasticd writes them from"
                " schema v3"
            )
        if (
            self.has_rssi_samples
            and counts["frames"] + counts["corrupt"]
            and not counts["frames_sampled"] + counts["corrupt_sampled"]
        ):
            notes.append(_NO_SAMPLES_NOTE)

        def diff(c: list[float], g: list[float]) -> float | None:
            return round(statistics.median(c) - statistics.median(g), 1) if c and g else None

        resolver = _Resolver(self)
        entries = []
        for (kind, key), g in groups.items():
            if len(g["rise"]) + len(g["c_rise"]) < min_frames:
                continue
            e = _transmitter(kind, key, resolver)
            e.update(
                frames=len(g["rise"]),
                rise_db=_spread(g["rise"]),
                span_db=_spread(g["span"]),
                corrupt_frames=len(g["c_rise"]),
                corrupt_rise_db=_spread(g["c_rise"]),
                corrupt_span_db=_spread(g["c_span"]),
                corrupt_minus_good_median_db={
                    "rise": diff(g["c_rise"], g["rise"]),
                    "span": diff(g["c_span"], g["span"]),
                },
            )
            entries.append(e)
        entries.sort(
            key=lambda e: (
                -(e["frames"] + e["corrupt_frames"]),
                e["kind"],
                e["relay_byte"] or e["nodenum"] or 0,
            )
        )
        return {
            **self._header(w),
            "min_frames": min_frames,
            **counts,
            "good": {
                "samples_per_frame": _spread(good["n"]),
                "rise_db": _spread(good["rise"]),
                "span_db": _spread(good["span"]),
            },
            "corrupt_frames": {
                "samples_per_frame": _spread(bad["n"]),
                "rise_db": _spread(bad["rise"]),
                "span_db": _spread(bad["span"]),
            },
            "corrupt_minus_good_median_db": {
                "rise": diff(bad["rise"], good["rise"]),
                "span": diff(bad["span"], good["span"]),
            },
            "total": len(entries),
            "truncated": len(entries) > limit,
            "transmitters": entries[:limit],
            "notes": notes,
        }

    # ---- sampled noise

    def sampled_noise(
        self,
        since: TimeArg = None,
        until: TimeArg = None,
        bucket_s: int = SAMPLED_NOISE_BUCKET_S,
        limit: int = DEFAULT_LIMIT,
    ) -> dict[str, Any]:
        """The noise table (schema v3) per `bucket_s`: the RSSI samples' n, min, mean and max,
        with the LoRa copies and CRC-failed frames received in each bucket, and the corrupt
        share by quartile of bucket max noise."""
        _check_limit(limit)
        if not NOISE_ROW_MS // 1000 <= bucket_s <= 604_800 or bucket_s * 1000 % NOISE_ROW_MS:
            raise MeshMapError(
                f"bucket_s must be a multiple of {NOISE_ROW_MS // 1000} between"
                f" {NOISE_ROW_MS // 1000} and 604800, got {bucket_s}"
            )
        w = self.window(since, until)
        notes = self._notes(w)
        span_ms = bucket_s * 1000
        buckets: dict[int, dict[str, Any]] = {}

        def bucket(t: int) -> dict[str, Any]:
            start = t // span_ms * span_ms
            b = buckets.get(start)
            if b is None:
                b = buckets[start] = {
                    "n": 0,
                    "min": None,
                    "max": None,
                    "sum": 0.0,
                    "frames": 0,
                    "corrupt": 0,
                }
            return b

        if self.has_noise:
            for r in self._rows(
                f"SELECT t_ms, n, min, mean, max FROM noise WHERE {_in_window('t_ms')}",
                w.params(),
            ):
                b = bucket(r["t_ms"])
                b["n"] += r["n"]
                b["sum"] += r["mean"] * r["n"]
                b["min"] = r["min"] if b["min"] is None else min(b["min"], r["min"])
                b["max"] = r["max"] if b["max"] is None else max(b["max"], r["max"])
            for r in self._rows(
                f"SELECT rx_time_ms FROM rx_frame WHERE {_RF_LAST_HOP} AND {_in_window()}",
                w.params(),
            ):
                bucket(r[0])["frames"] += 1
            for r in self._corrupt_rows(w.start, w.end) if self.has_corrupt else []:
                bucket(r["rx_time_ms"])["corrupt"] += 1
        else:
            notes.append(
                f"schema v{self.version} has no noise table: meshtasticd writes it from schema v3"
            )
        rows = []
        for start, b in sorted(buckets.items()):
            rows.append(
                {
                    "start_ms": start,
                    "start_iso": iso_ms(start),
                    "samples": b["n"],
                    "noise_dbm": None
                    if not b["n"]
                    else {
                        "min": b["min"],
                        "mean": round(b["sum"] / b["n"], 1),
                        "max": b["max"],
                    },
                    "frames": b["frames"],
                    "corrupt": b["corrupt"],
                }
            )
        sampled = [r for r in rows if r["samples"]]
        if self.has_noise and rows and not sampled:
            notes.append(_NO_SAMPLES_NOTE)
        ranked = sorted(sampled, key=lambda r: (r["noise_dbm"]["max"], r["start_ms"]))
        quartiles = []
        if len(ranked) >= 4:
            for q in range(4):
                part = ranked[q * len(ranked) // 4 : (q + 1) * len(ranked) // 4]
                frames = sum(r["frames"] for r in part)
                corrupt = sum(r["corrupt"] for r in part)
                quartiles.append(
                    {
                        "quartile": q + 1,
                        "noise_max_dbm": {
                            "min": part[0]["noise_dbm"]["max"],
                            "max": part[-1]["noise_dbm"]["max"],
                        },
                        "buckets": len(part),
                        "frames": frames,
                        "corrupt": corrupt,
                        "corrupt_ratio": round(corrupt / (corrupt + frames), 3)
                        if corrupt + frames
                        else None,
                    }
                )
        elif sampled:
            notes.append(
                f"{len(sampled)} sampled bucket(s): by_noise_max needs at least 4; try a"
                " smaller bucket_s or a longer window"
            )
        total = sum(r["samples"] for r in sampled)
        return {
            **self._header(w),
            "bucket_s": bucket_s,
            "samples": total,
            "noise_dbm": None
            if not total
            else {
                "min": min(r["noise_dbm"]["min"] for r in sampled),
                "mean": round(sum(buckets[r["start_ms"]]["sum"] for r in sampled) / total, 1),
                "max": max(r["noise_dbm"]["max"] for r in sampled),
                "median_bucket_mean": round(
                    statistics.median(r["noise_dbm"]["mean"] for r in sampled), 1
                ),
            },
            "buckets_sampled": len(sampled),
            "frames": sum(r["frames"] for r in rows),
            "corrupt": sum(r["corrupt"] for r in rows),
            "corrupt_in_unsampled_buckets": sum(r["corrupt"] for r in rows if not r["samples"]),
            "by_noise_max": quartiles,
            "total": len(rows),
            "truncated": len(rows) > limit,
            "buckets": rows[-limit:],
            "notes": notes,
        }

    def query(self, sql: str, limit: int = 200) -> dict[str, Any]:
        """Run one SELECT (or WITH ... SELECT) statement and return up to `limit` rows."""
        _check_limit(limit, QUERY_MAX_ROWS)
        stmt = sql.strip().rstrip(";").strip()
        if _first_keyword(stmt) not in ("select", "with"):
            raise MeshMapError("only a single SELECT or WITH ... SELECT statement is allowed")
        self._arm(QUERY_TIME_LIMIT_S)
        try:
            cur = self.conn.execute(stmt)
            rows = cur.fetchmany(limit + 1)
        except sqlite3.ProgrammingError as exc:
            raise MeshMapError(f"only a single statement is allowed ({exc})") from exc
        except sqlite3.DatabaseError as exc:
            if "not authorized" in str(exc):
                raise MeshMapError(
                    f"statement not allowed: meshmap queries are reads only ({exc})"
                ) from exc
            if "interrupted" in str(exc):
                raise MeshMapError(f"query stopped after {QUERY_TIME_LIMIT_S:g} s") from exc
            raise MeshMapError(f"query failed: {exc}") from exc
        columns = [d[0] for d in cur.description or ()]
        return {
            "columns": columns,
            "rows": [[_cell(v) for v in row] for row in rows[:limit]],
            "row_count": min(len(rows), limit),
            "truncated": len(rows) > limit,
        }


SELF_ID = "self"
# Graph node kinds, strongest first: a node seen as more than one keeps the stronger kind.
_KIND_RANK = {
    "self": 0,
    "neighbour": 1,
    "ambiguous_neighbour": 2,
    "origin": 3,
    "mqtt_only": 4,
    "route_only": 5,
}
_LINK_RANK = {"neighbour": 0, "path": 1, "mqtt": 2, "observed": 3}

# Which rx_frame rows an analysis reads. Every LoRa copy our radio heard is last-hop RF
# evidence: its relay byte, SNR and RSSI were measured on the hop to us (_RF_LAST_HOP). A copy
# carrying via_mqtt was put on air by a gateway that downlinked it from MQTT, so its hop counts
# add the origin -> uplink path to the downlink one: anything about the origin (the hops it took,
# whether we heard it directly, the frames it originated) reads _ORIGIN_RF, which leaves those out.
_RF_LAST_HOP = f"transport IN {LORA_TRANSPORTS}"
_NO_SAMPLES_NOTE = (
    "no RSSI samples: sampling is off (MeshMap.RssiSampleMs in config.yaml), or the database"
    " was recorded from receive reports, which carry none"
)
_ORIGIN_RF = f"{_RF_LAST_HOP} AND via_mqtt = 0"
# A frame our radio heard straight from its sender: no hops taken, over LoRa, not via MQTT.
_DIRECT = f"hop_start IS NOT NULL AND hop_start = hop_limit AND {_ORIGIN_RF}"
# A frame our radio heard from a node its relay byte names, a relay: hops taken. A gateway
# rebroadcasts a via_mqtt copy one hop down like any relay, so its copy is one of these too.
_RELAYED = (
    f"hop_start IS NOT NULL AND relay_byte IS NOT NULL AND hop_start > hop_limit AND {_RF_LAST_HOP}"
)


def _quality_rank(e: dict[str, Any]) -> tuple[int, float, str]:
    """Saturated links first by RSSI, then the rest by SNR, strongest first."""
    if e["rank_by"] == "rssi":
        return (0, -e["rssi"]["median"], e["id"])
    if e["snr"] is not None:
        return (1, -e["snr"]["median"], e["id"])
    return (2, 0.0, e["id"])


def _relayed(r: sqlite3.Row) -> bool:
    """A LoRa copy whose transmitter its relay byte names (`_RELAYED`). A via_mqtt copy with no
    hops used is not one: no standard gateway sends it (see MQTT_NONSTANDARD_NOTE)."""
    hs, hl = r["hop_start"], r["hop_limit"]
    if hs is None or hl is None or not r["relay_byte"]:
        return False
    return hs > hl


def _mqtt_note(copies: int) -> list[str]:
    """The label for a result that counts via-MQTT copies."""
    if not copies:
        return []
    return [
        f"includes {copies} via-MQTT cop{'y' if copies == 1 else 'ies'}: LoRa frames a gateway"
        " downlinked from MQTT and put on air; their relay byte, SNR and RSSI are measured on the"
        " last hop, but their hop counts add the origin's path to its uplink gateway to the"
        " downlink one, so origin-side fields leave them out"
    ]


def _entry_note(hops: int) -> str:
    """What a via-MQTT entry copy with `hops` used says of its relay."""
    if hops == 0:
        return MQTT_NONSTANDARD_NOTE
    return MQTT_GATEWAY_NOTE if hops == 1 else MQTT_UPSTREAM_NOTE


def _mqtt_only_note(count: int) -> list[str]:
    if not count:
        return []
    return [
        f"{count} mqtt_only node{'s' if count != 1 else ''}: heard only through an MQTT gateway;"
        " each mqtt link runs to the entry point it came through (the gateway, or the relay"
        " nearest us on its side when the link's direct is false), not over RF"
    ]


def _coarse(d: dict[str, Any], precise: bool, units: str = "km") -> dict[str, Any]:
    """`d`'s distance_m rounded to DISTANCE_STEP `units`, and its uncertainty raised to at least
    that and rounded up to it; `d` itself when `precise` or without a distance. distance_note
    still says what the precise figures do."""
    if precise or d["distance_m"] is None:
        return d
    step = DISTANCE_STEP * METRES_PER_UNIT[units]
    near = round(d["distance_m"] / step) * step
    up = max(1, math.ceil(round((d["distance_uncertainty_m"] or 0) / step, 6))) * step
    return {**d, "distance_m": round(near, 1), "distance_uncertainty_m": round(up, 1)}


_UNKNOWN_HOP_NOTE = [
    "an unknown hop is a relay that forwarded the traceroute without adding itself; when it is"
    " the relay that sent us the copy, relay_byte names it"
]
_NO_APPEND_NOTE = (
    "route_append never: the relay forwarded traceroutes without adding itself to the route,"
    " so it runs firmware that does not, or lacks the channel key and forwards them undecoded;"
    " mixed: it did both, or the byte is shared and the copies that did not came from another"
    " node on it than traceroutes_appended_by"
)


def _withheld(pos: dict[str, Any] | None) -> dict[str, Any] | None:
    """Our own position without its coordinates: printed beside rounded distances, it would
    give away the location they are rounded to hide. The rest of the fix stays."""
    if pos is None:
        return None
    return {**pos, "latitude": None, "longitude": None, "altitude": None, "withheld": True}


def _own_packets(rows: Iterable[sqlite3.Row]) -> tuple[dict[int, set[int]], dict[int, set[int]]]:
    """Per sender, the packets of its own we heard over LoRa (not via MQTT, 2.3+ hop fields),
    and those of them heard directly: no hops used, relay byte its own. Our own node is never
    a neighbour, so its entry goes unread."""
    sent: dict[int, set[int]] = defaultdict(set)
    direct: dict[int, set[int]] = defaultdict(set)
    for r in rows:
        sender, hs, hl = r["sender"], r["hop_start"], r["hop_limit"]
        if hs is None or hl is None or r["via_mqtt"]:
            continue
        sent[sender].add(r["packet_id"])
        if hs == hl and r["relay_byte"] == sender & 0xFF:
            direct[sender].add(r["packet_id"])
    return sent, direct


def _traceroute_copies(w: Window, resolver: _Resolver) -> Counter[int]:
    """Per node, the traceroute copies in `w` it sent us: the last hop of the route, ending in
    the copy's relay byte."""
    return Counter(
        node
        for (t, _, _), node in resolver.copy_tx.items()
        if (w.start is None or t >= w.start) and (w.end is None or t <= w.end)
    )


def _neighbour_evidence(
    num: int | None,
    byte: int,
    sent: dict[int, set[int]],
    direct: dict[int, set[int]],
    relayed: int,
    traceroutes: Counter[int],
    res: dict[str, Any],
) -> dict[str, Any]:
    """Why `num` (None: an unresolved relay byte) is a neighbour, as counts: its own packets
    heard directly of those we heard, copies it relayed to us, traceroute copies it sent us,
    and the other known nodes sharing its relay byte; the byte's resolver method a detail."""
    packets = sent.get(num, set()) if num is not None else set()
    return {
        "own_packets": len(packets),
        "own_packets_direct": len(packets & direct.get(num, set())) if num is not None else 0,
        "relayed_copies": relayed,
        "traceroute_copies": traceroutes.get(num, 0) if num is not None else 0,
        "relay_byte": byte,
        "shares_relay_byte_with": [c["node_id"] for c in res["candidates"] if c["nodenum"] != num],
        "relay_byte_method": res["method"],
        "relay_byte_resolved_id": res["resolved_id"],
        "relay_byte_split": res["split"],
    }


def _resolve_bytes(
    rows: Iterable[sqlite3.Row], resolver: _Resolver, repeats: dict[int, dict[str, Any]]
) -> dict[int, dict[str, Any]]:
    """Each relay byte in `rows` resolved once over all its copies, so SNR clusters can split
    it and a repeat in one packet proves a collision."""
    byte_snrs: dict[int, list[float]] = defaultdict(list)
    for r in rows:
        if _relayed(r) and r["snr"] is not None:
            byte_snrs[r["relay_byte"]].append(r["snr"])
    return {
        b: resolver.resolve(b, byte_snrs.get(b), repeats.get(b))
        for b in byte_snrs.keys() | repeats.keys()
    }


def default_snapshot_path() -> Path:
    from .config import mcp_data_dir

    return mcp_data_dir() / "meshmap" / f"meshmap-{time.strftime('%Y%m%d-%H%M%S')}.db"


def snapshot(
    db: str | os.PathLike[str] | None = None, dest: str | os.PathLike[str] | None = None
) -> dict[str, Any]:
    """Copy the database consistently with SQLite's backup API to a new single file."""
    with open_db(db) as src:
        out = Path(dest).expanduser() if dest else default_snapshot_path()
        if out.exists():
            raise MeshMapError(f"{out} already exists; choose a new dest")
        out.parent.mkdir(parents=True, exist_ok=True)
        copy = sqlite3.connect(out)
        src.conn.set_progress_handler(None, 0)
        try:
            src.conn.backup(copy)
            copy.execute("PRAGMA journal_mode=DELETE")
            frames = copy.execute("SELECT COUNT(*) FROM rx_frame").fetchone()[0]
        except sqlite3.DatabaseError as exc:
            copy.close()
            out.unlink(missing_ok=True)
            raise MeshMapError(f"snapshot of {src.path} failed: {exc}") from exc
        copy.close()
        return {
            "source": str(src.path),
            "path": str(out),
            "bytes": out.stat().st_size,
            "schema_version": src.version,
            "frames": frames,
        }


def run(
    fn: Callable[[MeshMap], dict[str, Any]], db: str | os.PathLike[str] | None = None
) -> dict[str, Any]:
    """Open the database, run one analysis on it, and close it."""
    with open_db(db) as mm:
        return fn(mm)
