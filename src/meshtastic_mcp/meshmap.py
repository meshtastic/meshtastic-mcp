# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Read-only access to a meshtasticd MeshMap database, and the analyses the meshmap tools run.

meshtasticd's MeshMap module records every copy of every frame its radio hears into SQLite
(`MeshMap: Enabled: true` in config.yaml). This module opens that file read-only behind an
authorizer that allows nothing but reads, and derives per-node, per-link, per-relay and
per-traceroute views from it. The MCP tools and the `meshtastic-mcp meshmap` CLI share it.
"""

from __future__ import annotations

import math
import os
import re
import sqlite3
import statistics
import time
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import quote

DB_ENV = "MESHTASTIC_MCP_MESHMAP_DB"
DEFAULT_DB = Path("/var/lib/meshtasticd/meshmap.db")
DB_FILENAME = "meshmap.db"

SUPPORTED_VERSIONS = (1, 2)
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
TABLES = ("rx_frame", "node", "link", "remote_report", "route_hop", "position", "session")

_V1_NOTE = (
    "schema v1: no session table, so our own node and the modem settings are unknown; our own "
    "echoes are not set apart and airtime is unavailable"
)


class MeshMapError(Exception):
    """The database cannot be opened, read or queried; the message says why and what to do."""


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
    if version > max(SUPPORTED_VERSIONS):
        raise MeshMapError(
            f"{path} has meshmap schema v{version}; this meshtastic-mcp reads "
            f"v{SUPPORTED_VERSIONS[0]}-v{SUPPORTED_VERSIONS[-1]}. Upgrade meshtastic-mcp"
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


# ---------- helpers ---------------------------------------------------------


def node_id(nodenum: int | None) -> str | None:
    return None if nodenum is None else f"!{nodenum & 0xFFFFFFFF:08x}"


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


def _check_limit(limit: int, cap: int = MAX_LIMIT) -> None:
    if not 1 <= limit <= cap:
        raise MeshMapError(f"limit must be between 1 and {cap}, got {limit}")


def _cell(value: Any) -> Any:
    return value.hex() if isinstance(value, bytes | bytearray | memoryview) else value


_COMMENT = re.compile(r"\A\s*(?:--[^\n]*(?:\n|\Z)|/\*.*?\*/)", re.S)


def _first_keyword(sql: str) -> str:
    rest = sql
    while True:
        m = _COMMENT.match(rest)
        if not m:
            break
        rest = rest[m.end() :]
    word = re.match(r"\s*([A-Za-z]+)", rest)
    return word.group(1).lower() if word else ""


class MeshMap:
    """An open, read-only meshmap database. Use `open_db`, ideally as a context manager."""

    def __init__(self, conn: sqlite3.Connection, path: Path, version: int) -> None:
        self.conn = conn
        self.path = path
        self.version = version
        self.sessions: list[dict[str, Any]] = self._load_sessions() if version >= 2 else []
        self.our_nodes: frozenset[int] = frozenset(s["our_nodenum"] for s in self.sessions)
        self._session_starts_ms = [s["started_at"] * 1000 for s in self.sessions]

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
                    f"stopped after {limit_s:g} s; narrow since_hours, or analyse a snapshot"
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

    def frame_airtime_ms(self, rx_time_ms: int, size: int) -> float | None:
        s = self.session_at(rx_time_ms)
        if s is None:
            return None
        return lora_airtime_ms(
            size + HEADER_BYTES,
            s["spread_factor"],
            s["bandwidth_khz"],
            s["coding_rate"],
            s["preamble_symbols"],
        )

    def _cutoff_ms(self, since_hours: float | None) -> int | None:
        """Window start: `since_hours` before the newest frame, so a copied database still works."""
        if since_hours is None:
            return None
        if since_hours <= 0:
            raise MeshMapError(f"since_hours must be positive, got {since_hours}")
        newest = self._one("SELECT MAX(rx_time_ms) FROM rx_frame")[0]
        return None if newest is None else int(newest - since_hours * 3_600_000)

    def _notes(self) -> list[str]:
        notes = [] if self.version >= 2 else [_V1_NOTE]
        if self.version >= 2 and not self.sessions:
            notes.append("no session row yet, so our own node and the modem settings are unknown")
        return notes

    def _header(self, since_hours: float | None, cutoff: int | None) -> dict[str, Any]:
        return {
            "db": str(self.path),
            "schema_version": self.version,
            "since_hours": since_hours,
            "window_start_ms": cutoff,
        }

    def _known_nodes(self) -> dict[int, int | None]:
        """Every nodenum we know, mapped to its role: senders, plus traceroute hops."""
        known: dict[int, int | None] = {}
        for r in self._rows(
            "SELECT nodenum FROM route_hop WHERE nodenum IS NOT NULL GROUP BY nodenum"
        ):
            known[r[0]] = None
        for r in self._rows("SELECT nodenum, role FROM node"):
            known[r[0]] = r[1]
        return known

    def _candidates(self, relay_byte: int, known: dict[int, int | None]) -> list[dict[str, Any]]:
        return [
            {"nodenum": n, "node_id": node_id(n), "role": role, "role_name": role_name(role)}
            for n, role in sorted(known.items())
            if n & 0xFF == relay_byte and n not in self.our_nodes
        ]

    def _our_node(self, rx_time_ms: int) -> int | None:
        s = self.session_at(rx_time_ms)
        return None if s is None else int(s["our_nodenum"])

    # ---- analyses

    def summary(self) -> dict[str, Any]:
        present = {r[0] for r in self._rows("SELECT name FROM sqlite_master WHERE type='table'")}
        tables = {t: self._one(f"SELECT COUNT(*) FROM {t}")[0] for t in TABLES if t in present}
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
            if self.version >= 2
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
            "span_hours": None if first is None else round((last - first) / 3_600_000, 2),
            "tables": tables,
            "frames_by_decoded": by_state,
            "senders": senders,
            "self_frames": self_frames,
            "notes": self._notes(),
        }

    def nodes(self, since_hours: float | None = None, limit: int = DEFAULT_LIMIT) -> dict[str, Any]:
        _check_limit(limit)
        cutoff = self._cutoff_ms(since_hours)
        window = (cutoff, cutoff)
        nodes: dict[int, dict[str, Any]] = {}
        for r in self._rows(
            "SELECT sender, COUNT(*) AS frames, MIN(rx_time_ms) AS first_ms,"
            " MAX(rx_time_ms) AS last_ms, SUM(decoded = 2) AS failures"
            f" FROM rx_frame WHERE {_IN_WINDOW} GROUP BY sender",
            window,
        ):
            if r["sender"] in self.our_nodes:
                continue
            nodes[r["sender"]] = {
                "nodenum": r["sender"],
                "node_id": node_id(r["sender"]),
                "role": None,
                "role_name": None,
                "hw_model": None,
                "hw_model_name": None,
                "first_heard_ms": r["first_ms"],
                "last_heard_ms": r["last_ms"],
                "frames": r["frames"],
                "direct": {"count": 0, "snr": None, "rssi": None},
                "decode_failures": r["failures"],
                "hop_starts": [],
                "pre_2_3": False,
            }
        for r in self._rows("SELECT nodenum, role, hw_model FROM node"):
            n = nodes.get(r["nodenum"])
            if n is not None:
                n.update(role=r["role"], role_name=role_name(r["role"]))
                n.update(hw_model=r["hw_model"], hw_model_name=hw_model_name(r["hw_model"]))
        for r in self._rows(
            "SELECT sender, hop_start FROM rx_frame WHERE (? IS NULL OR rx_time_ms >= ?)"
            " GROUP BY sender, hop_start ORDER BY sender, hop_start",
            window,
        ):
            n = nodes.get(r["sender"])
            if n is not None:
                n["hop_starts"].append(r["hop_start"])
                n["pre_2_3"] = n["pre_2_3"] or r["hop_start"] is None
        snr: dict[int, list[float]] = defaultdict(list)
        rssi: dict[int, list[float]] = defaultdict(list)
        count: dict[int, int] = defaultdict(int)
        for r in self._rows(
            f"SELECT sender, snr, rssi FROM rx_frame WHERE {_DIRECT} AND {_IN_WINDOW}",
            window,
        ):
            count[r["sender"]] += 1
            if r["snr"] is not None:
                snr[r["sender"]].append(r["snr"])
            if r["rssi"] is not None:
                rssi[r["sender"]].append(r["rssi"])
        for num, n in nodes.items():
            n["direct"] = {"count": count[num], "snr": stats(snr[num]), "rssi": stats(rssi[num])}
        ranked = sorted(nodes.values(), key=lambda n: (-n["frames"], n["nodenum"]))
        return {
            **self._header(since_hours, cutoff),
            "total": len(ranked),
            "truncated": len(ranked) > limit,
            "nodes": ranked[:limit],
            "notes": self._notes(),
        }

    def links(self, since_hours: float | None = None, limit: int = DEFAULT_LIMIT) -> dict[str, Any]:
        _check_limit(limit)
        cutoff = self._cutoff_ms(since_hours)
        window = (cutoff, cutoff)
        known = self._known_nodes()
        links: dict[tuple[Any, ...], dict[str, Any]] = {}

        def add(
            key: tuple[Any, ...], base: dict[str, Any], snr_db: float | None, at_ms: int
        ) -> None:
            link = links.get(key)
            if link is None:
                link = links[key] = {
                    **base,
                    "samples": 0,
                    "_snr": [],
                    "first_seen_ms": at_ms,
                    "last_seen_ms": at_ms,
                }
            link["samples"] += 1
            if snr_db is not None:
                link["_snr"].append(snr_db)
            link["first_seen_ms"] = min(link["first_seen_ms"], at_ms)
            link["last_seen_ms"] = max(link["last_seen_ms"], at_ms)

        for r in self._rows(
            f"SELECT sender, snr, rx_time_ms FROM rx_frame WHERE {_DIRECT} AND {_IN_WINDOW}",
            window,
        ):
            if r["sender"] in self.our_nodes:
                continue
            dst = self._our_node(r["rx_time_ms"])
            base = _link("direct", r["sender"], dst)
            add(("direct", r["sender"], dst), base, r["snr"], r["rx_time_ms"])

        for r in self._rows(
            f"SELECT relay_byte, snr, rx_time_ms FROM rx_frame WHERE {_RELAYED} AND relay_byte != 0"
            f" AND {_IN_WINDOW}",
            window,
        ):
            dst = self._our_node(r["rx_time_ms"])
            key = ("relay", r["relay_byte"], dst)
            if key not in links:
                cands = self._candidates(r["relay_byte"], known)
                base = _link("relay", cands[0]["nodenum"] if len(cands) == 1 else None, dst)
                base.update(
                    relay_byte=r["relay_byte"], src_candidates=cands, ambiguous=len(cands) != 1
                )
            else:
                base = {}
            add(key, base, r["snr"], r["rx_time_ms"])

        seen: set[tuple[Any, ...]] = set()
        for path in self._paths(cutoff):
            prev = path["origin"]
            for hop in path["hops"]:
                node = hop["nodenum"]
                if prev is not None and node is not None and prev != node:
                    sample = (path["trip"], path["direction"], prev, node)
                    if sample not in seen:
                        seen.add(sample)
                        add(
                            ("traceroute", prev, node),
                            _link("traceroute", prev, node),
                            hop["snr_db"],
                            path["rx_time_ms"],
                        )
                prev = node

        out = []
        for link in links.values():
            link["snr"] = stats(link.pop("_snr"))
            out.append(link)
        out.sort(key=lambda link: (-link["samples"], link["evidence"]))
        return {
            **self._header(since_hours, cutoff),
            "total": len(out),
            "truncated": len(out) > limit,
            "links": out[:limit],
            "notes": self._notes(),
        }

    def _paths(self, cutoff: int | None) -> Iterator[dict[str, Any]]:
        """Each direction of each traceroute copy as `{origin, hops, trip, ...}`, oldest first.

        A request's forward route starts at its sender; a reply's forward route at the reply's
        destination (the requester) and its return route at the reply's sender. `trip` names
        the journey a route describes, so a request copy and its reply share it."""
        current: dict[str, Any] | None = None
        for r in self._rows(
            "SELECT r.rx_time_ms, r.sender, r.destination, r.packet_id, r.request_id,"
            " h.direction, h.idx, h.nodenum, h.snr_q4"
            " FROM remote_report r LEFT JOIN route_hop h"
            "  ON h.sender = r.sender AND h.packet_id = r.packet_id AND h.rx_time_ms = r.rx_time_ms"
            f" WHERE r.portnum = {TRACEROUTE_APP} AND (? IS NULL OR r.rx_time_ms >= ?)"
            " ORDER BY r.rx_time_ms, r.sender, r.packet_id, h.direction, h.idx",
            (cutoff, cutoff),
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

    def relays(
        self, since_hours: float | None = None, limit: int = DEFAULT_LIMIT
    ) -> dict[str, Any]:
        _check_limit(limit)
        cutoff = self._cutoff_ms(since_hours)
        known = self._known_nodes()
        relays: dict[int, dict[str, Any]] = {}
        unknown = 0
        airtime_known = bool(self.sessions)

        def entry(byte: int) -> dict[str, Any]:
            e = relays.get(byte)
            if e is None:
                cands = self._candidates(byte, known)
                e = relays[byte] = {
                    "relay_byte": byte,
                    "candidates": cands,
                    "ambiguous": len(cands) != 1,
                    "copies": 0,
                    "first_copies": 0,
                    "redundant_copies": 0,
                    "self_echoes": 0,
                    "_delays": [],
                    "_snr": [],
                    "_hops": defaultdict(int),
                    "airtime_ms": 0.0 if airtime_known else None,
                    "redundant_airtime_ms": 0.0 if airtime_known else None,
                }
            return e

        group: tuple[int, int] | None = None
        first_ms = 0
        for r in self._rows(
            "SELECT sender, packet_id, rx_time_ms, hop_start, hop_limit, relay_byte, snr, size"
            f" FROM rx_frame WHERE transport IN {LORA_TRANSPORTS} AND via_mqtt = 0"
            " AND (? IS NULL OR rx_time_ms >= ?) ORDER BY sender, packet_id, rx_time_ms",
            (cutoff, cutoff),
        ):
            this = (r["sender"], r["packet_id"])
            is_first = this != group
            if is_first:
                group, first_ms = this, r["rx_time_ms"]
            hs, hl = r["hop_start"], r["hop_limit"]
            if hs is None or hl is None or hs <= hl:
                continue  # direct, or a pre-2.3 sender whose relay is unknown
            if not r["relay_byte"]:
                unknown += 1
                continue
            e = entry(r["relay_byte"])
            e["copies"] += 1
            airtime = self.frame_airtime_ms(r["rx_time_ms"], r["size"])
            if airtime is not None:
                e["airtime_ms"] += airtime
            if r["snr"] is not None:
                e["_snr"].append(r["snr"])
            e["_hops"][str(hl)] += 1
            if r["sender"] in self.our_nodes:
                e["self_echoes"] += 1
            elif is_first:
                e["first_copies"] += 1
            else:
                e["redundant_copies"] += 1
                e["_delays"].append(r["rx_time_ms"] - first_ms)
                if airtime is not None:
                    e["redundant_airtime_ms"] += airtime

        out = []
        for e in relays.values():
            heard = e["first_copies"] + e["redundant_copies"]
            delays = e.pop("_delays")
            e["redundant_fraction"] = round(e["redundant_copies"] / heard, 3) if heard else None
            e["median_delay_ms"] = statistics.median(delays) if delays else None
            e["snr"] = stats(e.pop("_snr"))
            e["hop_limit_left"] = dict(sorted(e.pop("_hops").items()))
            for k in ("airtime_ms", "redundant_airtime_ms"):
                if e[k] is not None:
                    e[k] = round(e[k], 1)
            out.append(e)
        out.sort(
            key=lambda e: (
                -(e["redundant_airtime_ms"] or 0),
                -e["redundant_copies"],
                e["relay_byte"],
            )
        )
        notes = self._notes()
        if self.sessions and self.sessions[0]["started_at"] * 1000 > (
            self._one("SELECT MIN(rx_time_ms) FROM rx_frame")[0] or 0
        ):
            notes.append(
                "frames older than the first session row use its modem settings for airtime"
            )
        return {
            **self._header(since_hours, cutoff),
            "airtime_available": airtime_known,
            "unknown_relay_copies": unknown,
            "total": len(out),
            "truncated": len(out) > limit,
            "relays": out[:limit],
            "notes": notes,
        }

    def traceroutes(
        self,
        since_hours: float | None = None,
        limit: int = DEFAULT_LIMIT,
        unknown_only: bool = False,
    ) -> dict[str, Any]:
        _check_limit(limit)
        cutoff = self._cutoff_ms(since_hours)
        copies: dict[tuple[int, int, int], dict[str, Any]] = {}
        for path in self._paths(cutoff):
            row = path["_row"]
            key = (row["rx_time_ms"], row["sender"], row["packet_id"])
            tr = copies.get(key)
            if tr is None:
                tr = copies[key] = {
                    "rx_time_ms": row["rx_time_ms"],
                    "sender": row["sender"],
                    "sender_id": node_id(row["sender"]),
                    "destination": row["destination"],
                    "destination_id": node_id(row["destination"]),
                    "packet_id": row["packet_id"],
                    "request_id": row["request_id"],
                    "is_reply": row["request_id"] != 0,
                    "towards": None,
                    "back": None,
                    "unknown_hops": 0,
                }
            if path["direction"] is None:
                continue  # a copy with no hops recorded
            hops = [
                {
                    "nodenum": h["nodenum"],
                    "node_id": node_id(h["nodenum"]),
                    "snr_db": h["snr_db"],
                    "unknown": h["nodenum"] is None,
                }
                for h in path["hops"]
            ]
            tr["unknown_hops"] += sum(h["unknown"] for h in hops)
            tr["towards" if path["direction"] == 0 else "back"] = {
                "origin": path["origin"],
                "origin_id": node_id(path["origin"]),
                "hops": hops,
            }
        out = [t for t in copies.values() if t["unknown_hops"] or not unknown_only]
        out.reverse()
        return {
            **self._header(since_hours, cutoff),
            "unknown_only": unknown_only,
            "total": len(out),
            "truncated": len(out) > limit,
            "traceroutes": out[:limit],
            "notes": self._notes(),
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


# The analysis window; bind the cutoff (or None) twice.
_IN_WINDOW = "(? IS NULL OR rx_time_ms >= ?)"
# A frame our radio heard straight from its sender: no hops taken, over LoRa, not via MQTT.
_DIRECT = (
    "hop_start IS NOT NULL AND hop_start = hop_limit"
    f" AND transport IN {LORA_TRANSPORTS} AND via_mqtt = 0"
)
# A frame our radio heard from a relay, which the relay byte names.
_RELAYED = (
    f"hop_start IS NOT NULL AND hop_start > hop_limit AND relay_byte IS NOT NULL"
    f" AND transport IN {LORA_TRANSPORTS} AND via_mqtt = 0"
)


def _link(evidence: str, src: int | None, dst: int | None) -> dict[str, Any]:
    return {
        "evidence": evidence,
        "src": src,
        "src_id": node_id(src),
        "dst": dst,
        "dst_id": node_id(dst),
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
