# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""MeshMap database access and the analyses the meshmap tools run.

The fixture databases are built from `data/meshmap/schema_v*.sql`, copies of meshtasticd's
MeshMap migrations, and filled with a small synthetic capture heard by our node US:

- A sends packet 100, heard direct (6 dB), then via the ROUTER R1 400 ms later and via R2
  900 ms later: two redundant copies.
- A's packet 101 is heard first via R1, then via relay byte 0xc3, which matches two known
  nodes (X1, X2): an ambiguous relay with one redundant copy.
- Our own packet 200 echoes back via R1 and R2: self echoes, not redundant copies.
- A's packet 102 is heard direct (5 dB) but its decode fails; packet 103 is relayed with
  relay byte 0, so its relay is unknown.
- OLD is a pre-2.3 sender: its frame carries no hop fields.
- A traceroutes T (packet 400, heard via R1 with route A→R2→R1) and T's reply (401) carries
  the forward route A→R2→R1→T plus T's own SNR, and a return route whose first hop is a
  relay that did not add itself (NULL).

Every copy but the 200-byte one is 90 bytes: on LongFast (SF11, 250 kHz, 4/5, 16 symbol
preamble) a 90+16 byte frame lasts 1050.624 ms and a 200+16 byte one 1869.824 ms.
"""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import pytest

from meshtastic_mcp import meshmap

SCHEMA_DIR = Path(__file__).parent / "data" / "meshmap"

US = 0xCD9E2DDA
A = 0x11110001
R1 = 0x222200A1
R2 = 0x333300B2
X1 = 0x444400C3
X2 = 0x555500C3
OLD = 0x66660066
T = 0x77770077

T0 = 1_700_000_100_000
ROLE_CLIENT, ROLE_ROUTER = 0, 2
LONGFAST_106_MS = 1050.624
LONGFAST_216_MS = 1869.824

# (dt_ms, sender, destination, packet_id, hop_start, hop_limit, relay_byte, snr, rssi, size,
#  decoded, portnum)
FRAMES = [
    (0, A, 0xFFFFFFFF, 100, 3, 3, 0x01, 6.0, -80, 90, 1, 1),
    (400, A, 0xFFFFFFFF, 100, 3, 2, 0xA1, 2.0, -95, 90, 1, 1),
    (900, A, 0xFFFFFFFF, 100, 3, 2, 0xB2, -3.0, -110, 90, 1, 1),
    (5000, A, 0xFFFFFFFF, 101, 3, 2, 0xA1, 4.0, -90, 90, 1, 1),
    (5600, A, 0xFFFFFFFF, 101, 3, 1, 0xC3, -7.5, -118, 200, 1, 1),
    (8000, US, 0xFFFFFFFF, 200, 3, 2, 0xA1, 3.0, -92, 90, 1, 1),
    (8100, US, 0xFFFFFFFF, 200, 3, 2, 0xB2, -1.0, -105, 90, 1, 1),
    (9000, A, 0xFFFFFFFF, 102, 3, 3, 0x01, 5.0, -82, 90, 2, None),
    (10000, OLD, 0xFFFFFFFF, 300, None, None, None, 1.0, -100, 90, 0, None),
    (11000, A, 0xFFFFFFFF, 103, 3, 2, 0x00, 0.5, -101, 90, 1, 1),
    (20000, A, T, 400, 3, 1, 0xA1, 2.5, -96, 90, 1, 70),
    (21000, T, A, 401, 3, 2, 0xA1, 3.5, -93, 90, 1, 70),
]
NODES = [
    (A, ROLE_CLIENT, 43),
    (US, ROLE_CLIENT, 43),
    (R1, ROLE_ROUTER, 9),
    (R2, ROLE_CLIENT, 9),
    (X1, ROLE_CLIENT, 9),
    (X2, ROLE_ROUTER, 9),
    (OLD, None, None),
    (T, ROLE_CLIENT, 43),
]
# (dt_ms of the copy, sender, packet_id, direction, idx, nodenum, snr_q4)
HOPS = [
    (20000, A, 400, 0, 0, R2, 20),
    (20000, A, 400, 0, 1, R1, -8),
    (21000, T, 401, 0, 0, R2, 20),
    (21000, T, 401, 0, 1, R1, -8),
    (21000, T, 401, 0, 2, T, 12),
    (21000, T, 401, 1, 0, None, None),
    (21000, T, 401, 1, 1, R1, 16),
]
REPORTS = [(20000, A, T, 400, 0), (21000, T, A, 401, 400)]


def _build(path: Path, version: int) -> Path:
    conn = sqlite3.connect(path)
    conn.executescript((SCHEMA_DIR / "schema_v1.sql").read_text())
    if version >= 2:
        conn.executescript((SCHEMA_DIR / "schema_v2.sql").read_text())
        conn.execute(
            "INSERT INTO session VALUES (?, ?, '2.8.0.test', 1, 0, 906.875, 250, 11, 5, 16)",
            (T0 // 1000 - 100, US),
        )
    conn.execute(f"PRAGMA user_version={version}")
    for dt, snd, dst, pid, hs, hl, relay, snr, rssi, size, dec, port in FRAMES:
        next_hop = None if hs is None else 0
        conn.execute(
            "INSERT INTO rx_frame(rx_time_ms, sender, destination, packet_id, hop_start,"
            " hop_limit, relay_byte, next_hop_byte, transport, snr, rssi, size, portnum, decoded)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?)",
            (T0 + dt, snd, dst, pid, hs, hl, relay, next_hop, snr, rssi, size, port, dec),
        )
    for num, role, hw in NODES:
        conn.execute(
            "INSERT INTO node(nodenum, first_heard, last_heard, role, hw_model) VALUES (?,?,?,?,?)",
            (num, T0 // 1000, T0 // 1000 + 21, role, hw),
        )
    for dt, snd, dst, pid, req in REPORTS:
        conn.execute(
            "INSERT INTO remote_report VALUES (?, ?, ?, ?, ?, 70, x'0a00')",
            (T0 + dt, snd, dst, pid, req),
        )
    for dt, snd, pid, direction, idx, node, q4 in HOPS:
        conn.execute(
            "INSERT INTO route_hop VALUES (?, ?, ?, ?, ?, ?, ?)",
            (snd, pid, T0 + dt, direction, idx, node, q4),
        )
    conn.commit()
    conn.close()
    return path


@pytest.fixture
def v2_db(tmp_path) -> Path:
    return _build(tmp_path / "meshmap.db", 2)


@pytest.fixture
def v1_db(tmp_path) -> Path:
    return _build(tmp_path / "meshmap-v1.db", 1)


def _by(items: list[dict], key: str) -> dict:
    return {item[key]: item for item in items}


# ---------- airtime ----------------------------------------------------------


def test_lora_airtime_matches_the_semtech_formula_on_longfast() -> None:
    assert meshmap.lora_airtime_ms(106, 11, 250, 5, 16) == pytest.approx(LONGFAST_106_MS)
    assert meshmap.lora_airtime_ms(216, 11, 250, 5, 16) == pytest.approx(LONGFAST_216_MS)


def test_lora_airtime_turns_on_low_data_rate_optimization_above_16ms_symbols() -> None:
    # SF12 at 125 kHz: a 32.768 ms symbol, so DE=1. 26 bytes need ceil(204 / 4*(12-2)) = 6
    # blocks of 8 symbols at 4/8; without DE it would be ceil(204 / 48) = 5.
    assert meshmap.lora_airtime_ms(26, 12, 125, 8, 16) == pytest.approx(
        (16 + 4.25) * 32.768 + (8 + 6 * 8) * 32.768
    )


# ---------- summary ----------------------------------------------------------


def test_summary_counts_tables_decode_states_senders_and_self_frames(v2_db) -> None:
    with meshmap.open_db(v2_db) as db:
        s = db.summary()
    assert s["schema_version"] == 2
    assert s["our_nodenums"] == [US]
    assert s["sessions"][0]["our_node_id"] == "!cd9e2dda"
    assert s["sessions"][0]["modem_preset_name"] == "LONG_FAST"
    assert s["tables"]["rx_frame"] == len(FRAMES)
    assert s["tables"]["route_hop"] == len(HOPS)
    assert s["frames_by_decoded"] == {"no_channel": 1, "decoded": 10, "decode_failed": 1}
    assert s["senders"] == 3
    assert s["self_frames"] == 2
    assert s["span_hours"] == round(21000 / 3_600_000, 2)
    assert s["notes"] == []


def test_v1_summary_says_our_node_and_self_frames_are_unknown(v1_db) -> None:
    with meshmap.open_db(v1_db) as db:
        s = db.summary()
    assert s["schema_version"] == 1
    assert s["sessions"] == []
    assert s["self_frames"] is None
    assert s["senders"] == 4
    assert any("schema v1" in n for n in s["notes"])


# ---------- nodes ------------------------------------------------------------


def test_nodes_drop_self_and_report_direct_failures_and_old_firmware(v2_db) -> None:
    with meshmap.open_db(v2_db) as db:
        r = db.nodes()
    assert [n["nodenum"] for n in r["nodes"]] == [A, OLD, T]
    a = r["nodes"][0]
    assert a["frames"] == 8
    assert a["direct"]["count"] == 2
    assert a["direct"]["snr"]["mean"] == 5.5
    assert a["direct"]["rssi"]["mean"] == -81
    assert a["decode_failures"] == 1
    assert a["hop_starts"] == [3]
    assert a["pre_2_3"] is False
    assert a["role_name"] == "CLIENT"
    old = _by(r["nodes"], "nodenum")[OLD]
    assert old["hop_starts"] == [None]
    assert old["pre_2_3"] is True
    assert old["direct"] == {"count": 0, "snr": None, "rssi": None}


def test_nodes_window_counts_back_from_the_newest_frame(v2_db) -> None:
    with meshmap.open_db(v2_db) as db:
        r = db.nodes(since_hours=2000 / 3_600_000)
    assert r["window_start_ms"] == T0 + 19000
    assert [(n["nodenum"], n["frames"]) for n in r["nodes"]] == [(A, 1), (T, 1)]


def test_nodes_limit_truncates(v2_db) -> None:
    with meshmap.open_db(v2_db) as db:
        r = db.nodes(limit=1)
    assert r["total"] == 3
    assert r["truncated"] is True
    assert len(r["nodes"]) == 1


def test_v1_nodes_cannot_drop_our_own_node(v1_db) -> None:
    with meshmap.open_db(v1_db) as db:
        assert US in {n["nodenum"] for n in db.nodes()["nodes"]}


# ---------- links ------------------------------------------------------------


def test_links_from_direct_relay_and_traceroute_evidence(v2_db) -> None:
    with meshmap.open_db(v2_db) as db:
        r = db.links()
    by_kind: dict[str, list[dict]] = {}
    for link in r["links"]:
        by_kind.setdefault(link["evidence"], []).append(link)
    assert r["total"] == 7

    (direct,) = by_kind["direct"]
    assert (direct["src"], direct["dst"], direct["samples"]) == (A, US, 2)
    assert direct["snr"]["mean"] == 5.5

    relay = _by(by_kind["relay"], "relay_byte")
    assert (relay[0xA1]["src"], relay[0xA1]["samples"], relay[0xA1]["ambiguous"]) == (R1, 5, False)
    assert relay[0xB2]["samples"] == 2
    assert relay[0xC3]["src"] is None
    assert relay[0xC3]["ambiguous"] is True
    assert [c["nodenum"] for c in relay[0xC3]["src_candidates"]] == [X1, X2]
    assert 0 not in relay

    # The reply repeats the request's forward hops: each counts once, and the unknown return
    # hop forms no link.
    trace = {(link["src"], link["dst"]): link for link in by_kind["traceroute"]}
    assert set(trace) == {(A, R2), (R2, R1), (R1, T)}
    assert all(link["samples"] == 1 for link in trace.values())
    assert trace[(A, R2)]["snr"]["mean"] == 5.0
    assert trace[(R2, R1)]["snr"]["mean"] == -2.0
    assert trace[(R1, T)]["snr"]["mean"] == 3.0


def test_v1_links_leave_our_node_unknown(v1_db) -> None:
    with meshmap.open_db(v1_db) as db:
        r = db.links()
    direct = [link for link in r["links"] if link["evidence"] == "direct"]
    assert {link["dst"] for link in direct} == {None}


# ---------- relays -----------------------------------------------------------


def test_relays_split_first_redundant_and_self_echo_copies(v2_db) -> None:
    with meshmap.open_db(v2_db) as db:
        r = db.relays()
    assert r["airtime_available"] is True
    assert r["unknown_relay_copies"] == 1
    assert [e["relay_byte"] for e in r["relays"]] == [0xC3, 0xA1, 0xB2]
    relay = _by(r["relays"], "relay_byte")

    r1 = relay[0xA1]
    assert [c["role_name"] for c in r1["candidates"]] == ["ROUTER"]
    assert r1["ambiguous"] is False
    assert (r1["copies"], r1["first_copies"], r1["redundant_copies"], r1["self_echoes"]) == (
        5,
        3,
        1,
        1,
    )
    assert r1["median_delay_ms"] == 400
    assert r1["redundant_fraction"] == 0.25
    assert r1["hop_limit_left"] == {"1": 1, "2": 4}
    assert r1["airtime_ms"] == round(5 * LONGFAST_106_MS, 1)
    assert r1["redundant_airtime_ms"] == round(LONGFAST_106_MS, 1)

    r2 = relay[0xB2]
    assert (r2["copies"], r2["first_copies"], r2["redundant_copies"], r2["self_echoes"]) == (
        2,
        0,
        1,
        1,
    )
    assert r2["median_delay_ms"] == 900
    assert r2["snr"]["min"] == -3.0

    amb = relay[0xC3]
    assert amb["ambiguous"] is True
    assert {c["nodenum"] for c in amb["candidates"]} == {X1, X2}
    assert amb["median_delay_ms"] == 600
    assert amb["redundant_airtime_ms"] == round(LONGFAST_216_MS, 1)


def test_v1_relays_have_no_airtime_or_self_echoes(v1_db) -> None:
    with meshmap.open_db(v1_db) as db:
        r = db.relays()
    assert r["airtime_available"] is False
    relay = _by(r["relays"], "relay_byte")
    assert relay[0xA1]["airtime_ms"] is None
    assert relay[0xA1]["self_echoes"] == 0
    assert relay[0xA1]["redundant_copies"] == 1
    assert relay[0xA1]["first_copies"] == 4


# ---------- traceroutes ------------------------------------------------------


def test_traceroutes_decode_both_directions_and_mark_unknown_hops(v2_db) -> None:
    with meshmap.open_db(v2_db) as db:
        r = db.traceroutes()
    reply, request = r["traceroutes"]
    assert (request["packet_id"], request["is_reply"], request["back"]) == (400, False, None)
    assert request["towards"]["origin"] == A
    assert [h["nodenum"] for h in request["towards"]["hops"]] == [R2, R1]
    assert request["unknown_hops"] == 0

    assert (reply["packet_id"], reply["request_id"], reply["is_reply"]) == (401, 400, True)
    assert reply["towards"]["origin"] == A
    assert [h["nodenum"] for h in reply["towards"]["hops"]] == [R2, R1, T]
    assert [h["snr_db"] for h in reply["towards"]["hops"]] == [5.0, -2.0, 3.0]
    assert reply["back"]["origin"] == T
    assert reply["back"]["hops"][0] == {
        "nodenum": None,
        "node_id": None,
        "snr_db": None,
        "unknown": True,
    }
    assert reply["unknown_hops"] == 1


def test_traceroutes_unknown_only_keeps_copies_with_unknown_hops(v2_db) -> None:
    with meshmap.open_db(v2_db) as db:
        r = db.traceroutes(unknown_only=True)
    assert [t["packet_id"] for t in r["traceroutes"]] == [401]


# ---------- guarded connection ----------------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM rx_frame",
        "UPDATE node SET role = 2",
        "INSERT INTO node(nodenum, first_heard, last_heard) VALUES (1, 1, 1)",
        "CREATE TABLE x(a)",
        "ATTACH DATABASE ':memory:' AS other",
        "PRAGMA user_version = 9",
        "PRAGMA query_only = OFF",
    ],
)
def test_authorizer_denies_writes_attach_and_pragma_writes(v2_db, sql) -> None:
    with meshmap.open_db(v2_db) as db, pytest.raises(sqlite3.DatabaseError, match="not authorized"):
        db.conn.execute(sql)


def test_authorizer_allows_reading_pragmas(v2_db) -> None:
    with meshmap.open_db(v2_db) as db:
        assert db.conn.execute("PRAGMA user_version").fetchone()[0] == 2
        assert db.conn.execute("PRAGMA table_info(rx_frame)").fetchall()


@pytest.mark.parametrize(
    ("sql", "match"),
    [
        ("DELETE FROM rx_frame", "single SELECT"),
        ("PRAGMA user_version", "single SELECT"),
        ("-- a comment\nDROP TABLE node", "single SELECT"),
        ("WITH x AS (SELECT 1) DELETE FROM rx_frame", "reads only"),
        ("SELECT 1; SELECT 2", "single statement"),
        ("SELECT * FROM nope", "no such table"),
    ],
)
def test_query_rejects_anything_but_one_select(v2_db, sql, match) -> None:
    with meshmap.open_db(v2_db) as db, pytest.raises(meshmap.MeshMapError, match=match):
        db.query(sql)


def test_query_returns_rows_and_hex_blobs(v2_db) -> None:
    with meshmap.open_db(v2_db) as db:
        r = db.query("/* first */ SELECT packet_id, payload FROM remote_report ORDER BY packet_id;")
    assert r["columns"] == ["packet_id", "payload"]
    assert r["rows"] == [[400, "0a00"], [401, "0a00"]]
    assert (r["row_count"], r["truncated"]) == (2, False)


def test_query_row_cap_holds(v2_db) -> None:
    many = "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 5000) SELECT i FROM n"
    with meshmap.open_db(v2_db) as db:
        r = db.query(many, limit=1000)
        assert (r["row_count"], r["truncated"], len(r["rows"])) == (1000, True, 1000)
        with pytest.raises(meshmap.MeshMapError, match="between 1 and 1000"):
            db.query(many, limit=1001)


def test_query_time_limit_stops_a_runaway_query(v2_db, monkeypatch) -> None:
    monkeypatch.setattr(meshmap, "QUERY_TIME_LIMIT_S", 0.0)
    forever = "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n) SELECT max(i) FROM n"
    with meshmap.open_db(v2_db) as db, pytest.raises(meshmap.MeshMapError, match="stopped"):
        db.query(forever)


# ---------- opening ----------------------------------------------------------


def test_newer_schema_version_is_refused_by_number(v2_db) -> None:
    conn = sqlite3.connect(v2_db)
    conn.execute("PRAGMA user_version=3")
    conn.close()
    with pytest.raises(meshmap.MeshMapError, match="schema v3"):
        meshmap.open_db(v2_db)


def test_missing_file_says_how_to_enable_meshmap(tmp_path) -> None:
    with pytest.raises(meshmap.MeshMapError, match="MeshMap: Enabled: true"):
        meshmap.open_db(tmp_path / "absent.db")


def test_non_meshmap_files_are_refused(tmp_path) -> None:
    other = tmp_path / "other.db"
    sqlite3.connect(other).execute("CREATE TABLE t(a)").connection.close()
    with pytest.raises(meshmap.MeshMapError, match="not a meshmap database"):
        meshmap.open_db(other)
    junk = tmp_path / "junk.db"
    junk.write_bytes(b"this is not sqlite at all, just some bytes" * 50)
    with pytest.raises(meshmap.MeshMapError, match="not a meshmap database"):
        meshmap.open_db(junk)


def test_unreadable_file_suggests_the_group_or_a_snapshot(v2_db, monkeypatch) -> None:
    monkeypatch.setattr(meshmap.os, "access", lambda *_: False)
    with pytest.raises(meshmap.MeshMapError, match=r"usermod -aG .*backup"):
        meshmap.open_db(v2_db)


def test_db_resolution_prefers_arg_then_env_then_default(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv(meshmap.DB_ENV, raising=False)
    assert meshmap.resolve_db() == meshmap.DEFAULT_DB
    monkeypatch.setenv(meshmap.DB_ENV, str(tmp_path))
    assert meshmap.resolve_db() == tmp_path / "meshmap.db"
    assert meshmap.resolve_db(tmp_path / "x.db") == tmp_path / "x.db"


def test_a_live_wal_database_reads_while_a_writer_holds_it(tmp_path) -> None:
    db = _build(tmp_path / "meshmap.db", 2)
    writer = sqlite3.connect(db)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("DELETE FROM rx_frame WHERE sender = ?", (OLD,))
    writer.commit()
    try:
        with meshmap.open_db(db) as reader:
            assert reader.summary()["tables"]["rx_frame"] == len(FRAMES) - 1
        assert meshmap.snapshot(db, tmp_path / "copy.db")["frames"] == len(FRAMES) - 1
    finally:
        writer.close()


# ---------- snapshot ---------------------------------------------------------


def test_snapshot_writes_a_readable_single_file_copy(v2_db, tmp_path) -> None:
    dest = tmp_path / "copies" / "snap.db"
    r = meshmap.snapshot(v2_db, dest)
    assert (r["path"], r["schema_version"], r["frames"]) == (str(dest), 2, len(FRAMES))
    assert not Path(f"{dest}-wal").exists()
    with meshmap.open_db(dest) as copy:
        assert copy.summary()["tables"]["rx_frame"] == len(FRAMES)
    with pytest.raises(meshmap.MeshMapError, match="already exists"):
        meshmap.snapshot(v2_db, dest)


def test_snapshot_defaults_into_the_mcp_data_dir(v2_db, tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("MESHTASTIC_MCP_DATA_DIR", str(tmp_path / "data"))
    r = meshmap.snapshot(v2_db)
    assert Path(r["path"]).parent == tmp_path / "data" / "meshmap"


# ---------- MCP tools --------------------------------------------------------


@pytest.fixture(scope="module")
def server():
    # Deferred: importing `server` starts the recorder (see test_tool_annotations).
    from meshtastic_mcp import server as server_mod

    return server_mod


def _call(server, name: str, args: dict):
    from fastmcp import Client

    async def run():
        async with Client(server.app) as client:
            return await client.call_tool(name, args, raise_on_error=False)

    return asyncio.run(run())


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("meshmap_summary", {}),
        ("meshmap_nodes", {"since_hours": 1}),
        ("meshmap_links", {}),
        ("meshmap_relays", {}),
        ("meshmap_traceroutes", {"unknown_only": True}),
        ("meshmap_query", {"sql": "SELECT * FROM remote_report"}),
    ],
)
@pytest.mark.parametrize("version", [1, 2])
def test_tool_results_satisfy_their_schemas(server, tmp_path, name, args, version) -> None:
    db = _build(tmp_path / "meshmap.db", version)
    result = _call(server, name, {**args, "db": str(db)})
    assert result.is_error is False, result.content


def test_snapshot_tool_result_satisfies_its_schema(server, v2_db, tmp_path) -> None:
    result = _call(server, "meshmap_snapshot", {"db": str(v2_db), "dest": str(tmp_path / "s.db")})
    assert result.is_error is False, result.content


def test_tool_errors_are_tool_errors(server, tmp_path) -> None:
    result = _call(server, "meshmap_summary", {"db": str(tmp_path / "absent.db")})
    assert result.is_error is True
    assert "no meshmap database" in str(result.content)
