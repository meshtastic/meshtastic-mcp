# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""MeshMap database access and the analyses the meshmap tools run.

The fixture databases are built from `data/meshmap/schema_v1.sql`, a copy of meshtasticd's
MeshMap schema, and filled with a small synthetic capture heard by our node US:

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
import random
import re
import sqlite3
import struct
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


def _build(
    path: Path,
    *,
    session: bool = True,
    frames: list[tuple] = FRAMES,
    nodes: list[tuple] = NODES,
    hops: list[tuple] = HOPS,
    reports: list[tuple] = REPORTS,
    nodedb: list[tuple] = (),
    positions: list[tuple] = (),
    nodedb_positions: dict[int, tuple] | None = None,
) -> Path:
    conn = sqlite3.connect(path)
    conn.executescript((SCHEMA_DIR / "schema_v1.sql").read_text())
    conn.execute("PRAGMA user_version=1")
    if session:
        conn.execute(
            "INSERT INTO session VALUES (?, ?, '2.8.0.test', 1, 0, 906.875, 250, 11, 5, 16)",
            (T0 // 1000 - 100, US),
        )
    # (num, long, short, hw, role, hops_away, heard_rf[, snr[, last_heard]])
    for row in nodedb:
        num, long_name, short_name, hw, role, hops_away, heard_rf = row[:7]
        snr = row[7] if len(row) > 7 else None
        last_heard = row[8] if len(row) > 8 else T0 // 1000
        conn.execute(
            "INSERT INTO nodedb(nodenum, updated_at, last_heard, long_name, short_name,"
            " hw_model, role, hops_away, next_hop, snr, via_mqtt, heard_rf)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, 0, ?)",
            (num, T0, last_heard, long_name, short_name, hw, role, hops_away, snr, heard_rf),
        )
    # num: (latitude_i, longitude_i, altitude, position_time, location_source, precision_bits)
    for num, pos in (nodedb_positions or {}).items():
        conn.execute(
            "UPDATE nodedb SET latitude_i = ?, longitude_i = ?, altitude = ?, position_time = ?,"
            " location_source = ?, precision_bits = ? WHERE nodenum = ?",
            (*pos, num),
        )
    # (dt_ms, nodenum, packet_id, latitude_i, longitude_i, precision_bits, location_source,
    #  ground_speed[, pos_time s, default 2 s before receipt])
    for dt, num, pid, lat, lon, bits, source, speed, *rest in positions:
        pos_time = rest[0] if rest else (T0 + dt) // 1000 - 2
        conn.execute(
            "INSERT INTO position VALUES (?, ?, ?, ?, ?, ?, 12, ?, ?, ?)",
            (num, pid, T0 + dt, pos_time, lat, lon, bits, source, speed),
        )
    # (dt_ms, sender, destination, packet_id, hop_start, hop_limit, relay_byte, snr, rssi, size,
    #  decoded, portnum[, via_mqtt])
    for dt, snd, dst, pid, hs, hl, relay, snr, rssi, size, dec, port, *mqtt in frames:
        next_hop = None if hs is None else 0
        conn.execute(
            "INSERT INTO rx_frame(rx_time_ms, sender, destination, packet_id, hop_start,"
            " hop_limit, relay_byte, next_hop_byte, transport, snr, rssi, size, portnum, decoded,"
            " via_mqtt) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?)",
            (
                T0 + dt,
                snd,
                dst,
                pid,
                hs,
                hl,
                relay,
                next_hop,
                snr,
                rssi,
                size,
                port,
                dec,
                *(mqtt or [0]),
            ),
        )
    for num, role, hw in nodes:
        conn.execute(
            "INSERT INTO node(nodenum, first_heard, last_heard, role, hw_model) VALUES (?,?,?,?,?)",
            (num, T0 // 1000, T0 // 1000 + 21, role, hw),
        )
    for dt, snd, dst, pid, req in reports:
        conn.execute(
            "INSERT INTO remote_report VALUES (?, ?, ?, ?, ?, 70, x'0a00')",
            (T0 + dt, snd, dst, pid, req),
        )
    for dt, snd, pid, direction, idx, node, q4 in hops:
        conn.execute(
            "INSERT INTO route_hop VALUES (?, ?, ?, ?, ?, ?, ?)",
            (snd, pid, T0 + dt, direction, idx, node, q4),
        )
    conn.commit()
    conn.close()
    return path


@pytest.fixture
def mm_db(tmp_path) -> Path:
    return _build(tmp_path / "meshmap.db")


@pytest.fixture
def no_session_db(tmp_path) -> Path:
    """A database meshtasticd has not yet written a session row to."""
    return _build(tmp_path / "meshmap-nosession.db", session=False)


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


def test_summary_counts_tables_decode_states_senders_and_self_frames(mm_db) -> None:
    with meshmap.open_db(mm_db) as db:
        s = db.summary()
    assert s["schema_version"] == 1
    assert s["our_nodenums"] == [US]
    assert s["sessions"][0]["our_node_id"] == "!cd9e2dda"
    assert s["sessions"][0]["modem_preset_name"] == "LONG_FAST"
    assert s["tables"]["rx_frame"] == len(FRAMES)
    assert s["tables"]["route_hop"] == len(HOPS)
    assert set(s["tables"]) == set(meshmap.TABLES) and s["tables"]["rx_corrupt"] == 0
    assert s["frames_by_decoded"] == {"no_channel": 1, "decoded": 10, "decode_failed": 1}
    assert s["senders"] == 3
    assert s["self_frames"] == 2
    assert s["span_hours"] == round(21000 / 3_600_000, 2)
    assert s["last_rx_iso"] == "2023-11-14T22:15:21.000Z"
    assert s["notes"] == []


def test_summary_without_a_session_row_says_our_node_and_self_frames_are_unknown(
    no_session_db,
) -> None:
    with meshmap.open_db(no_session_db) as db:
        s = db.summary()
    assert s["sessions"] == []
    assert s["self_frames"] is None
    assert s["senders"] == 4
    assert any("no session row" in n for n in s["notes"])


# ---------- nodes ------------------------------------------------------------


def test_nodes_drop_self_and_report_direct_failures_and_old_firmware(mm_db) -> None:
    with meshmap.open_db(mm_db) as db:
        r = db.nodes()
    assert [n["nodenum"] for n in r["nodes"]] == [A, OLD, T, R1, R2]
    a = r["nodes"][0]
    assert a["frames_originated"] == 8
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


def test_a_node_is_a_neighbour_when_we_decoded_a_frame_it_transmitted(mm_db) -> None:
    """Guards `neighbour`: A is heard direct; R1 and R2 never originate a packet we hear, but
    copies they relayed are attributed to them (R1 by traceroute, R2 as 0xb2's only
    candidate), so they are listed as neighbours with frames_originated 0. T's packets only
    reach us through relays: an origin 1 hop out. The 0xc3 copy, shared by X1 and X2, names
    no one; origin_hops lists the hops each node's own packets took."""
    with meshmap.open_db(mm_db) as db:
        nodes = _by(db.nodes()["nodes"], "nodenum")
    got = {
        num: (n["neighbour"], n["transmitted"], n["relayed_copies"], n["origin_hops"])
        for num, n in nodes.items()
    }
    assert got == {
        A: (True, {"direct": 2}, 0, [0, 1, 2]),
        OLD: (False, {}, 0, []),
        T: (False, {}, 0, [1]),
        R1: (True, {"traceroute": 3, "traceroute_copy": 2}, 5, []),
        R2: (True, {"sole_candidate": 2}, 2, []),
    }
    r1 = nodes[R1]
    assert (r1["frames_originated"], r1["packets"], r1["all_undecoded"]) == (0, 0, False)
    assert (r1["first_heard_ms"], r1["last_heard_ms"]) == (T0 + 400, T0 + 21000)
    assert r1["role_name"] == "ROUTER"


def test_nodes_limit_truncates(mm_db) -> None:
    with meshmap.open_db(mm_db) as db:
        r = db.nodes(limit=1)
    assert r["total"] == 5
    assert r["truncated"] is True
    assert len(r["nodes"]) == 1


def test_nodes_without_a_session_row_cannot_drop_our_own_node(no_session_db) -> None:
    with meshmap.open_db(no_session_db) as db:
        assert US in {n["nodenum"] for n in db.nodes()["nodes"]}


# ---------- links ------------------------------------------------------------


def test_links_from_direct_relay_and_traceroute_evidence(mm_db) -> None:
    with meshmap.open_db(mm_db) as db:
        r = db.links()
    by_kind: dict[str, list[dict]] = {}
    for link in r["links"]:
        by_kind.setdefault(link["evidence"], []).append(link)
    assert r["total"] == 7

    (direct,) = by_kind["direct"]
    assert (direct["src"], direct["dst"], direct["samples"]) == (A, US, 2)
    assert direct["snr"]["mean"] == 5.5

    relay = _by(by_kind["relay"], "relay_byte")
    assert (relay[0xA1]["src"], relay[0xA1]["samples"], relay[0xA1]["method"]) == (
        R1,
        5,
        "traceroute",
    )
    assert (relay[0xB2]["src"], relay[0xB2]["samples"]) == (R2, 2)
    assert relay[0xB2]["method"] == "sole_candidate"
    assert relay[0xC3]["src"] is None
    assert relay[0xC3]["method"] == "ambiguous"
    assert [c["nodenum"] for c in relay[0xC3]["candidates"]] == [X1, X2]
    assert all(link["dst_self"] and not link["src_self"] for link in by_kind["relay"])
    assert 0 not in relay

    # The reply repeats the request's forward hops: each counts once, and the unknown return
    # hop forms no link.
    trace = {(link["src"], link["dst"]): link for link in by_kind["traceroute"]}
    assert set(trace) == {(A, R2), (R2, R1), (R1, T)}
    assert all(link["samples"] == 1 for link in trace.values())
    assert trace[(A, R2)]["snr"]["mean"] == 5.0
    assert trace[(R2, R1)]["snr"]["mean"] == -2.0
    assert trace[(R1, T)]["snr"]["mean"] == 3.0


def test_links_without_a_session_row_leave_our_node_unknown(no_session_db) -> None:
    with meshmap.open_db(no_session_db) as db:
        r = db.links()
    direct = [link for link in r["links"] if link["evidence"] == "direct"]
    assert {link["dst"] for link in direct} == {None}


# ---------- relays -----------------------------------------------------------


def test_relays_split_first_redundant_and_self_echo_copies(mm_db) -> None:
    with meshmap.open_db(mm_db) as db:
        r = db.relays()
    assert r["airtime_available"] is True
    assert r["unknown_relay_copies"] == 1
    assert [e["relay_byte"] for e in r["relays"]] == [0xC3, 0xA1, 0xB2]
    relay = _by(r["relays"], "relay_byte")

    r1 = relay[0xA1]
    assert [c["role_name"] for c in r1["candidates"]] == ["ROUTER"]
    assert (r1["resolved"], r1["method"]) == (R1, "traceroute")
    assert r1["candidates"][0]["traceroute_evidence"] == 2
    assert r1["possible_collision"] is False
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
    assert (amb["resolved"], amb["method"]) == (None, "ambiguous")
    assert {c["nodenum"] for c in amb["candidates"]} == {X1, X2}
    assert amb["median_delay_ms"] == 600
    assert amb["redundant_airtime_ms"] == round(LONGFAST_216_MS, 1)


def test_relays_without_a_session_row_have_no_airtime_or_self_echoes(no_session_db) -> None:
    with meshmap.open_db(no_session_db) as db:
        r = db.relays()
    assert r["airtime_available"] is False
    relay = _by(r["relays"], "relay_byte")
    assert relay[0xA1]["airtime_ms"] is None
    assert relay[0xA1]["self_echoes"] == 0
    assert relay[0xA1]["redundant_copies"] == 1
    assert relay[0xA1]["first_copies"] == 4


# ---------- traceroutes ------------------------------------------------------


def test_traceroutes_decode_both_directions_and_mark_unknown_hops(mm_db) -> None:
    with meshmap.open_db(mm_db) as db:
        r = db.traceroutes(per_copy=True)
    reply, request = r["copies"]
    assert r["copies_total"] == 2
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
        "self": False,
        "source": "route",
    }
    assert reply["unknown_hops"] == 1


def test_traceroutes_unknown_only_keeps_copies_with_unknown_hops(mm_db) -> None:
    with meshmap.open_db(mm_db) as db:
        r = db.traceroutes(unknown_only=True, per_copy=True)
        assert "copies" not in db.traceroutes()
    assert [t["packet_id"] for t in r["copies"]] == [401]
    assert [(t["origin"], t["request_id"]) for t in r["trips"]] == [(A, 400)]


# A second copy of A's request 400, heard after it went on through X2 (route R2, R1, X2), and
# X1's own request to T that also has packet id 400, never answered.
TRIP_HOPS = [
    *HOPS,
    (20500, A, 400, 0, 0, R2, 20),
    (20500, A, 400, 0, 1, R1, -8),
    (20500, A, 400, 0, 2, X2, 0),
    (30000, X1, 400, 0, 0, R1, 4),
]
TRIP_REPORTS = [*REPORTS, (20500, A, T, 400, 0), (30000, X1, T, 400, 0)]


def test_traceroutes_group_copies_by_requester_and_request_id(tmp_path) -> None:
    """Guards trip grouping: A's two request copies and T's reply share one trip (origin A,
    request 400), and X1's request with the same packet id is a trip of its own. The forward
    route is the reply's, which carries it complete, over an equally long request copy's; the
    return route comes from the reply, and the SNR at each hop is kept."""
    db = _build(tmp_path / "trips.db", hops=TRIP_HOPS, reports=TRIP_REPORTS)
    with meshmap.open_db(db) as m:
        r = m.traceroutes()
        unknown = m.traceroutes(unknown_only=True)
    assert (r["total"], r["truncated"]) == (2, False)
    other, trip = r["trips"]
    assert (other["origin"], other["destination"], other["request_id"]) == (X1, T, 400)
    assert (other["answered"], other["copies"], other["back"]) == (False, 1, None)
    assert [(h["nodenum"], h["snr_db"]) for h in other["forward"]] == [(R1, 1.0)]

    assert (trip["origin"], trip["destination"], trip["request_id"]) == (A, T, 400)
    assert (trip["origin_id"], trip["destination_id"]) == ("!11110001", "!77770077")
    assert (trip["answered"], trip["copies"]) == (True, 3)
    assert (trip["request_copies"], trip["reply_copies"]) == (2, 1)
    assert (trip["first_ms"], trip["last_ms"]) == (T0 + 20000, T0 + 21000)
    assert [(h["nodenum"], h["snr_db"]) for h in trip["forward"]] == [
        (R2, 5.0),
        (R1, -2.0),
        (T, 3.0),
    ]
    assert [(h["nodenum"], h["snr_db"]) for h in trip["back"]] == [(None, None), (R1, 4.0)]
    assert trip["unknown_hops"] == 1
    assert [t["origin"] for t in unknown["trips"]] == [A]


def test_cli_prints_one_block_per_trip(tmp_path, capsys) -> None:
    """Guards the CLI: `meshmap traceroutes` prints each trip's header, then its forward and
    return routes with the SNR each hop measured; `--per-copy` adds each copy."""
    from meshtastic_mcp import __main__ as cli

    db = _build(tmp_path / "trips.db", hops=TRIP_HOPS, reports=TRIP_REPORTS)
    with pytest.raises(SystemExit) as exit_:
        cli.main(["meshmap", "traceroutes", "--db", str(db)])
    assert exit_.value.code == 0
    out = capsys.readouterr().out
    assert "!11110001 -> !77770077  request 400  answered  copies 3 (request 2, reply 1)" in out
    assert "forward !11110001 > !333300b2 (+5.0 dB) > !222200a1 (-2.0 dB) > !77770077" in out
    assert "back    !77770077 > unknown (?) > !222200a1 (+4.0 dB)" in out
    assert "!444400c3 -> !77770077  request 400  unanswered  copies 1" in out
    assert "copy " not in out
    with pytest.raises(SystemExit):
        cli.main(["meshmap", "traceroutes", "--per-copy", "--db", str(db)])
    assert "copy 401 back    !77770077 unknown !222200a1" in capsys.readouterr().out


# Our own traceroutes. Request 500 to T, overheard as R1 rebroadcast it, and T's reply 501
# addressed to us, heard at -20 dB via R1, which measured T at -16.5 dB on the way back. Request
# 600 to X1, overheard via R1 (+1 dB) and never answered. Request 700 to X2, heard with no
# hops recorded and never answered.
OUR_TRIP_FRAMES = [
    *FRAMES,
    (40000, US, T, 500, 3, 2, 0xA1, 2.0, -95, 90, 1, 70),
    (42000, T, US, 501, 3, 2, 0xA1, -20.0, -121, 90, 1, 70),
    (50000, US, X1, 600, 3, 2, 0xA1, 1.0, -98, 90, 1, 70),
    (60000, US, X2, 700, 3, 3, 0x01, 6.0, -80, 90, 1, 70),
]
OUR_TRIP_HOPS = [
    *HOPS,
    (40000, US, 500, 0, 0, R1, 8),
    (42000, T, 501, 0, 0, R1, 8),
    (42000, T, 501, 0, 1, T, 12),
    (42000, T, 501, 1, 0, R1, -66),
    (50000, US, 600, 0, 0, R1, 4),
]
OUR_TRIP_REPORTS = [
    *REPORTS,
    (40000, US, T, 500, 0),
    (42000, T, US, 501, 500),
    (50000, US, X1, 600, 0),
    (60000, US, X2, 700, 0),
]


def _our_trips(path: Path, frames: list[tuple] = OUR_TRIP_FRAMES, **kw) -> dict:
    db = _build(path, frames=frames, hops=OUR_TRIP_HOPS, reports=OUR_TRIP_REPORTS)
    with meshmap.open_db(db) as m:
        return m.traceroutes(**kw)


def test_a_reply_we_received_ends_its_return_route_at_us(tmp_path) -> None:
    """Guards the receive hop: T's reply to our request 500 lists R1 (-16.5 dB) on its way
    back, and its last leg is R1 to us, which the route never records. We heard that copy at
    -20 dB in rx_frame, so the return route ends with our node at -20 dB, marked source
    rx_frame; the hops the route recorded are source route. A's trip, which we only overheard,
    gets no such hop."""
    r = _our_trips(tmp_path / "t.db", per_copy=True)
    trips = {(t["origin"], t["request_id"]): t for t in r["trips"]}
    ours = trips[(US, 500)]
    assert (ours["answered"], ours["partial"]) == (True, False)
    assert [(h["nodenum"], h["snr_db"], h["self"], h["source"]) for h in ours["back"]] == [
        (R1, -16.5, False, "route"),
        (US, -20.0, True, "rx_frame"),
    ]
    assert ours["unknown_hops"] == 0
    assert [h["source"] for h in trips[(A, 400)]["back"]] == ["route", "route"]
    copy = next(c for c in r["copies"] if c["packet_id"] == 501)
    assert [(h["nodenum"], h["source"]) for h in copy["back"]["hops"]] == [
        (R1, "route"),
        (US, "rx_frame"),
    ]
    assert [
        h["source"] for h in next(c for c in r["copies"] if c["packet_id"] == 401)["back"]["hops"]
    ] == ["route", "route"]


def test_a_reply_with_no_lora_copy_logged_gets_no_receive_hop(tmp_path) -> None:
    """Guards the rx_frame lookup: with no rx_frame row for the reply copy (it reached us
    another way), the return route stops at the last hop the route recorded."""
    frames = [f for f in OUR_TRIP_FRAMES if f[3] != 501]
    r = _our_trips(tmp_path / "t.db", frames=frames)
    ours = next(t for t in r["trips"] if t["request_id"] == 500)
    assert [(h["nodenum"], h["source"]) for h in ours["back"]] == [(R1, "route")]


def test_an_unanswered_trip_s_forward_route_is_partial(tmp_path) -> None:
    """Guards `partial`: request 600 was never answered, so its forward route is only what we
    overheard (R1 rebroadcasting it), not the way to X1. Request 500's forward route came from
    T's reply, complete. Request 700 has no forward route to be partial."""
    r = _our_trips(tmp_path / "t.db")
    trips = {t["request_id"]: t for t in r["trips"] if t["origin"] == US}
    assert (trips[600]["answered"], trips[600]["partial"], trips[600]["back"]) == (
        False,
        True,
        None,
    )
    assert [(h["nodenum"], h["snr_db"]) for h in trips[600]["forward"]] == [(R1, 1.0)]
    assert trips[500]["partial"] is False
    assert (trips[700]["answered"], trips[700]["forward"], trips[700]["partial"]) == (
        False,
        None,
        False,
    )


def test_cli_ends_our_return_route_at_us_and_marks_partial_routes(tmp_path, capsys) -> None:
    from meshtastic_mcp import __main__ as cli

    db = _build(
        tmp_path / "t.db", frames=OUR_TRIP_FRAMES, hops=OUR_TRIP_HOPS, reports=OUR_TRIP_REPORTS
    )
    with pytest.raises(SystemExit):
        cli.main(["meshmap", "traceroutes", "--db", str(db)])
    out = capsys.readouterr().out
    assert "back    !77770077 > !222200a1 (-16.5 dB) > us (-20.0 dB)\n" in out
    assert "forward !cd9e2dda > !222200a1 (+1.0 dB)  (partial, overheard)\n" in out
    assert "forward !cd9e2dda > !222200a1 (+2.0 dB) > !77770077 (+3.0 dB)\n" in out


# ---------- time windows -----------------------------------------------------


def _iso(ms: int, zone: str = "Z") -> str:
    from datetime import UTC, datetime

    t = datetime.fromtimestamp(ms / 1000, tz=UTC).isoformat(timespec="milliseconds")
    return t.replace("+00:00", zone)


@pytest.mark.parametrize(
    "since",
    [
        "-2s",
        "2s",
        _iso(T0 + 19000),
        _iso(T0 + 19000, "+00:00"),
        _iso(T0 + 19000, ""),
        T0 + 19000,
        str(T0 + 19000),
    ],
)
def test_since_accepts_relative_iso_and_epoch_ms(mm_db, since) -> None:
    with meshmap.open_db(mm_db) as db:
        r = db.nodes(since=since)
    assert r["window_start_ms"] == T0 + 19000
    assert r["window_start_iso"] == _iso(T0 + 19000)
    assert r["window_end_ms"] is None
    assert [(n["nodenum"], n["frames_originated"]) for n in r["nodes"]] == [
        (A, 1),
        (T, 1),
        (R1, 0),
    ]


def test_window_notes_say_how_relative_and_zoneless_times_were_read(mm_db) -> None:
    with meshmap.open_db(mm_db) as db:
        rel = db.nodes(since="-2s")["notes"]
        bare = db.nodes(since=_iso(T0 + 19000, ""))["notes"]
        zoned = db.nodes(since=_iso(T0 + 19000))["notes"]
    assert any("newest frame" in n and _iso(T0 + 21000) in n for n in rel)
    assert any("read as UTC" in n for n in bare)
    assert zoned == []


def test_until_closes_the_window_inclusively(mm_db) -> None:
    with meshmap.open_db(mm_db) as db:
        r = db.nodes(since=T0 + 5000, until=T0 + 9000)
    assert (r["window_start_ms"], r["window_end_ms"]) == (T0 + 5000, T0 + 9000)
    assert [(n["nodenum"], n["frames_originated"]) for n in r["nodes"]] == [
        (A, 3),
        (R1, 0),
        (R2, 0),
    ]


@pytest.mark.parametrize(
    ("since", "until", "match"),
    [
        ("yesterday", None, "relative"),
        ("-2w", None, "relative"),
        (T0 + 9000, T0 + 5000, "is after until"),
    ],
)
def test_bad_windows_are_refused(mm_db, since, until, match) -> None:
    with meshmap.open_db(mm_db) as db, pytest.raises(meshmap.MeshMapError, match=match):
        db.nodes(since=since, until=until)


# ---------- relay-byte resolution ---------------------------------------------

# A second capture for relay resolution. Our node US (low byte 0xda) hears:
# - N1 and N2, both ending in 0xf0, each once with no hops used; then 23 copies from ORIG via
#   relay byte 0xf0 at +6 dB and one at -20 dB: two nodes behind one byte.
# - D (0xd4) once direct; E also ends in 0xd4 but is only known from NODEINFO. Copies via
#   0xd4 resolve to D, the only one heard direct.
# - Q (0x7b) once direct, and a traceroute request from ORIG whose route ends at P (0x7b) when
#   it reaches us via 0x7b: the traceroute names P over the direct sender Q.
# - One copy via 0x99, which no known node ends in, and one via 0xda, our own low byte.
# - D's traceroute reply to us (heard direct) whose forward route starts at us: D heard us
#   at -8 dB.
N1, N2, ORIG = 0x0E807CF0, 0xE66788F0, 0x0A0A0A0A
D, E = 0x123400D4, 0x567800D4
P, Q = 0x1234007B, 0x9999007B
BYTE_FRAMES = [
    (0, N1, 0xFFFFFFFF, 1, 3, 3, 0xF0, 7.0, -80, 40, 1, 1),
    (10, N2, 0xFFFFFFFF, 2, 3, 3, 0xF0, -19.0, -125, 40, 1, 1),
    *[(100 + i, ORIG, 0xFFFFFFFF, 10 + i, 3, 2, 0xF0, 6.0, -85, 40, 1, 1) for i in range(23)],
    (200, ORIG, 0xFFFFFFFF, 40, 3, 2, 0xF0, -20.0, -126, 40, 1, 1),
    (300, D, 0xFFFFFFFF, 50, 3, 3, 0xD4, -10.75, -115, 40, 1, 1),
    (400, ORIG, 0xFFFFFFFF, 51, 3, 1, 0xD4, -11.0, -116, 40, 1, 1),
    (410, US, 0xFFFFFFFF, 52, 3, 2, 0xD4, -12.0, -117, 40, 1, 1),
    (500, Q, 0xFFFFFFFF, 60, 3, 3, 0x7B, 1.0, -100, 40, 1, 1),
    (600, ORIG, 0x01020304, 900, 3, 2, 0x7B, 2.0, -99, 40, 1, 70),
    (700, ORIG, 0xFFFFFFFF, 61, 3, 1, 0x99, 0.0, -101, 40, 1, 1),
    (800, ORIG, 0xFFFFFFFF, 62, 3, 1, 0xDA, 0.0, -101, 40, 1, 1),
    (900, D, US, 501, 3, 3, 0xD4, -10.0, -114, 40, 1, 70),
]
BYTE_NODES = [(N1, 0, 9), (N2, 0, 9), (ORIG, 0, 9), (D, 0, 9), (E, 2, 9), (Q, 0, 9)]
BYTE_HOPS = [(600, ORIG, 900, 0, 0, P, 8), (900, D, 501, 0, 0, D, -32)]
BYTE_REPORTS = [(600, ORIG, 0x01020304, 900, 0), (900, D, US, 501, 500)]


@pytest.fixture
def bytes_db(tmp_path) -> Path:
    return _build(
        tmp_path / "bytes.db",
        frames=BYTE_FRAMES,
        nodes=BYTE_NODES,
        hops=BYTE_HOPS,
        reports=BYTE_REPORTS,
    )


def test_relay_byte_resolution_methods_in_priority_order(bytes_db) -> None:
    with meshmap.open_db(bytes_db) as db:
        relay = _by(db.relays()["relays"], "relay_byte")
    assert (relay[0x7B]["resolved"], relay[0x7B]["method"]) == (P, "traceroute")
    assert [c["nodenum"] for c in relay[0x7B]["candidates"]] == [P, Q]
    assert relay[0x7B]["candidates"][0]["traceroute_evidence"] == 1
    assert relay[0x7B]["candidates"][1]["direct_evidence"] == 1
    # Both have evidence, so the byte may be two nodes even though the traceroute settles it.
    assert relay[0x7B]["possible_collision"] is True

    d4 = relay[0xD4]
    assert (d4["resolved"], d4["method"]) == (D, "direct_sender")
    assert [c["nodenum"] for c in d4["candidates"]] == [D, E]
    assert d4["possible_collision"] is False
    assert d4["snr_clusters"] is None

    assert (relay[0x99]["resolved"], relay[0x99]["method"]) == (None, "no_candidate")
    assert relay[0x99]["candidates"] == []
    assert relay[0xDA]["our_byte"] is True
    assert relay[0xD4]["our_byte"] is False


def test_two_snr_clusters_matching_two_direct_senders_split_the_byte(bytes_db) -> None:
    # N1 is heard direct at 7 dB and N2 at -19 dB: N1 anchors the main cluster, and their own
    # SNRs lie 26 dB apart, so the -20 dB copy goes to N2, the nearest.
    with meshmap.open_db(bytes_db) as db:
        f0 = _by(db.relays()["relays"], "relay_byte")[0xF0]
        f0_links = [k for k in db.links()["links"] if k.get("relay_byte") == 0xF0]
    assert {c["nodenum"] for c in f0["candidates"]} == {N1, N2}
    assert all(c["direct_evidence"] == 1 for c in f0["candidates"])
    assert f0["possible_collision"] is True
    assert f0["snr_clusters"] == [
        {"count": 1, "mean": -20.0, "min": -20.0, "max": -20.0},
        {"count": 23, "mean": 6.0, "min": 6.0, "max": 6.0},
    ]
    assert (f0["resolved"], f0["method"], f0["split"]) == (N1, "snr_anchor", "direct_snr")
    assert [(s["nodenum"], s["copies"]) for s in f0["split_nodes"]] == [(N2, 1), (N1, 23)]
    assert f0["outlier_copies"] == 0
    assert sorted((k["src"], k["samples"]) for k in f0_links) == [(N1, 23), (N2, 1)]


def test_an_anchored_byte_keeps_its_outlier_and_flags_on_the_topology_link(tmp_path) -> None:
    """Guards the outlier of an anchored byte: N1's own SNR (+7, heard direct) anchors the +6 dB
    main cluster with no proof of a collision; N2 is now heard direct at 0 dB, 7 dB from N1, too
    close to tell copies apart and far from the -20 dB copy, so nothing names that copy. It
    stays an outlier on N1's link, out of its SNR, and the link keeps the collision flags."""
    frames = [(*f[:7], 0.0, *f[8:]) if f[1] == N2 else f for f in BYTE_FRAMES]
    path = _build(
        tmp_path / "unsplit.db",
        frames=frames,
        nodes=BYTE_NODES,
        hops=BYTE_HOPS,
        reports=BYTE_REPORTS,
    )
    with meshmap.open_db(path) as db:
        f0 = _by(db.relays()["relays"], "relay_byte")[0xF0]
        topo = db.topology()
        nodes = _by(db.nodes()["nodes"], "nodenum")
    assert (f0["resolved"], f0["method"], f0["split"]) == (N1, "snr_anchor", None)
    # The outlier names no one, so it is not among the frames N1 transmitted.
    assert nodes[N1]["transmitted"] == {"direct": 1, "snr_anchor": 23}
    assert nodes[N2]["transmitted"] == {"direct": 1}
    assert f0["anchor"] == {
        "nodenum": N1,
        "node_id": "!0e807cf0",
        "evidence": "direct_snr",
        "evidence_snr": 7.0,
    }
    assert f0["nearest_evidence"] is None
    assert (f0["possible_collision"], f0["collision_proven"], f0["outlier_copies"]) == (
        True,
        False,
        1,
    )
    link = next(k for k in topo["links"] if k["source"] == "!0e807cf0")
    assert (link["possible_collision"], link["relay_byte"], link["split"]) == (True, 0xF0, None)
    assert link["candidates"] == ["!0e807cf0", "!e66788f0"]
    assert link["snr_clusters"] == f0["snr_clusters"]
    assert (link["frames"], link["direct_frames"], link["outlier_frames"]) == (25, 1, 1)
    assert (link["snr"]["n"], link["snr"]["mean"]) == (24, 6.04)
    assert "relay:0xf0" not in {n["id"] for n in topo["nodes"]}


def test_snr_clusters_split_only_at_a_gap_of_ten_db() -> None:
    assert meshmap.snr_clusters([1.0, 2.0, 10.9]) is None
    assert meshmap.snr_clusters([1.0, 2.0, 12.0]) == [
        {"count": 2, "mean": 1.5, "min": 1.0, "max": 2.0},
        {"count": 1, "mean": 12.0, "min": 12.0, "max": 12.0},
    ]
    assert meshmap.snr_clusters([5.0]) is None


# ---------- nodedb ---------------------------------------------------------------

# Main capture plus a nodedb: X1 is a 0-hop radio neighbour and X2 is 2 hops away, so relay
# byte 0xc3 resolves to X1. X3 (also 0xc3) is 0 hops away but only over MQTT, so it does not
# count. A's nodedb entry overrides its NODEINFO role and adds names.
NODEDB = [
    (A, "Alpha base", "ALF", 43, ROLE_ROUTER, 0, 1),
    (X1, "Hilltop", "HIL", 9, ROLE_CLIENT, 0, 1),
    (X2, None, None, 9, None, 2, 1),
    (0x999900C3, "Over MQTT", "MQT", 9, ROLE_CLIENT, 0, 0),
]


@pytest.fixture
def nodedb_db(tmp_path) -> Path:
    return _build(tmp_path / "meshmap-nodedb.db", nodedb=NODEDB)


def test_nodedb_resolves_a_relay_byte_no_frame_settles(nodedb_db) -> None:
    with meshmap.open_db(nodedb_db) as db:
        r = db.relays()
        c3 = _by(r["relays"], "relay_byte")[0xC3]
    assert (c3["resolved"], c3["method"]) == (X1, "nodedb_direct")
    assert c3["candidates"][0]["hops_away"] == 0
    assert {c["nodenum"] for c in c3["candidates"]} == {X1, X2, 0x999900C3}
    assert r["notes"] == []


def test_names_and_role_come_from_nodedb_ahead_of_nodeinfo(nodedb_db) -> None:
    with meshmap.open_db(nodedb_db) as db:
        a = _by(db.nodes()["nodes"], "nodenum")[A]
        topo = _by(db.topology()["nodes"], "id")
    assert (a["long_name"], a["short_name"], a["role_name"]) == ("Alpha base", "ALF", "ROUTER")
    assert topo["!11110001"]["short_name"] == "ALF"
    assert topo["!444400c3"]["kind"] == "neighbour"


# The Pi's relay byte 0xf0 on 2026-12-10: 48 copies around +6 dB and one at -20.25 dB, and no
# frame or traceroute copy of their own from either 0xf0 node in the window; only NodeDB's
# SNRs (+6.5 for d8ac, -20.5 for 88f0, both 0 hops away over RF) differ.
PI_SNRS = [5.5, 6.0, 6.25, 7.25] * 12


@pytest.fixture
def pi_db(tmp_path) -> Path:
    frames = [
        (100 + i, ORIG, 0xFFFFFFFF, 10 + i, 3, 2, 0xF0, snr, -85, 40, 1, 1)
        for i, snr in enumerate(PI_SNRS)
    ] + [
        (200, ORIG, 0xFFFFFFFF, 99, 3, 2, 0xF0, -20.25, -126, 40, 1, 1),
        # Relayed by some other node sharing our low byte, 0xda.
        (300, ORIG, 0xFFFFFFFF, 98, 3, 2, 0xDA, 1.0, -100, 40, 1, 1),
    ]
    nodedb = [
        (N1, "d8ac node", "d8ac", 9, ROLE_CLIENT, 0, 1, 6.5),
        (N2, "88f0 node", "88f0", 9, ROLE_CLIENT, 0, 1, -20.5),
        (US, "Our Pi", "OUR", 9, ROLE_CLIENT, 0, 1, None, 0),
    ]
    return _build(tmp_path / "pi.db", frames=frames, nodes=[], hops=[], reports=[], nodedb=nodedb)


def test_nodedb_snr_alone_never_splits_a_relay_byte(pi_db) -> None:
    """Guards NodeDB's place in a split: its snr and hops_away are the last packet's and change
    with routing (88f0 read 1 hop and +6.75 dB once its NodeInfo came via d8ac), so the Pi's
    48 copies near +6 dB and one at -20.25 dB stay one ambiguous byte although NodeDB has d8ac
    at +6.5 and 88f0 at -20.5, both 0 hops away. Nothing anchors either cluster, and the
    ambiguous relay:0xf0 link keeps the collision flags and leaves the -20.25 copy out of its
    SNR."""
    with meshmap.open_db(pi_db) as db:
        f0 = _by(db.relays()["relays"], "relay_byte")[0xF0]
        topo = db.topology()
    assert (f0["copies"], f0["possible_collision"]) == (49, True)
    assert [c["count"] for c in f0["snr_clusters"]] == [1, 48]
    assert (f0["resolved"], f0["method"], f0["split"], f0["split_nodes"]) == (
        None,
        "ambiguous",
        None,
        None,
    )
    assert (f0["anchor"], f0["nearest_evidence"], f0["outlier_copies"]) == (None, None, 1)
    ids = {n["id"] for n in topo["nodes"]}
    assert "relay:0xf0" in ids and "!e66788f0" not in ids
    link = next(k for k in topo["links"] if k["source"] == "relay:0xf0")
    assert (link["possible_collision"], link["relay_byte"], link["split"]) == (True, 0xF0, None)
    assert link["candidates"] == ["!0e807cf0", "!e66788f0"]
    assert (link["frames"], link["outlier_frames"], link["snr"]["n"]) == (49, 1, 48)


# The Pi's relay byte 0xf0 in the field run, scaled down. d8ac (N1) and 88f0 (N2) share it.
# Copies via 0xf0 cluster near +6.4 dB (10) and -19.5 dB (4), and packet 30 came via 0xf0 twice
# (+6.5 with hop limit 2, -19.75 with 1): a proven collision. Packet 900, a traceroute request
# towards F0_DEST, reached us via 0xf0 with route [5555, d8ac]. Packet 901, base's reply to us,
# reached us via 0xf0 at -20.0 dB with route_back [88f0] (88f0 heard base at -16.5). A relay
# appends itself to the route it extends before rebroadcasting, so the last entry sent us the
# copy: d8ac sent 900's and 88f0 sent 901's. NodeDB has d8ac 0 hops away at +6.25 and 88f0
# 1 hop away at +6.75, the last relay's SNR once its NodeInfo came via d8ac.
F0_DEST = 0x01020304


def _field_f0_db(
    path: Path,
    *,
    proof: bool = True,
    third: bool = False,
    n1_direct_snr: float | None = 6.25,
    n1_tr_snr: float | None = 6.5,
    n2_traced: bool = True,
    n2_direct_snr: float | None = None,
    n1_nodedb: tuple[int, float] = (0, 6.25),
    n2_nodedb: tuple[int, float] = (1, 6.75),
) -> Path:
    """`n1_tr_snr` None: packet 900 arrives at +6.5 dB with no hop named (a relay that did not
    add itself); `n2_traced` False: the same for 901. `*_nodedb` are (hops_away, snr)."""
    req_snr = 6.5 if n1_tr_snr is None else n1_tr_snr
    frames = []
    for node, snr in ((N1, n1_direct_snr), (N2, n2_direct_snr)):
        if snr is not None:
            frames += [
                (i, node, 0xFFFFFFFF, node % 97 + i, 3, 3, 0xF0, snr, -80, 40, 1, 1)
                for i in range(3)
            ]
    frames += [
        (100 + i, ORIG, 0xFFFFFFFF, 10 + i, 3, 2, 0xF0, snr, -85, 40, 1, 1)
        for i, snr in enumerate([6.0, 6.25, 6.5, 6.75] * 2)
    ]
    frames += [
        (200, ORIG, 0xFFFFFFFF, 30, 3, 2, 0xF0, 6.5, -84, 40, 1, 1),
        (210, ORIG, 0xFFFFFFFF, 30 if proof else 31, 3, 1, 0xF0, -19.75, -125, 40, 1, 1),
        (220, ORIG, 0xFFFFFFFF, 32, 3, 1, 0xF0, -19.25, -125, 40, 1, 1),
        (230, ORIG, 0xFFFFFFFF, 33, 3, 1, 0xF0, -19.0, -125, 40, 1, 1),
        (300, ORIG, F0_DEST, 900, 4, 2, 0xF0, req_snr, -84, 40, 1, 70),
        (310, BASE, US, 901, 3, 2, 0xF0, -20.0, -126, 40, 1, 70),
    ]
    nodedb = [
        (N1, "d8ac node", "d8ac", 9, ROLE_CLIENT, n1_nodedb[0], 1, n1_nodedb[1]),
        (N2, "88f0 node", "88f0", 9, ROLE_CLIENT, n2_nodedb[0], 1, n2_nodedb[1]),
    ]
    if third:
        nodedb.append((0x777777F0, "far f0", "77f0", 9, ROLE_CLIENT, 2, 1))
    return _build(
        path,
        frames=frames,
        nodes=[],
        hops=[
            (300, ORIG, 900, 0, 0, 0x55555555, 30),
            (300, ORIG, 900, 0, 1, None if n1_tr_snr is None else N1, 25),
            (310, BASE, 901, 0, 0, N1, 26),
            (310, BASE, 901, 1, 0, N2 if n2_traced else None, -66),
        ],
        reports=[(300, ORIG, F0_DEST, 900, 0), (310, BASE, US, 901, 777)],
        nodedb=nodedb,
    )


def _relay_of(db: meshmap.MeshMap, sender: int, packet_id: int) -> dict:
    [copy] = db.packet(sender, packet_id)["copies"]
    return copy["relay"]


def test_a_traceroute_copy_names_its_transmitter_and_anchors_the_split(tmp_path) -> None:
    """Guards per-copy attribution, the field case: base's reply came via 0xf0 at -20.0 dB with
    route_back [88f0], so 88f0 sent that copy though the byte as a whole is ambiguous (a
    traceroute ends at each of d8ac and 88f0) and NodeDB says 88f0 is 1 hop away at +6.75.
    d8ac's traceroute copy (+6.5) anchors the main cluster; the two nodes' own SNRs lie 26.5 dB
    apart, so each other copy goes to the nearest: the -19.5 cluster to 88f0."""
    with meshmap.open_db(_field_f0_db(tmp_path / "f0.db")) as db:
        f0 = _by(db.relays()["relays"], "relay_byte")[0xF0]
        reply, request = _relay_of(db, BASE, 901), _relay_of(db, ORIG, 900)
        topo = db.topology()
        links = db.links()
    assert (reply["resolved"], reply["method"]) == (N2, "traceroute_copy")
    assert (request["resolved"], request["method"]) == (N1, "traceroute_copy")
    assert [c["traceroute_evidence"] for c in _by(f0["candidates"], "nodenum").values()] == [1, 1]
    assert (f0["resolved"], f0["method"], f0["split"]) == (N1, "snr_anchor", "traceroute_copy")
    assert (f0["anchor"]["nodenum"], f0["anchor"]["evidence"]) == (N1, "traceroute_copy")
    assert [
        (s["nodenum"], s["copies"], s["evidence"], s["evidence_snr"]) for s in f0["split_nodes"]
    ] == [(N2, 4, "traceroute_copy", -20.0), (N1, 10, "traceroute_copy", 6.5)]
    assert not any("split by elimination" in n for n in f0.get("notes", []))
    nb = {k["source"]: k for k in topo["links"] if k["kind"] == "neighbour"}
    assert (nb["!e66788f0"]["frames"], nb["!e66788f0"]["snr"]["mean"]) == (4, -19.5)
    assert "relay:0xf0" not in {n["id"] for n in topo["nodes"]}
    relay = [
        (k["src"], k["samples"], k["method"]) for k in links["links"] if k.get("relay_byte") == 0xF0
    ]
    assert relay == [(N1, 10, "snr_anchor"), (N2, 4, "snr_nearest")]


def test_a_traceroute_copy_is_attributed_even_when_the_byte_stays_ambiguous(tmp_path) -> None:
    """Guards per-copy attribution without an anchor: d8ac's one traceroute copy came in at
    0 dB, matching neither cluster, it has no direct frames and nothing proves a collision, so
    nothing claims the main cluster and the byte stays ambiguous. Still the request copy goes
    to d8ac and the reply copy to 88f0 (traceroute_copy); the two nodes' own SNRs lie 20 dB
    apart, so the other -19.5 cluster copies go to 88f0, the nearest (snr_nearest), and the 9
    main-cluster copies stay relay:0xf0."""
    path = _field_f0_db(tmp_path / "f0.db", proof=False, n1_direct_snr=None, n1_tr_snr=0.0)
    with meshmap.open_db(path) as db:
        f0 = _by(db.relays()["relays"], "relay_byte")[0xF0]
        reply = _relay_of(db, BASE, 901)
        topo = db.topology()
        links = db.links()
        quality = _by(db.link_quality()["links"], "id")
    assert (f0["resolved"], f0["method"], f0["split"]) == (None, "ambiguous", None)
    assert (reply["resolved"], reply["method"]) == (N2, "traceroute_copy")
    relay = [
        (k["src"], k["samples"], k["method"]) for k in links["links"] if k.get("relay_byte") == 0xF0
    ]
    assert relay == [(None, 9, "ambiguous"), (N2, 4, "snr_nearest"), (N1, 1, "traceroute_copy")]
    assert f0["anchor"] is None
    assert [o["nodenum"] for o in f0["nearest_evidence"]] == [N1, N2]
    nb = {k["source"]: k for k in topo["links"] if k["kind"] == "neighbour"}
    assert (nb["!e66788f0"]["frames"], nb["!e66788f0"]["snr"]["mean"]) == (4, -19.5)
    assert nb["relay:0xf0"]["frames"] == 9
    assert (quality["!e66788f0"]["relayed_frames"], quality["relay:0xf0"]["frames"]) == (4, 9)


def _route_append_db(tmp_path: Path, *, n1_appends: bool, n2_appends: bool) -> Path:
    """The 0xf0 field case with each traceroute copy's relay adding itself or not: 900 is
    ORIG's request relayed by d8ac (2 hops, route [5555, d8ac or NULL]), 901 base's reply
    relayed by 88f0 (1 hop, route_back [88f0 or NULL])."""
    return _field_f0_db(
        tmp_path / "f0.db", n1_tr_snr=6.5 if n1_appends else None, n2_traced=n2_appends
    )


def test_relays_flag_a_relay_that_never_adds_itself_to_traceroutes(tmp_path, capsys) -> None:
    """Guards MeshMap.relays()'s route_append, from the field: the T-Beam's traceroute to 70ed
    came back via WCKD (relay byte 0x27) with no WCKD entry in route_back, so the T-Beam showed
    an unknown hop. A relay appends itself to the route a traceroute travels before it
    rebroadcasts, and MeshMap pads one that did not with NULL. So a relayed copy whose route
    ends in NULL, with no node ending in its relay byte, came from a relay that did not add
    itself: older firmware, or no channel key. Firmware version is not on air, so this is the
    only hint we get. Both copies via 0xf0 here end in NULL, so 0xf0 is "never", with a note
    and a CLI flag. If the check is dropped or inverted, the byte reads "appends" or null and
    the hint is lost."""
    from meshtastic_mcp import __main__ as cli

    path = _route_append_db(tmp_path, n1_appends=False, n2_appends=False)
    with meshmap.open_db(path) as db:
        r = db.relays()
    f0 = _by(r["relays"], "relay_byte")[0xF0]
    assert (f0["traceroutes_appended"], f0["traceroutes_not_appended"]) == (0, 2)
    assert f0["route_append"] == "never"
    assert meshmap._NO_APPEND_NOTE in r["notes"]
    with pytest.raises(SystemExit):
        cli.main(["meshmap", "relays", "--db", str(path)])
    assert "TRACEROUTE: NEVER adds itself (2 not, 0 did)" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("n1_appends", "n2_appends", "counts", "verdict", "appended_by"),
    [
        (True, True, (2, 0), "appends", ["!0e807cf0", "!e66788f0"]),
        (False, True, (1, 1), "mixed", ["!e66788f0"]),
    ],
)
def test_relays_route_append_appends_or_mixed(
    tmp_path, capsys, n1_appends, n2_appends, counts, verdict, appended_by
) -> None:
    """Guards the other route_append verdicts: when every traceroute copy via 0xf0 names a node
    ending in f0 the relay "appends" (no note); one of each is "mixed", since 0xf0 is two nodes
    here (d8ac and 88f0) and only one of them adds itself. traceroutes_appended_by names the
    nodes the routes did name (88f0 alone when mixed), so on a shared byte the reader can see
    that the copies that did not may be another node's, as on the field's 0x6c, which three
    nodes share. A byte with no relayed traceroute copy stays null rather than claiming
    either."""
    from meshtastic_mcp import __main__ as cli

    with meshmap.open_db(
        _route_append_db(tmp_path, n1_appends=n1_appends, n2_appends=n2_appends)
    ) as db:
        r = db.relays()
    by = _by(r["relays"], "relay_byte")
    f0 = by[0xF0]
    assert (f0["traceroutes_appended"], f0["traceroutes_not_appended"]) == counts
    assert f0["route_append"] == verdict
    assert f0["traceroutes_appended_by"] == appended_by
    assert (meshmap._NO_APPEND_NOTE in r["notes"]) == (verdict == "mixed")
    assert all(e["route_append"] is None for b, e in by.items() if b != 0xF0)
    if verdict == "mixed":
        with pytest.raises(SystemExit):
            cli.main(["meshmap", "relays", "--db", str(tmp_path / "f0.db")])
        assert "TRACEROUTE: MIXED adds itself (1 not, 1 did !e66788f0)" in capsys.readouterr().out


def test_a_route_ending_in_another_node_does_not_judge_the_relay(tmp_path) -> None:
    """Guards the "cannot tell" case: a route that ends in a known node not ending in the
    relay byte (a relay that did not add itself before a later relay that did, with no padding
    left for it) says nothing about whether the copy's relay appended. It must not count either
    way, so 900 leaves 0xf0 judged on 901 alone."""
    path = _route_append_db(tmp_path, n1_appends=True, n2_appends=True)
    conn = sqlite3.connect(path)
    conn.execute(
        "UPDATE route_hop SET nodenum = 0x12345678 WHERE packet_id = 900 AND direction = 0"
        " AND idx = 1"
    )
    conn.commit()
    conn.close()
    with meshmap.open_db(path) as db:
        f0 = _by(db.relays()["relays"], "relay_byte")[0xF0]
        copies = {c["packet_id"]: c for c in db.traceroutes(per_copy=True)["copies"]}
    assert (f0["traceroutes_appended"], f0["traceroutes_not_appended"]) == (1, 0)
    assert (copies[900]["relay_byte"], copies[900]["relay_appended"]) == (0xF0, None)


def test_a_request_with_an_empty_route_still_counts_as_a_copy(tmp_path) -> None:
    """Guards MeshMap._paths()'s rx_frame fallback, from the field: d8ac's own transmission of
    its request to 70ed (0 hops used) was decoded, but its RouteDiscovery was still empty, so
    it encoded to 0 bytes and firmware MeshMap wrote no remote_report row for it. Without the
    fallback, that copy drops out of the trip's request_copies and the per-copy list. A
    decoded traceroute frame with no report row is such a request (a reply always carries the
    destination's SNR), so it counts as a request copy with no route. One that has a report
    row must not count twice."""
    path = _route_append_db(tmp_path, n1_appends=True, n2_appends=True)
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO rx_frame(rx_time_ms, sender, destination, packet_id, hop_start, hop_limit,"
        " relay_byte, transport, snr, rssi, size, portnum, decoded)"
        " VALUES (?, ?, ?, 900, 4, 4, 0x0A, 1, 2.0, -90, 30, 70, 1)",
        (T0 + 290, ORIG, F0_DEST),
    )
    conn.commit()
    conn.close()
    with meshmap.open_db(path) as db:
        r = db.traceroutes(per_copy=True)
    trip = _by(r["trips"], "origin")[ORIG]
    assert (trip["copies"], trip["request_copies"], trip["reply_copies"]) == (2, 2, 0)
    assert trip["first_ms"] == T0 + 290
    assert [h["nodenum"] for h in trip["forward"]] == [0x55555555, N1]
    own = [c for c in r["copies"] if c["rx_time_ms"] == T0 + 290]
    assert [(c["is_reply"], c["towards"], c["back"], c["relay_byte"]) for c in own] == [
        (False, None, None, None)
    ]
    assert r["copies_total"] == 3


def test_traceroutes_name_the_relay_that_left_an_unknown_hop(tmp_path, capsys) -> None:
    """Guards MeshMap.traceroutes()'s attribution of an unknown hop: when the relay that sent
    us a copy did not add itself, the unknown hop it left (the last of the direction the copy
    travels) carries that copy's relay byte, as the field case's "Unknown hop" was WCKD. The
    CLI prints it as unknown(0xf0), and a note says what an unknown hop is rather than leaving
    `?` to read as a node. Per copy, relay_byte and relay_appended give the same answer. A
    hop not attributed (a route that names the relay) keeps no relay_byte."""
    from meshtastic_mcp import __main__ as cli

    path = _route_append_db(tmp_path, n1_appends=False, n2_appends=False)
    with meshmap.open_db(path) as db:
        r = db.traceroutes(per_copy=True)
    trip = _by(r["trips"], "origin")[ORIG]
    assert [h.get("relay_byte") for h in trip["forward"]] == [None, 0xF0]
    assert trip["forward"][1]["unknown"] is True
    copies = {c["packet_id"]: c for c in r["copies"]}
    assert (copies[900]["relay_byte"], copies[900]["relay_appended"]) == (0xF0, False)
    assert (copies[901]["relay_byte"], copies[901]["relay_appended"]) == (0xF0, False)
    assert copies[901]["back"]["hops"][0]["relay_byte"] == 0xF0
    assert (
        "towards" not in copies[901]
        or copies[901]["towards"] is None
        or all("relay_byte" not in h for h in copies[901]["towards"]["hops"])
    )
    assert meshmap._UNKNOWN_HOP_NOTE[0] in r["notes"]
    with pytest.raises(SystemExit):
        cli.main(["meshmap", "traceroutes", "--per-copy", "--db", str(path)])
    out = capsys.readouterr().out
    assert "!55555555 (+7.5 dB) > unknown(0xf0) (+6.2 dB)" in out
    assert "!f0cfe97e > unknown(0xf0) (-16.5 dB) > us (-20.0 dB)" in out
    assert "copy 901 back" in out and "unknown(0xf0)" in out

    (tmp_path / "appends").mkdir()
    with meshmap.open_db(
        _route_append_db(tmp_path / "appends", n1_appends=True, n2_appends=True)
    ) as db:
        r = db.traceroutes(per_copy=True)
    assert all("relay_byte" not in h for h in _by(r["trips"], "origin")[ORIG]["forward"])
    assert {c["relay_appended"] for c in r["copies"]} == {True}
    assert meshmap._UNKNOWN_HOP_NOTE[0] not in r["notes"]


def test_a_proven_collision_with_one_anchored_cluster_splits_by_elimination(tmp_path) -> None:
    """Guards the elimination split: as above, but packet 30 came via 0xf0 twice, proving two
    transmitters. 88f0's traceroute copy (-20.0) anchors the -19.5 dB cluster, d8ac's own SNR
    matches neither, so the +5.75 dB cluster goes to d8ac by elimination; a note says a third
    transmitter cannot be ruled out, and topology has no relay:0xf0 node."""
    path = _field_f0_db(tmp_path / "f0.db", n1_direct_snr=None, n1_tr_snr=0.0)
    with meshmap.open_db(path) as db:
        r = db.relays()
        topo = db.topology()
        links = db.links()
    f0 = _by(r["relays"], "relay_byte")[0xF0]
    assert f0["collision_proven"] is True
    assert [c["count"] for c in f0["snr_clusters"]] == [4, 10]
    assert (f0["resolved"], f0["method"], f0["split"]) == (
        N1,
        "snr_split_by_elimination",
        "elimination+traceroute_copy",
    )
    assert [
        (s["nodenum"], s["copies"], s["evidence"], s["evidence_snr"]) for s in f0["split_nodes"]
    ] == [(N2, 4, "traceroute_copy", -20.0), (N1, 10, "elimination", None)]
    assert f0["outlier_copies"] == 0
    for result in (r, topo, links):
        assert any("0xf0 split by elimination" in n for n in result["notes"])
    ids = {n["id"] for n in topo["nodes"]}
    assert "relay:0xf0" not in ids and {"!0e807cf0", "!e66788f0"} <= ids
    nb = {k["source"]: k for k in topo["links"] if k["kind"] == "neighbour"}
    assert (nb["!e66788f0"]["frames"], nb["!e66788f0"]["snr"]["mean"]) == (4, -19.5)
    assert (nb["!0e807cf0"]["frames"], nb["!0e807cf0"]["snr"]["mean"]) == (10, 5.75)


# The field run's 0xf0 at full size: 91 copies around +6.38 dB and 4 around -19.38, nothing
# proving a collision. d8ac (N1) is heard direct at +6.25; one of the 4 is base's traceroute
# reply with route_back [88f0], at -20.0. Only 88f0 has traceroute evidence, so the byte
# resolves to 88f0 by `traceroute` before any SNR is weighed.
F0_MAIN = [6.0, 6.25, 6.5, 6.75] * 22 + [6.25, 6.5, 6.375]
F0_LOW = [-19.75, -19.0, -18.75]
F0_THIRD = 0x777777F0


def _anchor_f0_db(
    path: Path,
    *,
    n1_direct_snr: float = 6.25,
    n2_traced: bool = True,
    n2_direct_snr: float | None = None,
    third_direct_snr: float | None = None,
    n2_origin_via_n1: bool = False,
) -> Path:
    frames = [
        (i, N1, 0xFFFFFFFF, 1 + i, 3, 3, 0xF0, n1_direct_snr, -80, 40, 1, 1) for i in range(3)
    ]
    if n2_direct_snr is not None:
        frames.append((5, N2, 0xFFFFFFFF, 9, 3, 3, 0xF0, n2_direct_snr, -125, 40, 1, 1))
    nodedb = [
        (N1, "d8ac node", "d8ac", 9, ROLE_CLIENT, 0, 1, 6.25),
        (N2, "88f0 node", "88f0", 9, ROLE_CLIENT, 1, 1, 6.75),
    ]
    if third_direct_snr is not None:
        frames.append((6, F0_THIRD, 0xFFFFFFFF, 8, 3, 3, 0xF0, third_direct_snr, -120, 40, 1, 1))
        nodedb.append((F0_THIRD, "third f0", "77f0", 9, ROLE_CLIENT, 0, 1))
    frames += [
        (100 + i, ORIG, 0xFFFFFFFF, 100 + i, 3, 2, 0xF0, snr, -85, 40, 1, 1)
        for i, snr in enumerate(F0_MAIN + F0_LOW)
    ]
    frames.append((400, BASE, US, 901, 3, 2, 0xF0, -20.0, -126, 40, 1, 70))
    if n2_origin_via_n1:
        # 88f0's own NodeInfo, relayed to us by d8ac (in the +6 dB main cluster).
        frames.append((500, N2, 0xFFFFFFFF, 950, 3, 2, 0xF0, 6.5, -85, 40, 1, 4))
    return _build(
        path,
        frames=frames,
        nodes=[],
        hops=[
            (400, BASE, 901, 0, 0, N1, 26),
            (400, BASE, 901, 1, 0, N2 if n2_traced else None, -66),
        ],
        reports=[(400, BASE, US, 901, 777)],
        nodedb=nodedb,
    )


def test_d8ac_anchors_the_main_cluster_and_88f0_takes_the_copies_nearest_its_own(tmp_path) -> None:
    """Guards the anchor, the field case: d8ac's direct frames (+6.25) lie within 3 dB of the
    +6.38 main cluster, so its 91 copies go to d8ac (snr_anchor) though the byte resolved to
    88f0 by its one traceroute copy and nothing proves a collision. 88f0's traceroute copy
    (-20.0) and d8ac's SNR lie 26 dB apart, so the 4 copies near -20 go to 88f0: the reply by
    its route, the other 3 as nearest. NodeDB's +6.75 for 88f0, 1 hop away, plays no part."""
    with meshmap.open_db(_anchor_f0_db(tmp_path / "f0.db")) as db:
        f0 = _by(db.relays()["relays"], "relay_byte")[0xF0]
        links = db.links()
        topo = db.topology()
        reply, near, main = (
            _relay_of(db, BASE, 901),
            _relay_of(db, ORIG, 100 + len(F0_MAIN)),
            _relay_of(db, ORIG, 100),
        )
    assert [(c["count"], c["mean"]) for c in f0["snr_clusters"]] == [(4, -19.38), (91, 6.38)]
    assert f0["collision_proven"] is False
    assert f0["anchor"] == {
        "nodenum": N1,
        "node_id": "!0e807cf0",
        "evidence": "direct_snr",
        "evidence_snr": 6.25,
    }
    assert [(o["nodenum"], o["evidence_snr"]) for o in f0["nearest_evidence"]] == [
        (N2, -20.0),
        (N1, 6.25),
    ]
    assert (f0["resolved"], f0["method"], f0["split"]) == (
        N1,
        "snr_anchor",
        "direct_snr+traceroute_copy",
    )
    assert [(s["nodenum"], s["copies"], s["evidence"]) for s in f0["split_nodes"]] == [
        (N2, 4, "traceroute_copy"),
        (N1, 91, "direct_snr"),
    ]
    relay = [
        (k["src"], k["samples"], k["method"]) for k in links["links"] if k.get("relay_byte") == 0xF0
    ]
    assert relay == [(N1, 91, "snr_anchor"), (N2, 4, "snr_nearest")]
    nb = {k["source"]: k for k in topo["links"] if k["kind"] == "neighbour"}
    assert (nb["!0e807cf0"]["frames"], nb["!0e807cf0"]["direct_frames"]) == (94, 3)
    assert (nb["!e66788f0"]["frames"], nb["!e66788f0"]["snr"]["mean"]) == (4, -19.38)
    assert "relay:0xf0" not in {n["id"] for n in topo["nodes"]}
    assert [(r["resolved"], r["method"]) for r in (reply, near, main)] == [
        (N2, "traceroute_copy"),
        (N2, "snr_nearest"),
        (N1, "snr_anchor"),
    ]


def test_a_relay_whose_own_packets_come_via_another_is_still_a_neighbour(tmp_path) -> None:
    """Guards neighbours by transmission, the field case: 88f0's only packet of its own reached
    us through d8ac (1 hop, so NodeDB says 1 hop away), yet we decoded 4 copies 88f0 relayed
    (its traceroute copy and the 3 nearest its SNR). nodes, topology and link quality call it
    a neighbour, and origin_hops still says its own packet took 1 hop."""
    with meshmap.open_db(_anchor_f0_db(tmp_path / "f0.db", n2_origin_via_n1=True)) as db:
        nodes = _by(db.nodes()["nodes"], "nodenum")
        topo = _by(db.topology()["nodes"], "id")
        quality = _by(db.link_quality()["links"], "id")
    n2, n1 = nodes[N2], nodes[N1]
    assert (n2["neighbour"], n2["frames_originated"], n2["origin_hops"]) == (True, 1, [1])
    assert (n2["transmitted"], n2["relayed_copies"]) == (
        {"snr_nearest": 3, "traceroute_copy": 1},
        4,
    )
    assert n2["direct"]["count"] == 0
    assert (n1["transmitted"], n1["origin_hops"]) == ({"direct": 3, "snr_anchor": 92}, [0])
    assert (topo["!e66788f0"]["kind"], topo["!e66788f0"]["origin_hops"]) == ("neighbour", [1])
    assert topo["!0e807cf0"]["origin_hops"] == [0]
    q = quality["!e66788f0"]
    assert (q["kind"], q["relayed_frames"], q["origin_hops"]) == ("neighbour", 4, [1])
    assert nodes[BASE]["neighbour"] is False and nodes[BASE]["origin_hops"] == [1]


def test_own_snr_5_db_off_the_main_cluster_does_not_anchor_it(tmp_path) -> None:
    """Guards the anchor's 3 dB tolerance: d8ac heard direct at +1.375, 5 dB below the +6.375
    main cluster, and 88f0 heard direct at -20.0 (its reply copy names no relay): nothing
    anchors the main cluster, whose 91 copies stay relay:0xf0; the copies near -20 still go to
    88f0, the nearest."""
    path = _anchor_f0_db(
        tmp_path / "f0.db", n1_direct_snr=1.375, n2_traced=False, n2_direct_snr=-20.0
    )
    with meshmap.open_db(path) as db:
        f0 = _by(db.relays()["relays"], "relay_byte")[0xF0]
        links = db.links()
    assert (f0["anchor"], f0["resolved"], f0["method"], f0["split"]) == (
        None,
        None,
        "ambiguous",
        None,
    )
    relay = [(k["src"], k["samples"]) for k in links["links"] if k.get("relay_byte") == 0xF0]
    assert relay == [(None, 91), (N2, 4)]


@pytest.mark.parametrize(
    ("n1_direct_snr", "third_direct_snr", "named"),
    [(-9.75, None, 4), (-10.25, None, 0), (-9.75, -15.0, 0)],
)
def test_copies_go_to_the_nearest_own_snr_only_when_own_snrs_are_10_db_apart(
    tmp_path, n1_direct_snr, third_direct_snr, named
) -> None:
    """Guards SEPARATED_EVIDENCE_DB: with d8ac heard direct at -9.75 and 88f0 at -20.0 (10.25 dB
    apart) the 4 copies near -20 go to 88f0; with d8ac at -10.25 (9.75 dB apart) the own SNRs
    are too close to tell copies apart and none is named. A third 0xf0 node heard at -15, 5 dB
    from each, leaves two own SNRs closer than 10 dB: none is named. None anchors the main
    cluster."""
    path = _anchor_f0_db(
        tmp_path / "f0.db",
        n1_direct_snr=n1_direct_snr,
        n2_traced=False,
        n2_direct_snr=-20.0,
        third_direct_snr=third_direct_snr,
    )
    with meshmap.open_db(path) as db:
        f0 = _by(db.relays()["relays"], "relay_byte")[0xF0]
        links = db.links()
    assert (f0["anchor"], f0["resolved"]) == (None, None)
    assert (f0["nearest_evidence"] is not None) is bool(named)
    by_src = {k["src"]: k["samples"] for k in links["links"] if k.get("relay_byte") == 0xF0}
    assert by_src.get(N2, 0) == named
    assert by_src[None] == 95 - named


@pytest.mark.parametrize(
    ("proof", "third", "n2_direct_snr", "resolved", "method"),
    [
        (False, False, None, None, "ambiguous"),
        (True, True, None, None, "ambiguous"),
        (True, False, 6.5, N2, "snr_anchor"),
    ],
)
def test_elimination_needs_a_proof_two_candidates_and_one_anchored_cluster(
    tmp_path, proof, third, n2_direct_snr, resolved, method
) -> None:
    """Guards the elimination split's conditions: without a repeat in one packet or with a
    third candidate ending in 0xf0 the byte stays ambiguous; when 88f0's own SNRs match both
    clusters (its traceroute copy -20.0, its direct frames +6.5) it anchors the main cluster
    but nothing is left to eliminate. Either way the byte is not split."""
    db_path = _field_f0_db(
        tmp_path / "f0.db",
        proof=proof,
        third=third,
        n1_direct_snr=None,
        n1_tr_snr=0.0,
        n2_direct_snr=n2_direct_snr,
    )
    with meshmap.open_db(db_path) as db:
        r = db.relays()
        topo = db.topology()
    f0 = _by(r["relays"], "relay_byte")[0xF0]
    assert f0["collision_proven"] is proof
    assert len(f0["candidates"]) == (3 if third else 2)
    assert (f0["resolved"], f0["method"], f0["split"], f0["split_nodes"]) == (
        resolved,
        method,
        None,
        None,
    )
    assert ("relay:0xf0" in {n["id"] for n in topo["nodes"]}) is (resolved is None)
    assert not any("split by elimination" in n for n in r["notes"])


@pytest.mark.parametrize(
    ("n1_nodedb", "n2_nodedb", "split"),
    [((0, 6.25), (0, 0.0), True), ((0, 0.0), (0, 6.5), False), ((0, 0.0), (1, 6.5), True)],
)
def test_nodedb_snr_only_breaks_a_tie_and_only_0_hops_away(
    tmp_path, n1_nodedb, n2_nodedb, split
) -> None:
    """Guards the NodeDB tiebreak: d8ac and 88f0 are both heard direct at +6.5, equally close
    to the +6.4 cluster, and only 88f0's traceroute copy matches the -19.5 cluster. A 0-hop
    NodeDB snr nearer +6.4 breaks the tie for the anchor: d8ac's splits the byte, 88f0's leaves
    both clusters to 88f0 and so no split. A 1-hop NodeDB snr is the last relay's and breaks
    nothing."""
    path = _field_f0_db(
        tmp_path / "f0.db",
        proof=False,
        n1_direct_snr=6.5,
        n1_tr_snr=None,
        n2_direct_snr=6.5,
        n1_nodedb=n1_nodedb,
        n2_nodedb=n2_nodedb,
    )
    with meshmap.open_db(path) as db:
        f0 = _by(db.relays()["relays"], "relay_byte")[0xF0]
    if split:
        assert [(s["nodenum"], s["evidence"]) for s in f0["split_nodes"]] == [
            (N2, "traceroute_copy"),
            (N1, "direct_snr"),
        ]
        assert (f0["resolved"], f0["method"]) == (N1, "snr_anchor")
    else:
        assert (f0["split_nodes"], f0["resolved"], f0["method"]) == (None, N2, "traceroute")


def test_our_own_nodedb_row_names_us_and_is_never_a_candidate(pi_db) -> None:
    with meshmap.open_db(pi_db) as db:
        topo = db.topology()
        relays = db.relays()["relays"]
        nodes = db.nodes()["nodes"]
    me = _by(topo["nodes"], "id")["!cd9e2dda"]
    assert (me["kind"], me["long_name"], me["short_name"]) == ("self", "Our Pi", "OUR")
    # Our row says 0 hops away over RF, which would make us the nodedb_direct answer for 0xda.
    da = _by(relays, "relay_byte")[0xDA]
    assert (da["resolved"], da["method"], da["our_byte"]) == (None, "no_candidate", True)
    assert all(c["nodenum"] != US for r in relays for c in r["candidates"])
    assert US not in {n["nodenum"] for n in nodes}
    assert sum(1 for n in topo["nodes"] if n["self"]) == 1


@pytest.mark.parametrize("unstamped", [None, 0])
def test_nodedb_last_heard_null_or_zero_reads_as_unknown_not_1970(tmp_path, unstamped) -> None:
    # meshtasticd writes NULL when NodeDB never stamped the node; 0 means the same.
    path = _build(
        tmp_path / "unstamped.db",
        nodedb=[
            (A, "Office-ish", "OFC", 9, ROLE_CLIENT, 0, 1, -17.5, unstamped),
            (R1, None, None, 9, ROLE_ROUTER, 1, 1, None, T0 // 1000 + 5),
        ],
    )
    with meshmap.open_db(path) as db:
        nodes = _by(db.nodes()["nodes"], "nodenum")
        topo = _by(db.topology()["nodes"], "id")
    assert nodes[A]["nodedb_last_heard_ms"] is None
    assert nodes[A]["short_name"] == "OFC"
    assert topo["!11110001"]["nodedb_last_heard_ms"] is None
    assert topo["!222200a1"]["nodedb_last_heard_ms"] == (T0 // 1000 + 5) * 1000


def test_empty_session_and_nodedb_tables_read_as_empty(tmp_path) -> None:
    path = _build(tmp_path / "bare.db", session=False, frames=[], nodes=[], hops=[], reports=[])
    with meshmap.open_db(path) as db:
        s = db.summary()
        r = db.relays()
    assert s["tables"] == dict.fromkeys(meshmap.TABLES, 0)
    assert (s["sessions"], r["relays"]) == ([], [])


def _to_v2(path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript((SCHEMA_DIR / "migration_v2.sql").read_text())
    conn.execute("PRAGMA user_version=2")
    conn.commit()
    conn.close()


def _to_v3(path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript((SCHEMA_DIR / "migration_v3.sql").read_text())
    conn.execute("PRAGMA user_version=3")
    conn.commit()
    conn.close()


def test_schema_v3_opens_and_merges_noise_with_older_files(nodedb_db, tmp_path) -> None:
    """Guards schema v3 (RSSI samples and the noise table): a current meshtasticd migrates its
    file to v3, so a reader stuck at v2 would refuse it. A merge with v1 and v2 files reads as
    v3 and keeps the v3 file's noise rows, once each, rather than an empty noise table."""
    v1, v2 = tmp_path / "v1.db", tmp_path / "v2.db"
    v1.write_bytes(nodedb_db.read_bytes())
    _to_v2(nodedb_db)
    v2.write_bytes(nodedb_db.read_bytes())
    _to_v3(nodedb_db)
    conn = sqlite3.connect(nodedb_db)
    conn.execute("INSERT INTO noise VALUES (?, 5, -120, -115.5, -110)", (T0,))
    conn.commit()
    conn.close()
    again = tmp_path / "v3b.db"
    again.write_bytes(nodedb_db.read_bytes())
    with meshmap.open_db(nodedb_db) as db:
        assert (db.version, db.has_fei, db.has_rssi_samples, db.has_noise) == (3, True, True, True)
    with meshmap.open_db(v2) as db:
        assert (db.version, db.has_rssi_samples, db.has_noise) == (2, False, False)
    with meshmap.open_merged([v1, v2, nodedb_db, again]) as db:
        assert (db.version, db.has_rssi_samples, db.has_noise) == (3, True, True)
        assert db.conn.execute("SELECT count(*) FROM noise").fetchone()[0] == 1


def test_schema_v2_opens_and_merges_with_v1(nodedb_db, tmp_path) -> None:
    """Guards schema v2 (fei_hz): meshtasticd migrates its file in place, so a reader that
    still demanded v1 would refuse every database from a current build. v1 files keep
    opening, and a merge of both reads as v2 with fei_hz NULL for the v1 rows."""
    v1 = tmp_path / "v1.db"
    v1.write_bytes(nodedb_db.read_bytes())
    _to_v2(nodedb_db)
    with meshmap.open_db(nodedb_db) as db:
        assert (db.version, db.has_fei) == (2, True)
        assert db.summary()["tables"]["nodedb"] == len(NODEDB)
    with meshmap.open_db(v1) as db:
        assert (db.version, db.has_fei) == (1, False)
    with meshmap.open_merged([v1, nodedb_db]) as db:
        assert (db.version, db.has_fei) == (2, True)


@pytest.mark.parametrize(
    ("version", "columns"),
    [(2, ()), (3, ()), (3, ("fei_hz",)), (3, ("rssi_n",)), (4, ("fei_hz", "rssi_n"))],
)
def test_pre_release_versions_are_refused(nodedb_db, version, columns) -> None:
    """Guards against misreading a pre-release file: a MeshMap build before the schema was
    collapsed to v1 wrote v2 and v3 with other columns, so v2 opens only with fei_hz, v3 only
    with fei_hz and rssi_n, and anything newer than v3 is refused."""
    conn = sqlite3.connect(nodedb_db)
    for column in columns:
        conn.execute(f"ALTER TABLE rx_frame ADD COLUMN {column}")
    conn.execute(f"PRAGMA user_version={version}")
    conn.close()
    with pytest.raises(meshmap.MeshMapError, match=f"schema v{version}.*pre-release"):
        meshmap.open_db(nodedb_db)


def test_user_version_0_is_not_a_meshmap_database(nodedb_db) -> None:
    conn = sqlite3.connect(nodedb_db)
    conn.execute("PRAGMA user_version=0")
    conn.close()
    with pytest.raises(meshmap.MeshMapError, match="not a meshmap database"):
        meshmap.open_db(nodedb_db)


def test_doctor_reports_the_schema_and_says_how_to_recollect_a_pre_release_db(
    nodedb_db, monkeypatch
) -> None:
    from meshtastic_mcp import doctor

    monkeypatch.setenv(meshmap.DB_ENV, str(nodedb_db))
    ok = doctor._meshmap_check()
    assert (ok.status, ok.detail) == (doctor.STATUS_OK, f"{nodedb_db} (schema v1)")
    conn = sqlite3.connect(nodedb_db)
    conn.execute("PRAGMA user_version=3")
    conn.close()
    refused = doctor._meshmap_check()
    assert refused.status == doctor.STATUS_DEGRADED
    assert "schema v3" in refused.detail
    assert "move it aside" in refused.fix


# ---------- topology ------------------------------------------------------------


# ---------- reach ---------------------------------------------------------------
#
# Senders heard directly at known distances north of us (US at L, L, full precision): NEAR
# 5 km, EDGE 9.9 km at 16 bits (+-515 m, so its band edge is uncertain), MID 25 km, FAR 60 km
# (from a position packet; NodeDB has it next to us), NOPOS with no position. T0 is 22:15 UTC.
# Hour 22: one direct frame from each. Hour 1: two from FAR. Left out: FAR's packet relayed by
# MID, a via-MQTT copy from NEAR, and our own frame.

NEAR, EDGE, MID, FAR, NOPOS = 0x0C0C0001, 0x0C0C0002, 0x0C0C0003, 0x0C0C0004, 0x0C0C0005


def _north(km: float) -> int:
    return round(km * 1000 / meshmap.METRES_PER_DEGREE * 1e7)


def _reach_db(path: Path, ours: bool = True) -> Path:
    def direct(dt, sender, pid, *mqtt):
        return (dt, sender, 0xFFFFFFFF, pid, 3, 3, sender & 0xFF, 5.0, -90, 40, 1, 1, *mqtt)

    h1 = 3 * 3_600_000  # 01:15 UTC
    frames = [
        direct(0, NEAR, 1),
        direct(1000, EDGE, 2),
        direct(2000, MID, 3),
        direct(3000, FAR, 4),
        direct(4000, NOPOS, 5),
        direct(h1, FAR, 6),
        direct(h1 + 1000, FAR, 7),
        (5000, FAR, 0xFFFFFFFF, 8, 3, 2, MID & 0xFF, 1.0, -100, 40, 1, 1),
        direct(6000, NEAR, 9, 1),
        direct(7000, US, 10),
    ]
    nums = (US, NEAR, EDGE, MID, FAR, NOPOS)
    stored = {
        NEAR: (L + _north(5), L, 0, T0 // 1000, 2, None),
        EDGE: (L + _north(9.9), L, 0, T0 // 1000, 2, 16),
        MID: (L + _north(25), L, 0, T0 // 1000, 2, None),
        FAR: (L, L, 0, T0 // 1000, 2, None),
    }
    if ours:
        stored[US] = (L, L, 0, T0 // 1000, 1, None)
    return _build(
        path,
        frames=frames,
        nodes=[(n, ROLE_CLIENT, 9) for n in nums],
        hops=[],
        reports=[],
        nodedb=[(n, None, f"R{n & 0xF}", 9, ROLE_CLIENT, 0, 1) for n in nums],
        nodedb_positions=stored,
        positions=[(500, FAR, 77, L + _north(60), L, None, 2, None)],
    )


def _cells(r: dict, hour: int) -> list[tuple[int, int]]:
    h = r["hours"][hour]
    return [(c["senders"], c["frames"]) for c in [*h["bands"], h["unplaced"]]]


def test_reach_counts_senders_heard_directly_by_hour_and_distance_band(tmp_path) -> None:
    """Guards meshmap reach: each sender heard directly falls in the band of its distance from
    us (FAR by its position packet, not NodeDB's), per local hour; NOPOS has no position and is
    unplaced. Distinct senders and frames are counted apart (FAR: one sender, two frames at
    01). Relayed and via-MQTT copies and our own frames are left out. EDGE's 9.9 km +- 515 m
    crosses the 10 km edge."""
    with meshmap.open_db(_reach_db(tmp_path / "r.db")) as db:
        r = db.reach(tz_offset_min=0, mode="direct")
    assert [b["label"] for b in r["bands"]] == ["<10 km", "10-40 km", ">=40 km"]
    assert [(b["min_km"], b["max_km"]) for b in r["bands"]] == [
        (None, 10.0),
        (10.0, 40.0),
        (40.0, None),
    ]
    assert _cells(r, 22) == [(2, 2), (1, 1), (1, 1), (1, 1)]
    assert _cells(r, 1) == [(0, 0), (0, 0), (1, 2), (0, 0)]
    assert sum(c[1] for h in range(24) for c in _cells(r, h)) == 7
    assert (r["senders_total"], r["unplaced_senders"], r["our_position_known"]) == (5, 1, True)
    senders = {e["nodenum"]: e for e in r["senders"]}
    assert [e["nodenum"] for e in r["senders"]] == [FAR, MID, EDGE, NEAR, NOPOS]
    assert senders[FAR]["distance_m"] == pytest.approx(60_000, abs=1)
    assert (senders[FAR]["band"], senders[FAR]["frames"]) == (">=40 km", 3)
    assert (senders[EDGE]["band"], senders[EDGE]["band_uncertain"]) == ("<10 km", True)
    assert (senders[NEAR]["band_uncertain"], senders[NEAR]["frames"]) == (False, 1)
    assert (senders[NOPOS]["band"], senders[NOPOS]["distance_m"]) == (None, None)
    assert not any(k in e for e in r["senders"] for k in ("latitude", "longitude", "position"))


def test_reach_hours_follow_the_offset_and_bands_the_edges(tmp_path) -> None:
    """Guards the parameters: at UTC+2 hour 22's frames fall in hour 0 and hour 1's in hour 3;
    edges [20] give two bands, with MID (25 km) now beside FAR. Without our own position every
    sender is unplaced, and the notes say why."""
    db = _reach_db(tmp_path / "r.db")
    with meshmap.open_db(db) as m:
        shifted = m.reach(tz_offset_min=120, mode="direct")
        two = m.reach(bands_km=[20], tz_offset_min=0, mode="direct")
    assert _cells(shifted, 0) == [(2, 2), (1, 1), (1, 1), (1, 1)]
    assert _cells(shifted, 3) == [(0, 0), (0, 0), (1, 2), (0, 0)]
    assert _cells(shifted, 22) == [(0, 0)] * 4
    assert [b["label"] for b in two["bands"]] == ["<20 km", ">=20 km"]
    assert _cells(two, 22) == [(2, 2), (2, 2), (1, 1)]
    with meshmap.open_db(_reach_db(tmp_path / "n.db", ours=False)) as m:
        lost = m.reach(tz_offset_min=0, mode="direct")
    assert (lost["our_position_known"], lost["unplaced_senders"]) == (False, 5)
    assert "our node has no NodeDB position, so every sender is unplaced" in lost["notes"]


@pytest.mark.parametrize(
    ("kw", "message"),
    [
        ({"bands_km": []}, "bands needs 1 to 7 positive edges"),
        ({"bands": [0, 10]}, "bands needs 1 to 7 positive edges"),
        ({"bands_km": list(range(1, 9))}, "bands needs 1 to 7 positive edges"),
        ({"bands": [40, 10]}, "bands must increase"),
        ({"bands_km": [10, 10]}, "bands must increase"),
        ({"tz_offset_min": 841}, "tz_offset_min must be between -720 and 840"),
        ({"tz_offset_min": -721}, "tz_offset_min must be between -720 and 840"),
    ],
)
def test_reach_refuses_bad_bands_and_offsets(tmp_path, kw, message) -> None:
    with (
        meshmap.open_db(_reach_db(tmp_path / "r.db")) as m,
        pytest.raises(meshmap.MeshMapError, match=message),
    ):
        m.reach(**kw)


def test_reach_accepts_the_widest_offsets_and_seven_edges(tmp_path) -> None:
    """Guards the limits from the inside: offsets -720 and 840 and seven band edges pass."""
    with meshmap.open_db(_reach_db(tmp_path / "r.db")) as m:
        assert len(m.reach(tz_offset_min=-720)["hours"]) == 24
        assert len(m.reach(tz_offset_min=840)["hours"]) == 24
        assert len(m.reach(bands_km=list(range(1, 8)))["bands"]) == 8


def test_reach_tool_result_satisfies_its_schema(server, tmp_path) -> None:
    """Guards meshmap_reach's outputSchema with placed, uncertain and unplaced senders."""
    db = _reach_db(tmp_path / "r.db")
    result = _call(server, "meshmap_reach", {"db": str(db), "bands_km": [5, 50]})
    assert result.is_error is False, result.content
    assert result.structured_content["senders_total"] == 5
    miles = _call(server, "meshmap_reach", {"db": str(db), "mode": "direct", "units": "mi"})
    assert miles.is_error is False, miles.content
    r = miles.structured_content
    assert (r["mode"], r["units"], r["bands"][0]["label"]) == ("direct", "mi", "<6 mi")


def test_tools_pass_precise_distances_through(server, tmp_path) -> None:
    """Guards the tool parameter: meshmap_link_quality, meshmap_topology and meshmap_reach
    round distances by default and give them in full with precise_distances, and the result
    says which."""
    db = str(_pos_db(tmp_path / "pos.db"))
    for name, rows, key in (
        ("meshmap_link_quality", "links", "id"),
        ("meshmap_topology", "links", "source"),
    ):
        for precise, metres in ((False, 2000.0), (True, 2223.9)):
            result = _call(server, name, {"db": db, "precise_distances": precise})
            r = result.structured_content
            assert (result.is_error, r["precise_distances"]) == (False, precise)
            r1 = next(k for k in r[rows] if k[key] == "!222200a1" and k.get("kind") != "path")
            assert r1["distance_m"] == metres, (name, precise)
    reach = str(_reach_db(tmp_path / "r.db"))
    for precise, km in ((False, 60.0), (True, 60.0)):
        r = _call(
            server, "meshmap_reach", {"db": reach, "mode": "direct", "precise_distances": precise}
        ).structured_content
        far = {e["nodenum"]: e for e in r["senders"]}[FAR]
        assert (r["precise_distances"], far["distance"]) == (precise, km)
        assert far["distance_uncertainty"] == (0.0 if precise else 0.5)


def _later_reach_db(path: Path) -> Path:
    """A second capture of the _reach_db node: NEAR's packet 1 heard twice, a second before
    _reach_db's one copy; FAR's packet 4 again, half a second after _reach_db's; a new packet
    50 from MID. Our NodeDB row is newer here and puts us 1 km north."""

    def direct(dt, sender, pid):
        return (dt, sender, 0xFFFFFFFF, pid, 3, 3, sender & 0xFF, 5.0, -90, 40, 1, 1)

    db = _build(
        path,
        frames=[
            direct(-1000, NEAR, 1),
            direct(-900, NEAR, 1),
            direct(3500, FAR, 4),
            direct(8000, MID, 50),
        ],
        nodes=[(n, ROLE_CLIENT, 9) for n in (US, NEAR, MID, FAR)],
        hops=[],
        reports=[],
        nodedb=[(n, None, f"R{n & 0xF}", 9, ROLE_CLIENT, 0, 1) for n in (US, NEAR, MID, FAR)],
        nodedb_positions={
            US: (L + _north(1), L, 0, T0 // 1000, 1, None),
            NEAR: (L + _north(5), L, 0, T0 // 1000, 2, None),
            MID: (L + _north(25), L, 0, T0 // 1000, 2, None),
            FAR: (L, L, 0, T0 // 1000, 2, None),
        },
    )
    conn = sqlite3.connect(db)
    conn.execute("UPDATE nodedb SET updated_at = ? WHERE nodenum = ?", (T0 + 60_000, US))
    conn.commit()
    conn.close()
    return db


def test_reach_reads_several_databases_counting_each_packet_once(tmp_path) -> None:
    """Guards reach over several databases: NEAR's packet 1, in both, counts once, with the
    two copies of the database that heard it first (frames 2, not 1 or 3); FAR's packet 4
    keeps _reach_db's one copy (FAR frames 3, not 4); MID's new packet 50 adds one. Our
    position is the newest NodeDB row's, 1 km north, so NEAR is 4 km away, not 5. `dbs`
    lists each database with its frames and span."""
    a = _reach_db(tmp_path / "a.db")
    b = _later_reach_db(tmp_path / "b.db")
    with meshmap.open_db(a) as m:
        alone = m.reach(tz_offset_min=0, mode="direct", precise_distances=True)
    r = meshmap.run_merged(
        lambda m: m.reach(tz_offset_min=0, mode="direct", precise_distances=True), [a, b]
    )
    assert (alone["packets_total"], r["packets_total"]) == (7, 8)
    senders = {e["nodenum"]: e for e in r["senders"]}
    assert (senders[NEAR]["packets"], senders[NEAR]["frames"]) == (1, 2)
    assert (senders[FAR]["packets"], senders[FAR]["frames"]) == (3, 3)
    assert (senders[MID]["packets"], senders[MID]["frames"]) == (2, 2)
    assert senders[NEAR]["distance_m"] == pytest.approx(4000, abs=1)
    assert {e["nodenum"]: e for e in alone["senders"]}[NEAR]["distance_m"] == pytest.approx(
        5000, abs=1
    )
    assert r["dbs"] == [
        {
            "db": str(a),
            "frames": 10,
            "first_ms": T0,
            "last_ms": T0 + 3 * 3_600_000 + 1000,
            "first_iso": meshmap.iso_ms(T0),
            "last_iso": meshmap.iso_ms(T0 + 3 * 3_600_000 + 1000),
        },
        {
            "db": str(b),
            "frames": 4,
            "first_ms": T0 - 1000,
            "last_ms": T0 + 8000,
            "first_iso": meshmap.iso_ms(T0 - 1000),
            "last_iso": meshmap.iso_ms(T0 + 8000),
        },
    ]
    assert r["db"] == f"{a} + {b}"
    assert alone["dbs"] == r["dbs"][:1]


def test_a_directory_means_every_meshmap_database_in_it(tmp_path) -> None:
    """Guards the directory form: every meshmap*.db in it, sorted, others ignored; an empty
    one is refused by name; a path given twice is read once."""
    d = tmp_path / "caps"
    d.mkdir()
    a = _reach_db(d / "meshmap-1.db")
    b = _later_reach_db(d / "meshmap-2.db")
    _reach_db(d / "other.db")
    assert meshmap.resolve_dbs(d) == [a.resolve(), b.resolve()]
    assert meshmap.resolve_dbs([str(a), a]) == [a.resolve()]
    r = meshmap.run_merged(lambda m: m.reach(mode="direct"), str(d))
    assert (r["packets_total"], len(r["dbs"])) == (8, 2)
    (tmp_path / "empty").mkdir()
    with pytest.raises(meshmap.MeshMapError, match=r"no meshmap\*\.db in .*empty"):
        meshmap.resolve_dbs(tmp_path / "empty")


def test_a_merge_keeps_columns_an_older_database_lacks(tmp_path) -> None:
    """Guards the merged columns: a database written before NodeDB positions were recorded
    (no nodedb.precision_bits) read first, with a newer one, still places senders by the
    newer one's NodeDB positions; the older one's rows read those columns as NULL."""
    old = _reach_db(tmp_path / "a.db")
    conn = sqlite3.connect(old)
    conn.execute("ALTER TABLE nodedb DROP COLUMN precision_bits")
    conn.commit()
    conn.close()
    with meshmap.open_db(old) as m:
        assert m.reach(mode="direct")["unplaced_senders"] == 5
    r = meshmap.run_merged(
        lambda m: m.reach(mode="direct", precise_distances=True),
        [old, _later_reach_db(tmp_path / "b.db")],
    )
    near = {e["nodenum"]: e for e in r["senders"]}[NEAR]
    assert (near["band"], near["distance_m"]) == ("<10 km", pytest.approx(4000, abs=1))


def test_reach_tool_and_cli_take_several_databases(server, tmp_path, capsys) -> None:
    """Guards the interfaces: meshmap_reach takes a list as db and `meshmap reach` a repeated
    --db, and the CLI names each database read with its span."""
    from meshtastic_mcp import __main__ as cli

    a, b = str(_reach_db(tmp_path / "a.db")), str(_later_reach_db(tmp_path / "b.db"))
    result = _call(server, "meshmap_reach", {"db": [a, b], "mode": "direct"})
    assert result.is_error is False, result.content
    assert result.structured_content["packets_total"] == 8
    assert [d["db"] for d in result.structured_content["dbs"]] == [a, b]
    with pytest.raises(SystemExit) as exit_:
        cli.main(["meshmap", "reach", "--db", a, "--db", b, "--direct", "--tz-offset-min", "0"])
    assert exit_.value.code == 0
    out = capsys.readouterr().out
    first, last = meshmap.iso_ms(T0 - 1000), meshmap.iso_ms(T0 + 8000)
    assert f"  db {b}: 4 frames, {first} to {last}\n" in out
    assert f"  db {a}: 10 frames, " in out
    assert "  senders 5  packets 8  unplaced 1" in out


def test_cli_prints_reach_without_coordinates(tmp_path, capsys) -> None:
    """Guards `meshmap reach`: a row per hour with traffic (senders/frames per band, then
    unplaced) and a line per sender with its distance rounded to 0.5 km, at least +-0.5 (R2's
    9.9 km +-0.515 reads 10 km +-1), or with --precise to its uncertainty; --bands-km sets the
    bands."""
    from meshtastic_mcp import __main__ as cli

    db = _reach_db(tmp_path / "r.db")
    with pytest.raises(SystemExit) as exit_:
        cli.main(
            [
                "meshmap",
                "reach",
                "--db",
                str(db),
                "--direct",
                "--tz-offset-min",
                "0",
                "--bands-km",
                "10,30",
            ]
        )
    assert exit_.value.code == 0
    out = capsys.readouterr().out
    assert "  senders 5  packets 7  unplaced 1  hours: UTC+0h" in out
    assert "  hour        <10 km    10-30 km     >=30 km    unplaced   senders/frames" in out
    assert "  22             2/2         1/1         1/1         1/1" in out
    assert "  01             0/0         0/0         1/2         0/0" in out
    assert "  00 " not in out
    assert "  !0c0c0002    R2     10 km ±1             <10 km     frames 1  (near an edge)" in out
    assert "  !0c0c0001    R1     5.0 km ±0.5          <10 km     frames 1" in out
    assert "  !0c0c0005    R5     -" in out
    assert "0.5096" not in out and "500000" not in out
    with pytest.raises(SystemExit):
        cli.main(["meshmap", "reach", "--db", str(db), "--direct", "--precise"])
    out = capsys.readouterr().out
    assert "  !0c0c0002    R2     9.9 km ±0.5          <10 km     frames 1  (near an edge)" in out
    assert "  !0c0c0001    R1     5.00 km " in out
    with pytest.raises(SystemExit):
        cli.main(
            [
                "meshmap",
                "reach",
                "--db",
                str(db),
                "--direct",
                "--tz-offset-min",
                "0",
                "--bands",
                "20",
            ]
        )
    out = capsys.readouterr().out
    assert "  hour        <20 km     >=20 km    unplaced   senders/frames" in out


# Origins far north of us heard only through the mesh (all at full precision; T0 is 22:15 UTC):
# ON1 62 km, ON2 70 km, ON3 85 km. At night (hours 22, 00 and 03 UTC) each packet arrives via
# two or three hops, ON1's 0x100 twice (2 hops at 22:59, then 3 hops at 23:01) and ON3's 0x102
# also in a malformed copy (hop limit above hop start). By day (12 UTC)
# only ON1's 0x110 gets through, via 2 hops; ON2's 0x111 arrives only via MQTT and is left out.
# NEAR (5 km) is heard directly every hour, packets 0x200 on.

ON1, ON2, ON3 = 0x0D0D0001, 0x0D0D0002, 0x0D0D0003


def _night_db(path: Path) -> Path:
    def copy(dt, sender, pid, hops, *mqtt):
        return (dt, sender, 0xFFFFFFFF, pid, 3, 3 - hops, 0x99, -10.0, -110, 40, 1, 1, *mqtt)

    h = 3_600_000
    frames = [
        copy(44 * 60_000, ON1, 0x100, 2),
        copy(46 * 60_000, ON1, 0x100, 3),
        copy(1000, ON2, 0x101, 3),
        copy(2000, ON3, 0x102, 2),
        copy(2500, ON3, 0x102, -1),
        copy(2 * h, ON1, 0x103, 2),
        copy(2 * h + 1000, ON2, 0x104, 3),
        copy(5 * h, ON3, 0x105, 3),
        copy(5 * h + 1000, ON1, 0x106, 2),
        copy(14 * h, ON1, 0x110, 2),
        copy(14 * h + 1000, ON2, 0x111, 1, 1),
    ]
    frames += [copy(k * h + 5000, NEAR, 0x200 + k, 0) for k in (0, 2, 5, 14)]
    nums = (US, NEAR, ON1, ON2, ON3)
    stored = {
        US: (L, L, 0, T0 // 1000, 1, None),
        NEAR: (L + _north(5), L, 0, T0 // 1000, 2, None),
        ON1: (L + _north(62), L, 0, T0 // 1000, 2, None),
        ON2: (L + _north(70), L, 0, T0 // 1000, 2, None),
        ON3: (L + _north(85), L, 0, T0 // 1000, 2, None),
    }
    return _build(
        path,
        frames=frames,
        nodes=[(n, ROLE_CLIENT, 9) for n in nums],
        hops=[],
        reports=[],
        nodedb=[(n, None, f"N{n & 0xF}", 9, ROLE_CLIENT, 0, 1) for n in nums],
        nodedb_positions=stored,
    )


def _origin_cells(r: dict, hour: int) -> list[tuple]:
    h = r["hours"][hour]
    return [
        (c["senders"], c["packets"], c["frames"], c["hops_min"], c["hops_median"])
        for c in [*h["bands"], h["unplaced"]]
    ]


def test_origin_reach_shows_far_origins_arriving_at_night(tmp_path) -> None:
    """Pins the field pattern: origins 60 km and more away reach us only over 2-3 hops, most
    nights and rarely by day. Origin mode counts each packet once at its first copy's hour
    with the fewest hops any copy took (ON1's 0x100: 2 hops at 22:59, then 3 at 23:01; a
    malformed copy's negative count is ignored), leaves out the via-MQTT packet, and shows the
    >=40 km band full at night; direct mode has nothing there."""
    with meshmap.open_db(_night_db(tmp_path / "n.db")) as db:
        origin = db.reach(tz_offset_min=0)
        direct = db.reach(tz_offset_min=0, mode="direct")
    assert origin["mode"] == "origin" and direct["mode"] == "direct"
    assert origin["mode_label"].startswith("origin reach: packets that reached us via the mesh")
    assert direct["mode_label"].startswith("direct reach: frames heard straight from")
    near = (1, 1, 1, 0, 0)
    empty = (0, 0, 0, None, None)
    assert _origin_cells(origin, 22) == [near, empty, (3, 3, 5, 2, 2), empty]
    assert _origin_cells(origin, 23) == [empty] * 4
    assert _origin_cells(origin, 0) == [near, empty, (2, 2, 2, 2, 2.5), empty]
    assert _origin_cells(origin, 3) == [near, empty, (2, 2, 2, 2, 2.5), empty]
    assert _origin_cells(origin, 12) == [near, empty, (1, 1, 1, 2, 2), empty]
    night = sum(origin["hours"][h]["bands"][2]["packets"] for h in (22, 23, 0, 1, 2, 3))
    assert (night, origin["hours"][12]["bands"][2]["packets"]) == (7, 1)
    assert (origin["senders_total"], origin["packets_total"]) == (4, 12)
    far = {e["nodenum"]: e for e in origin["senders"]}
    assert [e["nodenum"] for e in origin["senders"]] == [ON3, ON2, ON1, NEAR]
    assert (far[ON1]["packets"], far[ON1]["frames"], far[ON1]["hops_min"]) == (4, 5, 2)
    assert (far[ON2]["packets"], far[ON2]["hops_median"]) == (2, 3)
    assert (far[ON3]["frames"], far[ON3]["hops_min"], far[ON3]["hops_median"]) == (3, 2, 2.5)
    assert not any(h["bands"][2]["packets"] for h in direct["hours"])
    assert [e["nodenum"] for e in direct["senders"]] == [NEAR]
    assert _origin_cells(direct, 22)[0] == near
    assert any("origin mode: each packet" in n for n in origin["notes"])
    assert any("direct mode: frames heard directly" in n for n in direct["notes"])


def test_reach_in_miles_converts_bands_distances_and_edges(tmp_path) -> None:
    """Guards units mi: the default bands are 6 and 25 mi, each band also given in km, and a
    sender's distance and uncertainty are converted (FAR 60 km = 37.282 mi). EDGE's 9.9 km
    +- 0.515 is 6.152 mi +- 0.32, so it sits above the 6 mi edge and crosses it. A distance
    on an edge falls in the band above. By default the distances are 0.5 mi steps instead:
    FAR 37.5 +- 0.5 mi, EDGE 6.0 +- 0.5 mi, still placed by the precise figures."""
    db = _reach_db(tmp_path / "r.db")
    with meshmap.open_db(db) as m:
        mi = m.reach(tz_offset_min=0, mode="direct", units="mi", precise_distances=True)
        at = m.reach(tz_offset_min=0, mode="direct", bands=[25], precise_distances=True)
        km = m.reach(tz_offset_min=0, mode="direct", bands_km=[25])
        coarse = m.reach(tz_offset_min=0, mode="direct", units="mi")
    assert (mi["precise_distances"], coarse["precise_distances"]) == (True, False)
    rough = {e["nodenum"]: e for e in coarse["senders"]}
    assert (rough[FAR]["distance"], rough[FAR]["distance_uncertainty"]) == (37.5, 0.5)
    assert (rough[FAR]["distance_m"], rough[FAR]["distance_uncertainty_m"]) == (60350.4, 804.7)
    assert (rough[EDGE]["distance"], rough[EDGE]["distance_uncertainty"]) == (6.0, 0.5)
    assert (rough[EDGE]["band"], rough[EDGE]["band_uncertain"]) == ("6-25 mi", True)
    assert [b["label"] for b in mi["bands"]] == ["<6 mi", "6-25 mi", ">=25 mi"]
    assert [(b["min"], b["max"], b["min_km"], b["max_km"]) for b in mi["bands"]] == [
        (None, 6.0, None, 9.656),
        (6.0, 25.0, 9.656, 40.234),
        (25.0, None, 40.234, None),
    ]
    senders = {e["nodenum"]: e for e in mi["senders"]}
    assert (senders[FAR]["distance"], senders[FAR]["band"]) == (37.282, ">=25 mi")
    assert senders[FAR]["distance_m"] == pytest.approx(60_000, abs=1)
    edge = senders[EDGE]
    assert (edge["distance"], edge["distance_uncertainty"]) == (6.152, 0.32)
    assert (edge["band"], edge["band_uncertain"]) == ("6-25 mi", True)
    assert (senders[MID]["band"], senders[NEAR]["band"]) == ("6-25 mi", "<6 mi")
    assert _cells(mi, 22) == [(1, 1), (2, 2), (1, 1), (1, 1)]
    on_edge = {e["nodenum"]: e for e in at["senders"]}[MID]
    assert (on_edge["distance_m"], on_edge["band"]) == (25_000.0, ">=25 km")
    assert km["bands"] == at["bands"]


@pytest.mark.parametrize(
    ("kw", "message"),
    [
        ({"mode": "relayed"}, "mode must be one of origin, direct"),
        ({"units": "nm"}, "units must be km or mi"),
        ({"units": "mi", "bands_km": [10]}, "bands_km gives edges in km"),
        ({"bands": [10], "bands_km": [10]}, "pass bands or bands_km, not both"),
    ],
)
def test_reach_refuses_bad_modes_and_units(tmp_path, kw, message) -> None:
    with (
        meshmap.open_db(_reach_db(tmp_path / "r.db")) as m,
        pytest.raises(meshmap.MeshMapError, match=message),
    ):
        m.reach(**kw)


def test_cli_prints_origin_reach_and_miles(tmp_path, capsys) -> None:
    """Guards `meshmap reach` in its default origin mode and --units mi: the mode is named,
    cells give origins/packets with the fewest and median hops, and distances print in miles
    rounded as in km, to 0.5 mi at least +-0.5 (N1's 5 km, 3.11 mi, reads 3.0 +-0.5)."""
    from meshtastic_mcp import __main__ as cli

    db = str(_night_db(tmp_path / "n.db"))
    with pytest.raises(SystemExit) as exit_:
        cli.main(["meshmap", "reach", "--db", db, "--tz-offset-min", "0"])
    assert exit_.value.code == 0
    out = capsys.readouterr().out
    assert "  origin reach: packets that reached us via the mesh, by their origin's distance" in out
    assert "  origins 4  packets 12  unplaced 0  hours: UTC+0h" in out
    assert (
        "  hour            <10 km        10-40 km         >=40 km        unplaced"
        "   origins/packets hops min-median" in out
    )
    assert "  22             1/1 0-0             0/0         3/3 2-2             0/0" in out
    assert "  00             1/1 0-0             0/0       2/2 2-2.5             0/0" in out
    assert (
        "  !0d0d0001    N1     62.0 km ±0.5         >=40 km    packets 4  frames 5  hops 2-2" in out
    )
    with pytest.raises(SystemExit):
        cli.main(
            ["meshmap", "reach", "--db", db, "--tz-offset-min", "0", "--direct", "--units", "mi"]
        )
    out = capsys.readouterr().out
    assert "  direct reach: frames heard straight from their sender, by its distance" in out
    assert "  senders 1  packets 4  unplaced 0  hours: UTC+0h" in out
    assert "  hour         <6 mi     6-25 mi     >=25 mi    unplaced   senders/frames" in out
    assert "  !0c0c0001    N1     3.0 mi ±0.5          <6 mi      frames 4" in out


# ---------- observed links ------------------------------------------------------
#
# Traceroutes other nodes ran, overheard. OA traceroutes OR (packet 0x600), its copies relayed
# to us by OP (relay byte 0x02, so OP is a neighbour). Every copy repeats the hops measured so
# far, and each hop's SNR is the one that node measured hearing the previous one:
# - 0x600, copy 1: route [OP +6.5]; copy 2: route [OP +6.5, OQ -2.0].
# - 0x601, OR's reply: forward route [OP +6.5, OQ -2.0, OR +1.5] (OR's own SNR hearing OQ)
#   and return route [OQ +7.25]: OR -> OQ, the opposite way to OQ -> OR.
# - 0x602, a second trip from OA: route [OP +3.0].
# - 0x701, OP's reply to our own traceroute: its forward route [OP +5.0] is OP hearing us.
# - 0x603, a request of OA's we relayed: route [US +10.0, OP +4.0].
# - 0x604: route [unknown, OQ +7.5]: a relay that did not add itself.
# OQ never transmits to us: it is known only from the routes.

OA, OP, OQ, OR = 0x0B0B0001, 0x0B0B0002, 0x0B0B0003, 0x0B0B0004


def _observed_db(path: Path) -> Path:
    def tr(dt, sender, dest, pid, hl):
        return (dt, sender, dest, pid, 3, hl, 0x02, 1.0, -100, 40, 1, 70)

    frames = [
        tr(50_000, OA, OR, 0x600, 2),
        tr(51_000, OA, OR, 0x600, 1),
        tr(52_000, OR, OA, 0x601, 1),
        tr(53_000, OA, OR, 0x602, 2),
        tr(54_000, OP, US, 0x701, 2),
        tr(55_000, OA, OR, 0x603, 1),
        tr(56_000, OA, OR, 0x604, 1),
    ]
    hops = [
        (50_000, OA, 0x600, 0, 0, OP, 26),
        (51_000, OA, 0x600, 0, 0, OP, 26),
        (51_000, OA, 0x600, 0, 1, OQ, -8),
        (52_000, OR, 0x601, 0, 0, OP, 26),
        (52_000, OR, 0x601, 0, 1, OQ, -8),
        (52_000, OR, 0x601, 0, 2, OR, 6),
        (52_000, OR, 0x601, 1, 0, OQ, 29),
        (53_000, OA, 0x602, 0, 0, OP, 12),
        (54_000, OP, 0x701, 0, 0, OP, 20),
        (55_000, OA, 0x603, 0, 0, US, 40),
        (55_000, OA, 0x603, 0, 1, OP, 16),
        (56_000, OA, 0x604, 0, 0, None, None),
        (56_000, OA, 0x604, 0, 1, OQ, 30),
    ]
    reports = [
        (50_000, OA, OR, 0x600, 0),
        (51_000, OA, OR, 0x600, 0),
        (52_000, OR, OA, 0x601, 0x600),
        (53_000, OA, OR, 0x602, 0),
        (54_000, OP, US, 0x701, 0x700),
        (55_000, OA, OR, 0x603, 0),
        (56_000, OA, OR, 0x604, 0),
    ]
    nodes = [(US, ROLE_CLIENT, 43), *((n, ROLE_CLIENT, 9) for n in (OA, OP, OQ, OR))]
    return _build(path, frames=frames, nodes=nodes, hops=hops, reports=reports)


def test_overheard_traceroutes_give_observed_links_between_other_nodes(tmp_path) -> None:
    """Guards the observed links: each pair of full node numbers in an overheard route is a
    link from the previous hop to the node that measured it. OA -> OP counts once per trip
    (6.5 dB from 0x600, which three copies repeat, and 3.0 dB from 0x602); OQ -> OR and the
    return route's OR -> OQ stay two links, each carrying the other as reverse_snr. Hops with
    our node at either end are left out (our own links are measured directly), and an unknown
    hop links to nothing on either side. OQ, known only from routes, is route_only."""
    with meshmap.open_db(_observed_db(tmp_path / "o.db")) as db:
        r = db.topology()
    ids = {n: meshmap.node_id(n) for n in (OA, OP, OQ, OR)}
    got = {(k["source"], k["target"]): k for k in r["links"] if k["kind"] == "observed"}
    assert set(got) == {
        (ids[OA], ids[OP]),
        (ids[OP], ids[OQ]),
        (ids[OQ], ids[OR]),
        (ids[OR], ids[OQ]),
    }
    oa_op = got[(ids[OA], ids[OP])]
    assert (oa_op["count"], oa_op["snr"]) == (
        2,
        {"n": 2, "mean": 4.75, "median": 4.75, "min": 3.0, "max": 6.5},
    )
    assert (oa_op["first_seen_ms"], oa_op["last_seen_ms"]) == (T0 + 50_000, T0 + 53_000)
    assert oa_op["reverse_snr"] is None
    assert got[(ids[OP], ids[OQ])]["count"] == 1  # copy 2 and the reply repeat it
    there, back = got[(ids[OQ], ids[OR])], got[(ids[OR], ids[OQ])]
    assert (there["snr"]["median"], there["reverse_snr"]["median"]) == (1.5, 7.25)
    assert (back["snr"]["median"], back["reverse_snr"]["median"]) == (7.25, 1.5)
    kinds = {n["id"]: n["kind"] for n in r["nodes"]}
    assert (kinds[ids[OQ]], kinds[ids[OP]], kinds[ids[OA]]) == ("route_only", "neighbour", "origin")
    assert r["node_counts"]["route_only"] == 1


def test_cli_prints_observed_links(tmp_path, capsys) -> None:
    """Guards `meshmap topology`: an observed link prints with its direction, count, SNR and
    the reverse direction's SNR."""
    from meshtastic_mcp import __main__ as cli

    with pytest.raises(SystemExit):
        cli.main(["meshmap", "topology", "--db", str(_observed_db(tmp_path / "o.db"))])
    out = capsys.readouterr().out
    assert "  !0b0b0003 .> !0b0b0004  observed 1  snr +1.5 dB (n=1)  reverse +7.2 dB (n=1)" in out
    assert "  !0b0b0001 .> !0b0b0002  observed 2  snr +4.8 dB (n=2)  reverse -" in out


def test_topology_places_self_neighbours_ambiguous_relays_and_origins(mm_db) -> None:
    with meshmap.open_db(mm_db) as db:
        r = db.topology()
    nodes = _by(r["nodes"], "id")
    kinds = {k: n["kind"] for k, n in nodes.items()}
    assert kinds == {
        "!cd9e2dda": "self",
        "!11110001": "neighbour",
        "!222200a1": "neighbour",
        "!333300b2": "neighbour",
        "relay:0xc3": "ambiguous_neighbour",
        "!66660066": "origin",
        "!77770077": "origin",
    }
    assert r["node_counts"] == {
        "self": 1,
        "neighbour": 3,
        "ambiguous_neighbour": 1,
        "origin": 2,
        "mqtt_only": 0,
        "route_only": 0,
    }
    assert nodes["!cd9e2dda"]["self"] is True
    assert nodes["relay:0xc3"]["candidates"] == ["!444400c3", "!555500c3"]
    assert nodes["!66660066"]["pre_2_3"] is True
    assert nodes["!222200a1"]["role_name"] == "ROUTER"

    nb = {k["source"]: k for k in r["links"] if k["kind"] == "neighbour"}
    assert set(nb) == {"!11110001", "!222200a1", "!333300b2", "relay:0xc3"}
    assert all(k["target"] == "!cd9e2dda" for k in nb.values())
    assert (nb["!11110001"]["direct_frames"], nb["!11110001"]["snr"]["mean"]) == (2, 5.5)
    r1 = nb["!222200a1"]
    assert (r1["frames"], r1["relayed_frames"], r1["self_echoes"]) == (5, 5, 1)
    assert r1["snr"]["mean"] == 3.0
    assert r1["outbound_snr"] is None

    path = {(k["source"], k["target"]): k for k in r["links"] if k["kind"] == "path"}
    assert set(path) == {
        ("!11110001", "!222200a1"),
        ("!11110001", "!333300b2"),
        ("!11110001", "relay:0xc3"),
        ("!77770077", "!222200a1"),
    }
    assert (
        path[("!11110001", "!222200a1")]["count"],
        path[("!11110001", "!222200a1")]["hops_used"],
    ) == (3, [1, 2])
    assert path[("!11110001", "relay:0xc3")]["hops_used"] == [2]


def test_neighbour_evidence_leads_with_counts_in_topology_and_link_quality(mm_db) -> None:
    """Guards the neighbour evidence: A was heard directly in 2 of its 5 own packets (100 and
    102; 101, 103 and 400 came relayed) and relayed nothing; R1 relayed 5 copies, our own echo
    among them, and sent us 2 traceroute copies (its own route hop last, as 0xa1); 0xc3 is
    unresolved between X1 and X2, so it shares the byte with both. The resolver method stays
    a detail. Topology and link-quality report the same counts."""
    with meshmap.open_db(mm_db) as db:
        topo = _by([n for n in db.topology()["nodes"] if "neighbour_evidence" in n], "id")
        quality = _by(db.link_quality()["links"], "id")
    expect = {
        "!11110001": {
            "own_packets": 5,
            "own_packets_direct": 2,
            "relayed_copies": 0,
            "traceroute_copies": 0,
            "relay_byte": 0x01,
            "shares_relay_byte_with": [],
            "relay_byte_method": "direct_sender",
            "relay_byte_resolved_id": "!11110001",
            "relay_byte_split": None,
        },
        "!222200a1": {
            "own_packets": 0,
            "own_packets_direct": 0,
            "relayed_copies": 5,
            "traceroute_copies": 2,
            "relay_byte": 0xA1,
            "shares_relay_byte_with": [],
            "relay_byte_method": "traceroute",
            "relay_byte_resolved_id": "!222200a1",
            "relay_byte_split": None,
        },
        "relay:0xc3": {
            "own_packets": 0,
            "own_packets_direct": 0,
            "relayed_copies": 1,
            "traceroute_copies": 0,
            "relay_byte": 0xC3,
            "shares_relay_byte_with": ["!444400c3", "!555500c3"],
            "relay_byte_method": "ambiguous",
            "relay_byte_resolved_id": None,
            "relay_byte_split": None,
        },
    }
    for key, evidence in expect.items():
        assert topo[key]["neighbour_evidence"] == evidence, key
        assert quality[key]["neighbour_evidence"] == evidence, key
    assert topo["!333300b2"]["neighbour_evidence"]["relayed_copies"] == 2
    assert set(topo) == set(quality) == {"!11110001", "!222200a1", "!333300b2", "relay:0xc3"}


def test_neighbour_evidence_counts_only_the_window(mm_db) -> None:
    """Guards the window: up to 15 s, A sent 4 packets (400 comes at 20 s) and R1 relayed 3
    copies and no traceroute (both came at 20-21 s); the resolver still names R1 by its
    traceroutes over the whole database."""
    with meshmap.open_db(mm_db) as db:
        topo = _by(db.topology(until=T0 + 15_000)["nodes"], "id")
        quality = _by(db.link_quality(until=T0 + 15_000)["links"], "id")
    for result in (topo, quality):
        a, r1 = result["!11110001"]["neighbour_evidence"], result["!222200a1"]["neighbour_evidence"]
        assert (a["own_packets"], a["own_packets_direct"]) == (4, 2)
        assert (r1["relayed_copies"], r1["traceroute_copies"]) == (3, 0)
        assert r1["relay_byte_method"] == "traceroute"


def test_cli_leads_neighbour_evidence_with_counts(pi_capture_db, capsys) -> None:
    """Guards the CLI wording: each neighbour's evidence line in topology and link-quality
    gives its own packets heard directly, copies relayed, traceroutes and the nodes sharing its
    relay byte, then the byte's resolver method as a detail. 88f0 is heard only through its
    share of 0xf0, split from d8ac's copies."""
    from meshtastic_mcp import __main__ as cli

    for cmd in ("topology", "link-quality"):
        with pytest.raises(SystemExit):
            cli.main(["meshmap", cmd, "--db", str(pi_capture_db)])
        out = capsys.readouterr().out
        assert (
            "    evidence: heard directly 10 of its 10 own packets / relayed 15 copies / in 1"
            " traceroute / shares relay byte 0x98 with !f696d198, !1ba22798, !ca059d98"
            "  (relay byte 0x98: traceroute -> !da621198)\n"
        ) in out
        assert (
            "    evidence: none of its own packets heard / relayed 4 copies / in 0 traceroutes /"
            " shares relay byte 0xf0 with !0e807cf0  (relay byte 0xf0: direct_sender ->"
            " !0e807cf0, split by direct_snr+elimination)\n"
        ) in out
        assert (
            "    evidence: heard directly 1 of its 2 own packets / relayed 13 copies / in 1"
            " traceroute  (relay byte 0x7e: traceroute -> !f0cfe97e)\n"
        ) in out
        assert (
            "    evidence: heard directly 1 of its 1 own packet / relayed 15 copies / in 0" in out
        )


def test_cli_names_an_unresolved_relay_bytes_candidates(mm_db, capsys) -> None:
    """Guards the ambiguous wording: relay:0xc3 has no packets of its own, so its evidence line
    gives the copies and the byte's candidates, then the method."""
    from meshtastic_mcp import __main__ as cli

    with pytest.raises(SystemExit):
        cli.main(["meshmap", "topology", "--db", str(mm_db)])
    out = capsys.readouterr().out
    assert (
        "    evidence: relayed 1 copy / 0xc3 candidates !444400c3, !555500c3"
        "  (relay byte 0xc3: ambiguous)\n"
    ) in out


def test_topology_outbound_snr_comes_from_traceroute_hops_after_us(bytes_db) -> None:
    with meshmap.open_db(bytes_db) as db:
        r = db.topology()
    link = next(k for k in r["links"] if k["kind"] == "neighbour" and k["source"] == "!123400d4")
    assert link["outbound_snr"]["mean"] == -8.0
    assert link["snr"]["mean"] == pytest.approx((-10.75 - 11.0 - 12.0 - 10.0) / 4, abs=0.01)
    assert link["self_echoes"] == 1


def test_topology_without_a_session_row_uses_a_placeholder_self_node(no_session_db) -> None:
    with meshmap.open_db(no_session_db) as db:
        r = db.topology()
    nodes = _by(r["nodes"], "id")
    assert nodes["self"]["kind"] == "self"
    assert nodes["self"]["nodenum"] is None
    assert all(k["target"] == "self" for k in r["links"] if k["kind"] == "neighbour")
    assert any("every self flag is false" in n for n in r["notes"])


# ---------- SNR and link quality: the Pi's own capture ------------------------------

# data/meshmap/pi_longfast.sql: 92 of the 214 rx_frame rows a meshtasticd Pi (our node US) heard
# on LongFast over about 4 h, with its session, route_hop and nodedb rows. Its neighbours:
# 3708 (0x08) and d8ac (0xf0) are strong, 1198 (0x98) is middling, base (0x7e) and bd54 (0x54)
# are near the floor, 88f0 shares 0xf0 with d8ac, and 0x6c carried one copy at -20.75 dB.
N1198, BASE, N3708, BD54, DARK = 0xDA621198, 0xF0CFE97E, 0x13333708, 0xF693BD54, 0x33959EC0


@pytest.fixture
def pi_capture_db(tmp_path) -> Path:
    path = tmp_path / "pi-longfast.db"
    conn = sqlite3.connect(path)
    conn.executescript((SCHEMA_DIR / "schema_v1.sql").read_text())
    conn.executescript((SCHEMA_DIR / "pi_longfast.sql").read_text())
    conn.execute("PRAGMA user_version=1")
    conn.commit()
    conn.close()
    return path


def test_noise_floor_from_weak_copies_holds_near_minus_100_dbm_every_hour(pi_capture_db) -> None:
    """Guards the noise floor: rssi - snr over copies below -3 dB reads -99 to -102 dBm in every
    UTC hour of the Pi capture, and the strong copies, whose SNR is saturated, are left out."""
    with meshmap.open_db(pi_capture_db) as db:
        r = db.noise_floor()
    assert (r["snr_below"], r["bucket_s"], r["copies"], r["strong_copies"]) == (-3.0, 3600, 52, 40)
    assert (r["noise_dbm"]["median"], r["noise_dbm"]["min"], r["noise_dbm"]["max"]) == (
        -100.0,
        -102.0,
        -97.75,
    )
    assert [b["start_iso"][11:16] for b in r["buckets"]] == [
        "21:00",
        "22:00",
        "23:00",
        "00:00",
        "01:00",
    ]
    assert all(b["start_ms"] % 3_600_000 == 0 for b in r["buckets"])
    assert all(-102 <= b["noise_dbm"]["median"] <= -99 for b in r["buckets"])
    assert sum(b["noise_dbm"]["n"] for b in r["buckets"]) == r["copies"]


def test_noise_floor_honours_the_window_the_threshold_and_the_bucket_width(pi_capture_db) -> None:
    """Guards noise_floor's since, snr_below and bucket_s: only weak copies inside the window
    count, buckets start on multiples of bucket_s, and a width outside 60-604800 s is refused."""
    with meshmap.open_db(pi_capture_db) as db:
        newest = db.newest_ms()
        r = db.noise_floor(since="-3h", snr_below=-10.0, bucket_s=1800)
        empty = db.noise_floor(snr_below=-30.0)
        with pytest.raises(meshmap.MeshMapError, match="bucket_s must be between 60 and 604800"):
            db.noise_floor(bucket_s=30)
    assert r["window_start_ms"] == newest - 3 * 3_600_000
    assert r["copies"] == 16
    assert [(b["start_iso"][11:16], b["noise_dbm"]["n"]) for b in r["buckets"]] == [
        ("22:30", 5),
        ("23:00", 2),
        ("00:00", 8),
        ("01:00", 1),
    ]
    assert all(b["start_ms"] % 1_800_000 == 0 for b in r["buckets"])
    assert (empty["copies"], empty["noise_dbm"], empty["buckets"]) == (0, None, [])
    assert any("SNR saturates" in n for n in empty["notes"])


def test_strong_links_saturate_so_link_quality_ranks_them_by_rssi(pi_capture_db) -> None:
    """Guards SNR saturation: 3708 and d8ac stay between +5.5 and +7.75 dB while their RSSI
    spans -26 to -47 dBm, so both are saturated, rank by RSSI (the louder first) and come
    ahead of every link ranked by SNR."""
    with meshmap.open_db(pi_capture_db) as db:
        r = db.link_quality()
    links = _by(r["links"], "id")
    strong = [links["!13333708"], links["!0e807cf0"]]
    assert r["saturation_db"] == meshmap.SATURATION_DB
    assert all(k["saturated"] and k["rank_by"] == "rssi" for k in strong)
    assert (min(k["snr"]["min"] for k in strong), max(k["snr"]["max"] for k in strong)) == (
        5.5,
        7.75,
    )
    assert (min(k["rssi"]["min"] for k in strong), max(k["rssi"]["max"] for k in strong)) == (
        -47,
        -26,
    )
    assert (links["!da621198"]["saturated"], links["!da621198"]["rank_by"]) == (False, "snr")
    assert [k["id"] for k in r["links"]] == [
        "!13333708",
        "!0e807cf0",
        "!da621198",
        "!f693bd54",
        "!f0cfe97e",
        "!e66788f0",
        "!a7a1586c",
    ]


def test_margin_uses_the_lowest_snr_heard_when_it_is_below_the_nominal_floor(
    pi_capture_db,
) -> None:
    """Guards the decode floor: the Pi decoded a frame at -20.75 dB, below SF11's nominal
    -17.5, so margins are taken against -20.75 (floor_source observed), and copies below
    -17.5 are counted per link."""
    with meshmap.open_db(pi_capture_db) as db:
        r = db.link_quality()
    assert (r["spread_factor"], r["nominal_floor_db"], r["observed_floor_db"]) == (
        11,
        -17.5,
        -20.75,
    )
    assert (r["floor_db"], r["floor_source"]) == (-20.75, "observed")
    links = _by(r["links"], "id")
    base = links["!f0cfe97e"]
    assert (base["snr"]["median"], base["margin_db"], base["below_nominal_floor"]) == (
        -17.5,
        3.25,
        6,
    )
    assert (links["!a7a1586c"]["margin_db"], links["!a7a1586c"]["below_nominal_floor"]) == (0.0, 1)
    assert links["!da621198"]["below_nominal_floor"] == 0
    assert links["!da621198"]["snr_stddev"] == 1.61


def test_margin_falls_back_to_the_nominal_floor_when_nothing_weaker_was_heard(
    mm_db, no_session_db
) -> None:
    """Guards the fallback: the main capture's weakest copy is -7.5 dB, above SF11's -17.5,
    so the nominal floor is used; with no session row there is no spreading factor, so the
    observed floor is used and nothing counts as below the nominal floor."""
    with meshmap.open_db(mm_db) as db:
        r = db.link_quality()
    assert (r["floor_db"], r["floor_source"], r["observed_floor_db"]) == (-17.5, "nominal", -7.5)
    a = _by(r["links"], "id")["!11110001"]
    assert (a["snr"]["median"], a["margin_db"]) == (5.5, 23.0)
    with meshmap.open_db(no_session_db) as db:
        bare = db.link_quality()
    assert (bare["spread_factor"], bare["nominal_floor_db"]) == (None, None)
    assert (bare["floor_db"], bare["floor_source"]) == (-7.5, "observed")
    assert all(k["below_nominal_floor"] is None for k in bare["links"])


def test_a_relay_byte_repeated_within_one_packet_proves_a_collision(pi_capture_db) -> None:
    """Guards the repeat proof: 0xf0 relayed two packets twice each, 3.5 and 4.5 s apart, strong
    then weak with a lower hop limit. One node relays a packet once, so relays, links and the
    topology mark 0xf0 collision_proven with those examples, and no other byte."""
    with meshmap.open_db(pi_capture_db) as db:
        relays = _by(db.relays()["relays"], "relay_byte")
        links = [k for k in db.links()["links"] if k["evidence"] == "relay"]
        topo = {k["source"]: k for k in db.topology()["links"] if k["kind"] == "neighbour"}
    f0 = relays[0xF0]
    assert (f0["collision_proven"], f0["possible_collision"]) == (True, True)
    assert f0["repeat_in_packet"] == {
        "packets": 2,
        "examples": [
            {
                "sender": 0x9BA910D2,
                "sender_id": "!9ba910d2",
                "packet_id": 0xF7480DE3,
                "packet_id_hex": "0xf7480de3",
                "snr": [7.0, -19.25],
                "hop_limit": [3, 2],
                "dt_ms": 3514,
            },
            {
                "sender": 0x8EE24084,
                "sender_id": "!8ee24084",
                "packet_id": 0x3FADA26D,
                "packet_id_hex": "0x3fada26d",
                "snr": [6.25, -19.25],
                "hop_limit": [2, 1],
                "dt_ms": 4547,
            },
        ],
    }
    others = [e for b, e in relays.items() if b != 0xF0]
    assert not any(e["collision_proven"] or e["repeat_in_packet"] for e in others)
    assert {k["src"] for k in links if k["collision_proven"]} == {N1, N2}
    assert all(k["collision_proven"] == (k["relay_byte"] == 0xF0) for k in links)
    for node in ("!0e807cf0", "!e66788f0"):
        assert topo[node]["collision_proven"] is True
        assert topo[node]["repeat_in_packet"]["packets"] == 2
    assert topo["!da621198"]["collision_proven"] is False


@pytest.mark.parametrize(
    ("hop_limits", "next_hop", "proven"),
    [((2, 2), 0x77, False), ((2, 2), 0, True), ((2, 1), 0x77, True)],
)
def test_a_next_hop_retransmission_is_not_a_repeat(tmp_path, hop_limits, next_hop, proven) -> None:
    """Guards the next-hop exception: a relay that is a packet's next hop retransmits its own
    copy unchanged, so two copies via one byte with one hop limit and a next hop prove
    nothing; with no next hop, or with different hop limits, they prove a collision."""
    frames = [
        (30000, A, R2, 500, 3, hop_limits[0], 0xA1, 2.0, -95, 90, 1, 1),
        (34000, A, R2, 500, 3, hop_limits[1], 0xA1, 1.0, -96, 90, 1, 1),
    ]
    path = _build(tmp_path / "retx.db", frames=FRAMES + frames)
    conn = sqlite3.connect(path)
    conn.execute("UPDATE rx_frame SET next_hop_byte = ? WHERE packet_id = 500", (next_hop,))
    conn.commit()
    conn.close()
    with meshmap.open_db(path) as db:
        r1 = _by(db.relays()["relays"], "relay_byte")[0xA1]
    assert r1["collision_proven"] is proven
    assert r1["possible_collision"] is proven
    assert (r1["repeat_in_packet"] is not None) is proven


def test_link_quality_compares_how_we_hear_a_neighbour_with_how_it_hears_us(pi_capture_db) -> None:
    """Guards asymmetry: the first hop of our own traceroute says 1198 heard us at -20 dB and
    base at -8.25 dB, against medians of -9.5 and -17.5 dB the other way, so asymmetry_db is
    inbound minus outbound, +10.5 and -9.25, each from one outbound sample."""
    with meshmap.open_db(pi_capture_db) as db:
        links = _by(db.link_quality()["links"], "id")
    n1198, base = links["!da621198"], links["!f0cfe97e"]
    assert (n1198["outbound_snr"]["n"], n1198["outbound_snr"]["median"]) == (1, -20.0)
    assert (n1198["snr"]["n"], n1198["snr"]["median"], n1198["asymmetry_db"]) == (25, -9.5, 10.5)
    assert (base["outbound_snr"]["n"], base["outbound_snr"]["median"]) == (1, -8.25)
    assert (base["snr"]["n"], base["snr"]["median"], base["asymmetry_db"]) == (14, -17.5, -9.25)
    assert links["!13333708"]["outbound_snr"]["median"] == 5.5
    assert (links["!0e807cf0"]["outbound_snr"], links["!0e807cf0"]["asymmetry_db"]) == (None, None)


def test_one_traceroute_measurement_counts_once_however_many_copies_carry_it(
    pi_capture_db,
) -> None:
    """Guards outbound sample counts. The Pi's traceroute to base: bd54 heard our request at
    -7.75 dB, and that hop came back three times - in bd54's rebroadcast of the request and in
    both copies of base's reply (3708 relayed the second and appended itself). It is one
    measurement, so bd54's outbound_snr has n 1; counting copies would give n 3 and let one
    traceroute outweigh several."""
    req, reply = 0xE34685C7, 0xBE39B505
    d8ac, t = 0x0E807CF0, 1796952500000
    conn = sqlite3.connect(pi_capture_db)
    conn.executemany(
        "INSERT INTO remote_report VALUES (?, ?, ?, ?, ?, 70, x'')",
        [
            (t, US, BASE, req, 0),
            (t + 9000, BASE, US, reply, req),
            (t + 11000, BASE, US, reply, req),
        ],
    )
    conn.executemany(
        "INSERT INTO route_hop VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            (US, req, t, 0, 0, BD54, -31),
            (BASE, reply, t + 9000, 0, 0, BD54, -31),
            (BASE, reply, t + 9000, 0, 1, BASE, 22),
            (BASE, reply, t + 9000, 1, 0, d8ac, -28),
            (BASE, reply, t + 11000, 0, 0, BD54, -31),
            (BASE, reply, t + 11000, 0, 1, BASE, 22),
            (BASE, reply, t + 11000, 1, 0, d8ac, -28),
            (BASE, reply, t + 11000, 1, 1, N3708, 25),
        ],
    )
    conn.commit()
    conn.close()
    with meshmap.open_db(pi_capture_db) as db:
        links = _by(db.link_quality()["links"], "id")
    assert (
        links["!f693bd54"]["outbound_snr"]["n"],
        links["!f693bd54"]["outbound_snr"]["median"],
    ) == (
        1,
        -7.75,
    )
    # base's own +5.5 was measured from bd54, not from us, and d8ac heard base: neither is outbound.
    assert links["!f0cfe97e"]["outbound_snr"]["n"] == 1


ZULU, TR_DEST = 0xABAB00AB, 0x0D0D0D0D


def test_link_quality_lists_a_node_that_only_heard_us(tmp_path, capsys) -> None:
    """Guards outbound-only entries: two of our traceroutes went out through Zulu, which heard
    us at -13.0 and -13.75 dB (the first hop of each reply's forward route), but nothing Zulu
    sent reached us (the replies came via 0x99). Zulu gets an entry with outbound_snr, frames
    0, outbound_only set and every inbound field null, and a note says so."""
    path = _build(
        tmp_path / "outbound.db",
        frames=[
            (0, TR_DEST, US, 700, 3, 1, 0x99, -10.0, -110, 40, 1, 70),
            (1000, TR_DEST, US, 701, 3, 1, 0x99, -10.5, -111, 40, 1, 70),
        ],
        nodes=[],
        reports=[(0, TR_DEST, US, 700, 600), (1000, TR_DEST, US, 701, 601)],
        hops=[
            (0, TR_DEST, 700, 0, 0, ZULU, -52),
            (0, TR_DEST, 700, 1, 0, None, None),
            (1000, TR_DEST, 701, 0, 0, ZULU, -55),
            (1000, TR_DEST, 701, 1, 0, None, None),
        ],
        nodedb=[(ZULU, "Zulu", "ZUL", 9, ROLE_ROUTER, 0, 1)],
    )
    with meshmap.open_db(path) as db:
        r = db.link_quality()
    links = _by(r["links"], "id")
    z = links["!abab00ab"]
    assert (z["kind"], z["outbound_only"], z["frames"]) == ("neighbour", True, 0)
    assert (z["outbound_snr"]["n"], z["outbound_snr"]["min"], z["outbound_snr"]["max"]) == (
        2,
        -13.75,
        -13.0,
    )
    inbound = ("snr", "snr_stddev", "rssi", "margin_db", "below_nominal_floor", "asymmetry_db")
    assert [z[k] for k in inbound] == [None] * len(inbound)
    assert links["relay:0x99"]["outbound_only"] is False
    assert [k["id"] for k in r["links"]][-1] == "!abab00ab"
    assert any("1 node heard us in traceroutes" in n for n in r["notes"])
    from meshtastic_mcp import __main__ as cli

    with pytest.raises(SystemExit):
        cli.main(["meshmap", "link-quality", "--db", str(path)])
    assert "!abab00ab    ZUL    frames     0  snr -" in capsys.readouterr().out


def test_link_quality_takes_a_relayed_copy_with_no_snr(tmp_path) -> None:
    """Guards link_quality against a relayed copy with no SNR and no repeat: its byte has no
    SNRs to resolve over, so it is resolved on its own and the copy counts without SNR."""
    frames = [(*f[:7], None, *f[8:]) if f[6] == 0xB2 else f for f in FRAMES]
    with meshmap.open_db(_build(tmp_path / "nosnr.db", frames=frames)) as db:
        r2 = _by(db.link_quality()["links"], "id")["!333300b2"]
    assert (r2["frames"], r2["relayed_frames"], r2["snr"], r2["rssi"]["n"]) == (2, 2, None, 2)
    assert (r2["saturated"], r2["rank_by"], r2["margin_db"]) == (False, "snr", None)


def test_relays_count_first_sole_and_after_strong_copies(mm_db) -> None:
    """Guards relay value on the main capture: R1 was first for three packets, the only copy of
    two, and its one redundant copy came after A's 6 dB direct copy; R2's and 0xc3's redundant
    copies also followed a copy at 0 dB or better."""
    with meshmap.open_db(mm_db) as db:
        relay = _by(db.relays()["relays"], "relay_byte")
    r1, r2, c3 = relay[0xA1], relay[0xB2], relay[0xC3]
    assert (r1["first_copies"], r1["sole_copies"]) == (3, 2)
    assert (r1["redundant_copies"], r1["redundant_after_strong"]) == (1, 1)
    assert (r2["first_copies"], r2["sole_copies"], r2["redundant_after_strong"]) == (0, 0, 1)
    assert (c3["redundant_copies"], c3["redundant_after_strong"]) == (1, 1)


def test_relay_value_on_the_pi_capture(pi_capture_db) -> None:
    """Guards relay value on real copies: base (0x7e) was the only copy of five packets; a
    redundant copy counts as after-strong only when an earlier copy reached 0 dB, so 0x54's
    copies, which only ever followed weak ones, count none, and 0x08 counts 11 of 20."""
    with meshmap.open_db(pi_capture_db) as db:
        relay = _by(db.relays()["relays"], "relay_byte")
    counts = {
        b: (e["first_copies"], e["sole_copies"], e["redundant_copies"], e["redundant_after_strong"])
        for b, e in relay.items()
    }
    assert counts == {
        0x08: (0, 0, 20, 11),
        0x98: (0, 0, 13, 12),
        0xF0: (9, 0, 10, 6),
        0x7E: (6, 5, 6, 5),
        0x54: (2, 2, 3, 0),
        0x6C: (1, 0, 0, 0),
    }


def test_relay_airtime_prefers_the_recorded_airtime_ms_column(tmp_path) -> None:
    """Guards airtime: a copy with rx_frame.airtime_ms set counts that value and the rest are
    computed from the session; with no session row only recorded copies count, and a note
    says how many copies have no airtime."""
    for session in (True, False):
        path = _build(tmp_path / f"airtime-{session}.db", session=session)
        conn = sqlite3.connect(path)
        conn.execute(
            "UPDATE rx_frame SET airtime_ms = 500 WHERE packet_id = 100 AND relay_byte = 0xA1"
        )
        conn.commit()
        conn.close()
        with meshmap.open_db(path) as db:
            r = db.relays()
        r1, r2 = _by(r["relays"], "relay_byte")[0xA1], _by(r["relays"], "relay_byte")[0xB2]
        assert r["airtime_available"] is True
        if session:
            assert r1["airtime_ms"] == round(500 + 4 * LONGFAST_106_MS, 1)
            assert r1["redundant_airtime_ms"] == 500.0
        else:
            assert (r1["airtime_ms"], r1["redundant_airtime_ms"]) == (500.0, 500.0)
            assert (r2["airtime_ms"], r2["redundant_airtime_ms"]) == (None, None)
            assert any("7 relayed copies have no airtime_ms" in n for n in r["notes"])


def test_direct_delivery_counts_packets_also_heard_straight_from_their_origin(
    pi_capture_db, tmp_path
) -> None:
    """Guards direct delivery: 1198's ten packets were all heard direct and base's two only
    once, while 88f0 sent nothing; a copy with hop_start == hop_limit counts as direct only
    when its relay byte is the sender's own low byte."""
    with meshmap.open_db(pi_capture_db) as db:
        links = _by(db.link_quality()["links"], "id")
    assert links["!da621198"]["direct_delivery"] == {
        "origin_packets": 10,
        "direct_packets": 10,
        "ratio": 1.0,
    }
    assert links["!f0cfe97e"]["direct_delivery"] == {
        "origin_packets": 2,
        "direct_packets": 1,
        "ratio": 0.5,
    }
    assert links["!e66788f0"]["direct_delivery"] is None
    # A's packets 100-103 and 400; 100 and 102 were heard direct, until 102's byte is unknown.
    for byte, direct in ((0x01, 2), (0x00, 1)):
        frames = [(*f[:6], byte, *f[7:]) if f[3] == 102 else f for f in FRAMES]
        path = _build(tmp_path / f"direct-{byte}.db", frames=frames)
        with meshmap.open_db(path) as db:
            a = _by(db.link_quality()["links"], "id")["!11110001"]
        assert a["direct_delivery"] == {
            "origin_packets": 5,
            "direct_packets": direct,
            "ratio": direct / 5,
        }
        assert a["direct_frames"] == 2


def test_senders_with_no_copy_decoded_are_flagged_all_undecoded(pi_capture_db, mm_db) -> None:
    """Guards the undecoded flag: no copy of bd54's three packets decoded through any relay, so
    bd54 is all_undecoded and a note says why; on the main capture A's one failed packet among
    five does not flag A."""
    with meshmap.open_db(pi_capture_db) as db:
        r = db.nodes(limit=1000)
    nodes = _by(r["nodes"], "nodenum")
    assert (nodes[BD54]["packets"], nodes[BD54]["undecoded_packets"]) == (3, 3)
    assert nodes[BD54]["all_undecoded"] is True
    assert nodes[DARK]["all_undecoded"] is True
    assert (nodes[N1198]["undecoded_packets"], nodes[N1198]["all_undecoded"]) == (0, False)
    assert sum(n["all_undecoded"] for n in r["nodes"]) == 4
    assert any(n.startswith("all_undecoded for 4 of") for n in r["notes"])
    with meshmap.open_db(mm_db) as db:
        main = _by(db.nodes()["nodes"], "nodenum")
    assert (main[A]["packets"], main[A]["undecoded_packets"], main[A]["all_undecoded"]) == (
        5,
        1,
        False,
    )
    assert main[T]["all_undecoded"] is False


@pytest.mark.parametrize(
    ("cmd", "expect"),
    [
        ("link-quality", "!13333708    3708   frames    24"),
        ("link-quality", "heard directly 10 of its 10 own packets"),
        ("noise-floor", "2026-12-10T21:00:00.000Z  median -99.25 dBm"),
        ("relays", "PROVEN: repeated in 2 packets"),
    ],
)
def test_cli_prints_link_quality_noise_floor_and_proven_collisions(
    pi_capture_db, capsys, cmd, expect
) -> None:
    """Guards the CLI: `meshmap link-quality` and `meshmap noise-floor` run their analyses, and
    `meshmap relays` names a proven collision."""
    from meshtastic_mcp import __main__ as cli

    with pytest.raises(SystemExit) as exit_:
        cli.main(["meshmap", cmd, "--db", str(pi_capture_db)])
    assert exit_.value.code == 0
    assert expect in capsys.readouterr().out


# ---------- positions -----------------------------------------------------------
#
# Synthetic coordinates near 0.5 N 0.5 E (open sea), in latitude_i / longitude_i units of
# 1e-7 degree. One hundredth of a degree is 1112 m of latitude.

L = 5_000_000
POS_NODEDB = [
    (US, "us", "us", 9, 0, 0, 1),
    (A, "a", "a", 43, 0, 0, 1),
    (R2, "r2", "r2", 9, 0, 0, 1),
]
# US at the origin, full precision (NULL); A 0.03 degree east, set by hand at 13 bits.
# R2's NodeDB row has 0, 0: no position.
POS_STORED = {
    US: (L, L, 1, T0 // 1000 - 100, 2, None),
    A: (L, L + 300_000, 30, T0 // 1000, 1, 13),
    R2: (0, 0, 0, T0 // 1000, 2, None),
}
# R1 sent two fixes: 0.01 degree north at 16 bits, then 0.02 degree north at full precision.
# A position packet of our own (far away) is not our location: our NodeDB row is.
POS_ROWS = [
    (100, R1, 9001, L + 100_000, L, 16, 2, 0),
    (200, US, 9003, L + 900_000, L, None, 2, None),
    (900, R1, 9002, L + 200_000, L, None, 2, None),
]


def _truncate(coordinate: int, precision: int) -> int:
    """PositionPrecision.cpp truncateCoordinate, on a signed 32-bit coordinate."""
    if precision == 0 or precision >= 32:
        return coordinate
    bits = coordinate & 0xFFFFFFFF
    out = (bits & ((0xFFFFFFFF << (32 - precision)) & 0xFFFFFFFF)) + (1 << (31 - precision))
    out &= 0xFFFFFFFF
    return out - (1 << 32) if out >= 1 << 31 else out


@pytest.mark.parametrize("precision", [10, 13, 16, 19, 24, 31])
def test_precision_uncertainty_bounds_the_firmwares_truncation(precision) -> None:
    """Guards the uncertainty against the firmware: positions truncated as
    PositionPrecision.cpp does land within precision_uncertainty_m of the true point, and the
    corners of a cell come within 1% of it, so the bound is tight."""
    rng = random.Random(precision)
    for _ in range(400):
        lat_i, lon_i = (
            rng.randrange(-800_000_000, 800_000_000),
            rng.randrange(-1_800_000_000, 1_800_000_000),
        )
        lat, lon = lat_i * 1e-7, lon_i * 1e-7
        t_lat, t_lon = _truncate(lat_i, precision) * 1e-7, _truncate(lon_i, precision) * 1e-7
        bound = meshmap.precision_uncertainty_m(precision, t_lat)
        error = meshmap.haversine_m(lat, lon, t_lat, t_lon)
        assert error <= bound * 1.0001 + 0.01
    cell = 1 << (32 - precision)
    corner = 0x10000000 // cell * cell  # a cell's low corner, near 26.8 degrees
    t = _truncate(corner, precision)
    worst = meshmap.haversine_m(corner * 1e-7, corner * 1e-7, t * 1e-7, t * 1e-7)
    assert worst >= meshmap.precision_uncertainty_m(precision, t * 1e-7) * 0.99


def test_precision_uncertainty_is_zero_at_full_precision() -> None:
    """Guards the unset cases: NULL, 0 and 32 or more are full precision; 16 bits at the
    equator is a 0.0065536 degree cell, 515.3 m to its middle from a corner."""
    for bits in (None, 0, 32, 33):
        assert meshmap.precision_uncertainty_m(bits, 0.5) == 0.0
    assert round(meshmap.precision_uncertainty_m(16, 0.0), 1) == 515.3
    assert round(meshmap.haversine_m(0.5, 0.5, 0.51, 0.5), 1) == 1112.0
    assert round(meshmap.fspl_db(1000.0, 906.875), 2) == 91.6


def _pos_db(path: Path) -> Path:
    return _build(path, nodedb=POS_NODEDB, nodedb_positions=POS_STORED, positions=POS_ROWS)


def test_link_quality_gives_each_neighbours_distance_and_free_space_loss(tmp_path) -> None:
    """Guards distance and path loss: R1 is 2223.9 m away by its newest fix in the window
    (0.02 degree north, full precision), A 3335.7 m by its NodeDB position at 13 bits
    (uncertainty 4122.2 m), and R2, with no position, has none. Our end is our NodeDB row.
    fspl_db is the free-space loss at the session's 906.875 MHz; rssi_median sits beside it.
    A's uncertainty exceeds its distance, so it gets no path loss at all, only fspl_note."""
    db = _pos_db(tmp_path / "pos.db")
    with meshmap.open_db(db) as m:
        lq = _by(m.link_quality(precise_distances=True)["links"], "id")
        early = _by(m.link_quality(until=T0 + 500, precise_distances=True)["links"], "id")
    r1 = lq["!222200a1"]
    assert (r1["distance_m"], r1["distance_uncertainty_m"]) == (2223.9, 0.0)
    assert r1["position_source"] == {"ours": "nodedb", "theirs": "position"}
    assert (r1["frequency_mhz"], r1["fspl_db"], r1["fspl_db_range"]) == (906.875, 98.5, None)
    assert r1["fspl_note"] is None
    assert r1["rssi_median"] == r1["rssi"]["median"]
    assert r1["distance_note"] is None
    a = lq["!11110001"]
    assert (a["distance_m"], a["distance_uncertainty_m"], a["fspl_db"]) == (3335.7, 4122.2, None)
    assert (a["fspl_db_range"], a["fspl_note"]) == (None, "distance within its uncertainty")
    assert a["distance_note"] == "same or adjacent precision cell"
    assert a["position_source"] == {"ours": "nodedb", "theirs": "nodedb"}
    r2 = lq["!333300b2"]
    assert (r2["distance_m"], r2["fspl_db"], r2["position_source"]["theirs"]) == (None, None, None)
    assert r2["fspl_db_range"] is None
    # Before R1's second fix, its first (0.01 degree north, 16 bits) is the newest.
    assert (early["!222200a1"]["distance_m"], early["!222200a1"]["distance_uncertainty_m"]) == (
        1112.0,
        515.3,
    )


def test_nodes_and_topology_place_each_node_by_its_latest_position(tmp_path) -> None:
    """Guards the map fields: nodes and topology nodes carry the latest position in degrees
    with its precision, source and age; topology links carry a distance where both ends have
    a position and nulls where one does not."""
    db = _pos_db(tmp_path / "pos.db")
    with meshmap.open_db(db) as m:
        nodes = _by(m.nodes()["nodes"], "nodenum")
        top = m.topology(precise_distances=True)
    r1 = nodes[R1]["position"]
    assert (r1["source"], r1["latitude"], r1["longitude"], r1["precision_bits"]) == (
        "position",
        0.52,
        0.5,
        None,
    )
    assert (r1["altitude"], r1["rx_time_ms"], r1["age_s"]) == (12, T0 + 900, 20.1)
    a = nodes[A]["position"]
    assert (a["source"], a["longitude"], a["uncertainty_m"], a["location_source_name"]) == (
        "nodedb",
        0.53,
        4122.2,
        "LOC_MANUAL",
    )
    assert (a["fix_time_ms"], a["age_s"]) == (T0 // 1000 * 1000, 21.0)
    assert nodes[OLD]["position"] is None
    graph = _by(top["nodes"], "id")
    assert graph["!cd9e2dda"]["position"]["source"] == "nodedb"
    assert graph["!222200a1"]["position"]["latitude"] == 0.52
    links = {(k["source"], k["target"]): k for k in top["links"]}
    path = links[("!11110001", "!222200a1")]
    assert (path["distance_m"], path["distance_uncertainty_m"]) == (4009.1, 4122.2)
    assert path["distance_note"] == "same or adjacent precision cell"
    assert path["position_source"] == {"source": "nodedb", "target": "position"}
    assert links[("!333300b2", "!cd9e2dda")]["distance_m"] is None
    assert graph["!333300b2"]["position"] is None
    # Before R1's second fix, both ends of A -> R1 are uncertain (13 and 16 bits): they add.
    with meshmap.open_db(db) as m:
        early = {
            (k["source"], k["target"]): k
            for k in m.topology(until=T0 + 500, precise_distances=True)["links"]
        }
    assert early[("!11110001", "!222200a1")]["distance_uncertainty_m"] == 4637.5


def test_distances_are_coarse_unless_asked_for_precisely(tmp_path) -> None:
    """Guards distance privacy: by default each distance is rounded to 0.5 km with an
    uncertainty of at least 0.5 km, rounded up to it, so several cannot locate us. R1's 2223.9
    m (full precision) reads 2000 +- 500, its path loss is the 2 km figure (97.6 dB, not
    98.5), and A's 3335.7 +- 4122.2 m reads 3500 +- 4500. distance_note still says what the
    precise figures do. Topology links are rounded the same way."""
    db = _pos_db(tmp_path / "pos.db")
    with meshmap.open_db(db) as m:
        lq = m.link_quality()
        top = m.topology()
        early = _by(m.link_quality(until=T0 + 500)["links"], "id")
    assert (lq["precise_distances"], top["precise_distances"]) == (False, False)
    links = _by(lq["links"], "id")
    r1, a = links["!222200a1"], links["!11110001"]
    assert (r1["distance_m"], r1["distance_uncertainty_m"], r1["fspl_db"]) == (2000.0, 500.0, 97.6)
    assert r1["distance_note"] is None
    assert (a["distance_m"], a["distance_uncertainty_m"], a["fspl_db"]) == (3500.0, 4500.0, None)
    assert a["fspl_note"] == "distance within its uncertainty"
    # R1's 1112.0 +- 515.3 m: 1000 +- 1000, now within its uncertainty, so no path loss.
    assert (early["!222200a1"]["distance_m"], early["!222200a1"]["distance_uncertainty_m"]) == (
        1000.0,
        1000.0,
    )
    assert early["!222200a1"]["fspl_note"] == "distance within its uncertainty"
    path = {(k["source"], k["target"]): k for k in top["links"]}[("!11110001", "!222200a1")]
    assert (path["distance_m"], path["distance_uncertainty_m"]) == (4000.0, 4500.0)
    for result in (lq["links"], top["links"]):
        for k in result:
            if k["distance_m"] is not None:
                assert k["distance_m"] % 500 == 0 and k["distance_uncertainty_m"] % 500 == 0
                assert k["distance_uncertainty_m"] >= 500


def test_topology_withholds_our_coordinates_unless_precise(tmp_path, capsys) -> None:
    """Guards location privacy: rounded distances are pointless if the point they are measured
    from is printed beside them, so by default topology gives our own node's position with
    latitude, longitude and altitude null and `withheld` true, and the CLI says so instead of
    printing degrees. Distances are still computed from the real position, other nodes keep
    their coordinates, and precise_distances (--precise) shows ours."""
    from meshtastic_mcp import __main__ as cli

    db = _pos_db(tmp_path / "pos.db")
    with meshmap.open_db(db) as m:
        coarse = _by(m.topology()["nodes"], "id")
        precise = _by(m.topology(precise_distances=True)["nodes"], "id")
        links = {(k["source"], k["target"]): k for k in m.topology()["links"]}
    ours = coarse["!cd9e2dda"]["position"]
    assert (ours["latitude"], ours["longitude"], ours["altitude"], ours["withheld"]) == (
        None,
        None,
        None,
        True,
    )
    assert ours["source"] == "nodedb"
    assert "withheld" not in coarse["!222200a1"]["position"]
    assert coarse["!222200a1"]["position"]["latitude"] == 0.52
    assert precise["!cd9e2dda"]["position"]["latitude"] == L * 1e-7
    assert "withheld" not in precise["!cd9e2dda"]["position"]
    # A link ending at us still has its (rounded) distance.
    assert any(k["distance_m"] is not None for (s, t), k in links.items() if "!cd9e2dda" in (s, t))
    with pytest.raises(SystemExit):
        cli.main(["meshmap", "topology", "--db", str(db)])
    out = capsys.readouterr().out
    assert "at (withheld; --precise shows it)" in out
    assert f"{L * 1e-7:.5f},{L * 1e-7:.5f}" not in out
    with pytest.raises(SystemExit):
        cli.main(["meshmap", "topology", "--db", str(db), "--precise"])
    assert f"at {L * 1e-7:.5f},{L * 1e-7:.5f}" in capsys.readouterr().out


def test_cli_prints_positions_and_distances(tmp_path, capsys) -> None:
    """Guards the CLI: `meshmap nodes` and `topology` place each node, `link-quality` gives
    each neighbour's distance and free-space loss, to 0.5 km by default and with --precise to
    its uncertainty."""
    from meshtastic_mcp import __main__ as cli

    db = _pos_db(tmp_path / "pos.db")
    out = {}
    for cmd in ("nodes", "topology", "link-quality"):
        with pytest.raises(SystemExit) as exit_:
            cli.main(["meshmap", cmd, "--db", str(db)])
        assert exit_.value.code == 0
        out[cmd] = capsys.readouterr().out
    assert "at 0.50000,0.53000 ±4122.2 m (nodedb, 0 min old)" in out["nodes"]
    assert "at 0.52000,0.50000 (position, 0 min old)" in out["topology"]
    assert "dist 2.0 km ±0.5  fspl 97.6 dB" in out["link-quality"]
    assert "dist within ~4 km  fspl -" in out["link-quality"]
    assert "!11110001 => !222200a1  count 3  hops [1, 2]  within ~4 km" in out["topology"]
    assert "echoes 1  2.0 km ±0.5\n" in out["topology"]
    assert "2.22" not in out["link-quality"] + out["topology"]
    for cmd in ("topology", "link-quality"):
        with pytest.raises(SystemExit):
            cli.main(["meshmap", cmd, "--db", str(db), "--precise"])
        out[cmd] = capsys.readouterr().out
    assert "dist 2.22 km  fspl 98.5 dB" in out["link-quality"]
    assert (
        "!222200a1 -> !cd9e2dda  heard 5  in +3.0 dB (n=5)  out -  echoes 1  2.22 km\n"
        in (out["topology"])
    )


@pytest.mark.parametrize(
    ("distance", "uncertainty", "text"),
    [
        (2223.9, 0.0, "2.22 km"),
        (3335.7, 4122.2, "within ~4 km"),
        (1112.0, 1112.0, "within ~1 km"),
        (1112.1, 1112.0, "1 km ±1"),
        (1112.0, 515.3, "1.1 km ±0.5"),
        (12345.0, 40.0, "12.35 km ±0.04"),
        (12345.0, 4.0, "12.345 km ±0.004"),
        (12345.0, 380.0, "12.3 km ±0.4"),
    ],
)
def test_cli_rounds_a_distance_to_its_uncertainty(distance, uncertainty, text) -> None:
    """Guards the printed distance: no more figures than the uncertainty supports, and only
    "within" the uncertainty once it reaches the distance (at 13 bits four nodes can share one
    cell's centre)."""
    from meshtastic_mcp import __main__ as cli

    assert cli._fmt_km(distance, uncertainty) == text


@pytest.mark.parametrize(
    ("loss", "text"),
    [
        ({"fspl_db": 92.5, "fspl_db_range": None}, "92.5 dB"),
        ({"fspl_db": None, "fspl_db_range": [86.5, 96.0]}, "86.5-96.0 dB"),
        ({"fspl_db": None, "fspl_db_range": None}, "-"),
    ],
)
def test_cli_prints_a_path_loss_figure_range_or_nothing(loss, text) -> None:
    from meshtastic_mcp import __main__ as cli

    assert cli._fmt_fspl(loss) == text


@pytest.mark.parametrize(
    ("distance", "uncertainty", "loss"),
    [
        (1112.0, 555.9, (92.5, None, None)),
        (1112.0, 556.0, (None, [86.5, 96.0], None)),
        (1112.0, 1111.9, (None, [31.6, 98.5], None)),
        (1112.0, 1112.0, (None, None, "distance within its uncertainty")),
        (100.0, 250.0, (None, None, "distance within its uncertainty")),
        (0.0, 10.0, (None, None, "distance within its uncertainty")),
        (0.0, 0.0, (None, None, None)),
        (None, None, (None, None, None)),
    ],
)
def test_path_loss_is_a_range_then_nothing_as_the_uncertainty_grows(
    distance, uncertainty, loss
) -> None:
    """Guards the fspl gates from both sides: 555.9 m of uncertainty over 1112.0 m still gives
    one figure; 556.0 m (half) gives the loss at 556 and 1668 m, as does 1111.9 m with the near
    end held at 1 m; from 1112.0 m (the distance) on there is no path loss, only fspl_note. No
    distance, or two positions on one exact point, gives nothing."""
    got = meshmap.MeshMap._path_loss(distance, uncertainty, 906.875)
    assert (got["fspl_db"], got["fspl_db_range"], got["fspl_note"]) == loss


@pytest.mark.parametrize(
    ("uncertainty", "note"), [(1112.0, meshmap.SAME_CELL_NOTE), (1111.9, None)]
)
def test_a_distance_no_larger_than_its_uncertainty_is_noted(uncertainty, note) -> None:
    """Guards distance_note at its edge: 0.01 degree is 1112.0 m, so an uncertainty of 1112.0 m
    notes the same or adjacent precision cell and 1111.9 m does not. The raw numbers stay."""
    here = {"latitude": 0.5, "longitude": 0.5, "uncertainty_m": 0.0}
    there = {"latitude": 0.51, "longitude": 0.5, "uncertainty_m": uncertainty}
    assert meshmap.MeshMap._distance(here, there) == {
        "distance_m": 1112.0,
        "distance_uncertainty_m": uncertainty,
        "distance_note": note,
    }
    assert meshmap.MeshMap._distance(here, here)["distance_note"] is None


@pytest.mark.parametrize(("ahead_s", "clock_ahead"), [(600, False), (601, True), (100_800, True)])
def test_a_fix_time_ahead_of_its_receipt_marks_the_senders_clock(
    tmp_path, ahead_s, clock_ahead
) -> None:
    """Guards clock_ahead on position packets: a fix time more than 10 min after we received
    it (here up to 28 h, as one field node sent) is a clock running ahead; exactly 10 min is
    not. The age counts from the receipt either way."""
    sent = (T0 + 900) // 1000 + ahead_s
    db = _build(
        tmp_path / "pos.db",
        nodedb=POS_NODEDB,
        nodedb_positions=POS_STORED,
        positions=[(900, R1, 9002, L + 200_000, L, None, 2, None, sent)],
    )
    with meshmap.open_db(db) as m:
        r1 = _by(m.nodes()["nodes"], "nodenum")[R1]["position"]
    assert (r1["clock_ahead"], r1["fix_time_ms"], r1["age_s"]) == (clock_ahead, sent * 1000, 20.1)


@pytest.mark.parametrize(
    ("ahead_s", "clock_ahead", "age_s"), [(600, False, -579.0), (601, True, 21.0)]
)
def test_a_nodedb_fix_time_ahead_of_the_snapshot_ages_from_the_snapshot(
    tmp_path, ahead_s, clock_ahead, age_s
) -> None:
    """Guards clock_ahead on NodeDB positions: A's stored position_time more than 10 min after
    the snapshot's updated_at (T0) is a clock running ahead, and its age counts from the
    snapshot, 21 s before the newest frame. Up to 10 min ahead it is taken as is."""
    stored = {**POS_STORED, A: (L, L + 300_000, 30, T0 // 1000 + ahead_s, 1, 13)}
    db = _build(tmp_path / "pos.db", nodedb=POS_NODEDB, nodedb_positions=stored)
    with meshmap.open_db(db) as m:
        a = _by(m.nodes()["nodes"], "nodenum")[A]["position"]
    assert (a["source"], a["clock_ahead"], a["age_s"]) == ("nodedb", clock_ahead, age_s)


def test_a_fix_with_a_clock_ahead_does_not_become_the_latest(tmp_path, capsys) -> None:
    """Guards mobility's ordering: STAY's first fix claims a time 28 h on, its second a true
    one. Fixes are ordered by when we received them, so the second is the latest, and the CLI
    marks a fix whose clock is ahead."""
    from meshtastic_mcp import __main__ as cli

    positions = [_fix(0, STAY, 1, ahead_s=100_800), _fix(2, STAY, 2)]
    latest = _mobility(tmp_path / "m.db", positions=positions)[STAY]["position"]["latest"]
    assert (latest["rx_time_ms"], latest["clock_ahead"]) == (T0 + H0 + 2 * H_MS + 5000, False)
    db = _mobility_db(tmp_path / "n.db", positions=[_fix(0, STAY, 1, ahead_s=100_800)])
    with pytest.raises(SystemExit):
        cli.main(["meshmap", "nodes", "--db", str(db)])
    assert " (position, 3.0 h old, clock ahead)" in capsys.readouterr().out


def test_a_database_with_the_old_position_layout_reads_without_positions(tmp_path) -> None:
    """Guards pre-release v1 files: a position table keyed by rx_time and a nodedb with no
    position columns read as no positions, not an error."""
    ddl = (SCHEMA_DIR / "schema_v1.sql").read_text()
    start, end = ddl.index("CREATE TABLE position("), ddl.index("CREATE TABLE session(")
    ddl = (
        ddl[:start]
        + (
            "CREATE TABLE position(nodenum INTEGER NOT NULL, rx_time INTEGER NOT NULL,"
            " latitude_i INTEGER NOT NULL, longitude_i INTEGER NOT NULL, altitude INTEGER,"
            " precision_bits INTEGER);\n"
        )
        + ddl[end:]
    )
    ddl = ddl[: ddl.index("  heard_rf INTEGER NOT NULL,")] + "  heard_rf INTEGER NOT NULL);\n"
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(ddl)
    conn.execute("PRAGMA user_version=1")
    conn.execute("INSERT INTO position VALUES (?, 1, ?, ?, 0, NULL)", (R1, L, L))
    conn.execute("INSERT INTO nodedb VALUES (?, 1, 1, 'r1', 'r1', 9, 2, 0, NULL, 1.0, 0, 1)", (R1,))
    conn.execute(
        "INSERT INTO rx_frame(rx_time_ms, sender, destination, packet_id, hop_start, hop_limit,"
        " relay_byte, transport, snr, rssi, size) VALUES (?, ?, -1, 1, 3, 3, ?, 1, 1.0, -90, 40)",
        (T0, R1, R1 & 0xFF),
    )
    conn.commit()
    conn.close()
    with meshmap.open_db(path) as m:
        assert (m.has_positions, m.has_nodedb_positions) == (False, False)
        nodes, lq = m.nodes()["nodes"], m.link_quality()["links"]
    assert [(n["nodenum"], n["position"]) for n in nodes] == [(R1, None)]
    assert [(e["nodenum"], e["distance_m"]) for e in lq] == [(R1, None)]


# ---------- mobility ----------------------------------------------------------
#
# Synthetic neighbours, each heard over four UTC hours (H0 is the first whole hour after T0),
# four frames an hour at m - 0.5, m, m, m + 0.5 dB, so each hour's median is m:
#
# - STAY (CLIENT): -5, -5.5, -4.75, -5.25: a 0.75 dB spread, stationary.
# - DRIFT (ROUTER): -11, -10, -9, then `drift_last`: just over 3 dB is drifting.
# - MOVER: -3, -9, then `mover_last` (three hours): over 10 dB is mobile.
# - FEW: 4 frames in hour 0 and `few_second` in hour 1: under 3 frames is not an hour.
# - SAT (CLIENT_BASE): SNR +6, +6.5, +10, +6 (saturated; 4 dB) but RSSI -40, -41, -40.5,
#   -40: stationary on RSSI.
# - HOPPER: -6 every hour (`hopper_snr`), its own packets direct in hours 0-1 and only via STAY in hours 2-3
#   (`hopper_via` an hour), when it is heard relaying STAY's packets: the fewest hops changes,
#   so drifting.
# - SILENT: -17 in hours 0-1, then nothing; our traceroute in hour 3 shows it heard us at -13.
#   STAY heard our traceroute in hour 0, before it last transmitted.

H_MS = 3_600_000
H0 = (T0 // H_MS + 1) * H_MS - T0
STAY, DRIFT, MOVER, FEW = 0x5A5A0001, 0x5A5A0002, 0x5A5A0003, 0x5A5A0004
SAT, HOPPER, SILENT = 0x5A5A0005, 0x5A5A0006, 0x5A5A0007
ROLE_CLIENT_BASE = 12


def _mobility_db(
    path: Path,
    drift_last: float = -7.75,
    mover_last: float = -14.25,
    few_second: int = 2,
    hopper_via: int = 4,
    hopper_snr: tuple[float, float, float, float] = (-6.0, -6.0, -6.0, -6.0),
    positions: list[tuple] = (),
    nodedb_positions: dict[int, tuple] | None = None,
    extra: dict[int, list] | None = None,
    extra_rssi: dict[int, list[int]] | None = None,
    roles: dict[int, int] | None = None,
) -> Path:
    frames: list[tuple] = []
    pid = iter(range(1000, 100_000))

    def hour(h, sender, median, n=4, rssi=-90, relay=None, packet=None, hops=0):
        values = [median - 0.5, median, median, median + 0.5][:n] if n <= 4 else [median] * n
        out = []
        for i, snr in enumerate(values):
            p = next(pid) if packet is None else packet[i]
            r = rssi[i] if isinstance(rssi, list) else rssi
            byte = sender & 0xFF if relay is None else relay
            frames.append(
                (
                    H0 + h * H_MS + i * 60_000 + hops,
                    sender,
                    0xFFFFFFFF,
                    p,
                    3,
                    3 - hops,
                    byte,
                    snr,
                    r,
                    90,
                    1,
                    1,
                )
            )
            out.append(p)
        return out

    stay_packets = {}
    for h, m in enumerate([-5.0, -5.5, -4.75, -5.25]):
        stay_packets[h] = hour(h, STAY, m)
    for h, m in enumerate([-11.0, -10.0, -9.0, drift_last]):
        hour(h, DRIFT, m)
    for h, m in enumerate([-3.0, -9.0, mover_last]):
        hour(h, MOVER, m)
    hour(0, FEW, -8.0)
    hour(1, FEW, -8.0, n=few_second)
    for h, (m, r) in enumerate([(6.0, -40.0), (6.5, -41.0), (10.0, -40.5), (6.0, -40.0)]):
        hour(h, SAT, m, rssi=[r - 0.5, r, r, r + 0.5])
    for h in (0, 1):
        hour(h, HOPPER, hopper_snr[h])
    for h in (2, 3):
        # HOPPER relays STAY's packets (its own transmissions), and its own packets come via STAY.
        hour(h, STAY, hopper_snr[h], relay=HOPPER & 0xFF, packet=stay_packets[h], hops=1)
        hour(h, HOPPER, {2: -4.75, 3: -5.25}[h], n=hopper_via, relay=STAY & 0xFF, hops=1)
    for h in (0, 1):
        hour(h, SILENT, -17.0)
    for num, medians in (extra or {}).items():
        for h, m in enumerate(medians):  # a (median, n) pair sends n frames that hour
            hour(h, num, *m) if isinstance(m, tuple) else hour(h, num, m)
    for num, rssis in (extra_rssi or {}).items():
        for h, r in enumerate(rssis):  # SNR saturated at +8 dB, so judged on RSSI
            hour(h, num, 8.0, rssi=[r - 1, r, r, r + 1])
    nodes = [
        *(
            (num, (roles or {}).get(num, ROLE_CLIENT), 9)
            for num in {**(extra or {}), **(extra_rssi or {})}
        ),
        (STAY, ROLE_CLIENT, 9),
        (DRIFT, ROLE_ROUTER, 9),
        (MOVER, ROLE_CLIENT, 9),
        (FEW, ROLE_CLIENT, 9),
        (SAT, ROLE_CLIENT_BASE, 9),
        (HOPPER, ROLE_CLIENT, 9),
        (SILENT, ROLE_CLIENT, 9),
    ]
    trace = H0 + 3 * H_MS + 30_000
    return _build(
        path,
        frames=frames,
        nodes=nodes,
        hops=[(H0 + 30_000, US, 78, 0, 0, STAY, -16), (trace, US, 77, 0, 0, SILENT, -52)],
        reports=[(H0 + 30_000, US, STAY, 78, 0), (trace, US, SILENT, 77, 0)],
        nodedb=[(num, None, None, 9, None, 0, 1) for num in nodedb_positions or {}],
        positions=positions,
        nodedb_positions=nodedb_positions,
    )


def _mobility(path: Path, known_fixed: list[int] | None = None, **kw) -> dict:
    with meshmap.open_db(_mobility_db(path, **kw)) as db:
        return _by(db.mobility(known_fixed=known_fixed)["nodes"], "nodenum")


def test_mobility_judges_each_neighbour_from_its_hourly_median_snr(tmp_path) -> None:
    """Guards the verdicts: a 0.75 dB spread is stationary, 3.25 dB drifting by signal with the
    caveat that it may be propagation (for a ROUTER, likely so), 11.25 dB mobile by signal, and
    one hour with three or more frames unknown. With no position or hop change behind them the
    two signal changes read "signal varying", and every verdict on the signal alone is at most
    medium; HOPPER, whose fewest hops changed, is drifting. Moving nodes sort first."""
    with meshmap.open_db(_mobility_db(tmp_path / "m.db")) as db:
        r = db.mobility()
    nodes = _by(r["nodes"], "nodenum")
    assert [n["verdict"] for n in r["nodes"]] == [
        "drifting",
        "signal varying",
        "signal varying",
        "stationary",
        "stationary",
        "stationary",
        "unknown",
    ]
    assert r["thresholds"]["stationary_spread_db"] == 3.0
    assert r["thresholds"]["mobile_spread_db"] == 10.0
    assert r["thresholds"]["propagation_min_r"] == 0.7
    assert r["thresholds"]["propagation_min_shared_buckets"] == 4

    stay = nodes[STAY]
    assert (stay["verdict"], stay["metric"], stay["spread_db"]) == ("stationary", "snr", 0.75)
    assert [b["median"] for b in stay["buckets"]] == [-5.0, -5.5, -4.75, -5.25]
    assert (stay["caveat"], stay["role_hint"], stay["hops_used"]["values"]) == (None, None, [0])

    drift = nodes[DRIFT]
    assert (drift["verdict"], drift["spread_db"], drift["trend_db_per_h"]) == (
        "signal varying",
        3.25,
        1.07,
    )
    assert (drift["trend_change_db"], drift["drift_db"], drift["signal_confidence"]) == (
        3.22,  # 1.075 dB/h over 3 h
        3.25,
        "medium",
    )
    assert (stay["drift_db"], stay["signal_confidence"], stay["confidence"]) == (
        0.75,
        "high",
        "medium",
    )
    assert drift["caveat"].startswith("a change of a few dB over hours fits slow movement")
    assert (
        drift["caveat"] == meshmap.DRIFT_CAVEAT + "; fixed role: likely propagation (e.g. diurnal)"
    )
    assert (drift["role_hint"], drift["confidence"]) == ("fixed", "medium")

    mover = nodes[MOVER]
    assert (mover["signal_verdict"], mover["verdict"], mover["spread_db"]) == (
        "mobile",
        "signal varying",
        11.25,
    )
    hopper = nodes[HOPPER]
    assert (hopper["signal_verdict"], hopper["verdict"], hopper["basis"]) == (
        "drifting",
        "drifting",
        "signal+hops",
    )
    assert mover["caveat"] == meshmap.SIGNAL_ONLY_NOTE
    assert mover["evidence"][0] == (
        "bucket median SNR spans 11.25 dB (-14.25 to -3) over 3 buckets, trend -5.62 dB/h"
        " (11.25 dB across them)"
    )
    assert mover["signal_confidence"] == "low"
    assert "thin: 3 counted buckets, under 4" in mover["evidence"]

    few = nodes[FEW]
    assert (few["verdict"], few["spread_db"], few["trend_db_per_h"]) == ("unknown", None, None)
    assert [(b["n"], b["counted"]) for b in few["buckets"]] == [(4, True), (2, False)]
    assert few["evidence"][0] == "1 bucket(s) with at least 3 frames; need 2"
    assert few["signal_confidence"] is None
    assert r["thresholds"]["uncertain_band_db"] == [2.5, 4.0]
    assert r["thresholds"]["thin_below_buckets"] == 4
    assert [r["thresholds"][k] for k in ("trend_min_buckets", "trend_min_db", "trend_min_r2")] == [
        5,
        2.0,
        0.6,
    ]


@pytest.mark.parametrize(
    ("kw", "node", "verdict"),
    [
        ({"drift_last": -8.0}, DRIFT, "stationary"),
        ({"drift_last": -7.75}, DRIFT, "drifting"),
        ({"mover_last": -13.0}, MOVER, "drifting"),
        ({"mover_last": -13.25}, MOVER, "mobile"),
        ({"few_second": 3}, FEW, "stationary"),
        ({"few_second": 2}, FEW, "unknown"),
        ({"hopper_via": 3}, HOPPER, "drifting"),
        ({"hopper_via": 2}, HOPPER, "stationary"),
    ],
)
def test_mobility_thresholds_sit_where_the_docs_say(tmp_path, kw, node, verdict) -> None:
    """Guards each threshold from both sides: a 3.0 dB spread is still stationary and 3.25 dB
    drifting; 10.0 dB is still drifting and 10.25 dB mobile; an hour of 3 frames counts and
    one of 2 does not, for SNR and for the fewest hops alike. These are the signal's verdicts
    (`signal_verdict`), before a signal alone is held to drifting."""
    assert _mobility(tmp_path / "m.db", **kw)[node]["signal_verdict"] == verdict


BAND, FIELD_1198, FIELD_BD54, FLAT = 0x5A5A0008, 0x5A5A1198, 0x5A5ABD54, 0x5A5A0009


@pytest.mark.parametrize(
    ("medians", "verdict", "confidence"),
    [
        ([-10.0, -12.5, -12.5, -10.0], "stationary", "high"),
        ([-10.0, -12.75, -12.75, -10.0], "stationary", "medium"),
        ([-10.0, -14.0, -14.0, -10.0], "drifting", "medium"),
        ([-10.0, -14.25, -14.25, -10.0], "drifting", "high"),
        ([-10.0, -10.5, -10.0], "stationary", "low"),
        ([-10.0, -10.5, -10.5, -10.0], "stationary", "high"),
    ],
)
def test_mobility_confidence_band_and_thin_edges(tmp_path, medians, verdict, confidence) -> None:
    """Guards the confidence edges from both sides with no trend (the medians dip and come
    back): a 2.5 dB spread is a confident stationary and 2.75 dB a medium one; 4.0 dB is a
    medium drifting and 4.25 dB a confident one; three counted buckets are thin (low), four
    are not."""
    e = _mobility(tmp_path / "m.db", extra={BAND: medians})[BAND]
    assert (e["signal_verdict"], e["signal_confidence"], e["trend_change_db"]) == (
        verdict,
        confidence,
        0.0,
    )


def test_mobility_field_cases_a_trend_outweighs_scatter(tmp_path) -> None:
    """Pins the field cases that set the rules. bd54, its real hourly medians: a near-steady
    rise over 6 buckets (spread 3.0 dB, +0.56 dB/h, 2.8 dB across them, R² 0.839); its drift is
    not over 3 dB, but the consistent trend makes it drifting. 1198-like: 8 medians spread 3.25
    dB of scatter (+0.08 dB/h, R² 0.02): drifting by spread, medium confidence, as before.
    Flat but noisy: 7 medians alternating over 2.9 dB with no trend (R² 0): stationary."""
    nodes = _mobility(
        tmp_path / "m.db",
        extra={
            FIELD_BD54: [-16.75, -16.12, -14.75, -14.25, -14.75, -13.75],
            FIELD_1198: [-19.0, -16.75, -17.0, -19.5, -20.0, -17.0, -18.5, -16.75],
            FLAT: [-10.0, -12.9, -10.0, -12.9, -10.0, -12.9, -10.0],
        },
    )
    keys = (
        "spread_db",
        "trend_db_per_h",
        "trend_change_db",
        "trend_r2",
        "drift_db",
        "signal_verdict",
        "signal_confidence",
    )
    got = {num: tuple(nodes[num][k] for k in keys) for num in (FIELD_BD54, FIELD_1198, FLAT)}
    assert got == {
        FIELD_BD54: (3.0, 0.56, 2.8, 0.839, 3.0, "drifting", "medium"),
        FIELD_1198: (3.25, 0.08, 0.54, 0.02, 3.25, "drifting", "medium"),
        FLAT: (2.9, 0.0, 0.0, 0.0, 2.9, "stationary", "medium"),
    }
    assert "a consistent trend: 2.8 dB across 6 buckets, R² 0.839" in nodes[FIELD_BD54]["evidence"]
    assert nodes[FIELD_BD54]["caveat"].startswith("a change of a few dB over hours")


@pytest.mark.parametrize(
    ("medians", "verdict"),
    [
        ([-10.0, -9.25, -8.5, -7.75], "stationary"),  # 2.25 dB, R² 1, but 4 buckets
        ([-10.0, -9.5, -9.0, -8.5, -8.0], "drifting"),  # 5 buckets, 2.0 dB, R² 1
        ([-10.0, -9.5625, -9.125, -8.6875, -8.25], "stationary"),  # 1.75 dB
        ([-10.0, -10.0, -9.75, -9.75, -7.5], "drifting"),  # 2.1 dB, R² 0.602
        ([-10.0, -9.75, -9.5, -9.75, -7.5], "stationary"),  # 2.0 dB, R² 0.599
    ],
)
def test_a_consistent_trend_needs_five_buckets_two_db_and_a_good_fit(
    tmp_path, medians, verdict
) -> None:
    """Guards each threshold of the trend rule from both sides, every series within 3 dB of
    spread: 4 counted buckets are too few and 5 enough; 2.0 dB across them is enough and 1.75
    dB not; an R² of 0.602 is enough and 0.599 not."""
    assert _mobility(tmp_path / "m.db", extra={BAND: medians})[BAND]["signal_verdict"] == verdict


def test_a_saturated_link_is_judged_on_rssi(tmp_path) -> None:
    """Guards the saturated case: SAT's hourly median SNR moves 4 dB (+6 to +10), which would
    be drifting, but above 5 dB SNR no longer tracks signal strength; its RSSI holds within
    1 dB, so it is stationary on RSSI. Its CLIENT_BASE role is reported as a fixed hint."""
    sat = _mobility(tmp_path / "m.db")[SAT]
    assert (sat["verdict"], sat["metric"], sat["saturated"], sat["spread_db"]) == (
        "stationary",
        "rssi",
        True,
        1.0,
    )
    assert [b["median"] for b in sat["buckets"]] == [-40.0, -41.0, -40.5, -40.0]
    assert "saturated: median SNR above 5 dB, so RSSI is used" in sat["evidence"]
    assert "role CLIENT_BASE suggests a fixed node" in sat["evidence"]
    assert sat["role_hint"] == "fixed"


def test_a_change_in_the_fewest_hops_makes_a_steady_node_drifting(tmp_path) -> None:
    """Guards the hops input: HOPPER's SNR holds at -6 dB, but its own packets came direct in
    hours 0-1 and only via STAY in hours 2-3. That is drifting, with the caveat that a fixed
    node's path changes too; its relays list both ways in. STAY, heard relaying HOPPER's
    packets, keeps one hop count and stays stationary."""
    nodes = _mobility(tmp_path / "m.db")
    hopper = nodes[HOPPER]
    assert (hopper["verdict"], hopper["spread_db"]) == ("drifting", 0.0)
    assert hopper["signal_confidence"] == "medium"
    assert hopper["hops_used"] == {
        "packets": 16,
        "values": [0, 1],
        "variance": 0.25,
        "fewest_per_bucket": [0, 0, 1, 1],
    }
    assert hopper["caveat"].startswith("the fewest hops its packets took changed")
    assert hopper["relays"] == [
        {"via": "direct", "copies": 8},
        {"via": "!5a5a0001", "copies": 8},
    ]
    assert hopper["frames"] == 16  # 8 of its own, 8 relays of STAY's packets
    assert nodes[STAY]["hops_used"]["fewest_per_bucket"] == [0, 0, 0, 0]


def test_a_node_gone_quiet_that_still_heard_us_says_so(tmp_path) -> None:
    """Guards the silence evidence: SILENT was last heard two hours before the window's end,
    yet our traceroute an hour before the end shows it heard us at -13 dB. Its verdict still
    rests on the hours it was heard. STAY heard us too, but before its last frame: nothing to
    say."""
    nodes = _mobility(tmp_path / "m.db")
    silent = nodes[SILENT]
    assert (silent["verdict"], silent["silent_h"]) == ("stationary", 2.0)
    assert "not heard for 2 h before the window's end" in silent["evidence"]
    assert silent["heard_us_after"] == {"rx_time_ms": T0 + H0 + 3 * H_MS + 30_000, "snr_db": -13.0}
    assert silent["evidence"][-1].startswith("it heard us at -13 dB in a traceroute at")
    assert nodes[STAY]["heard_us_after"] is None


def _fix(
    hour: int, num: int, pid: int, north: int = 0, bits=None, source=2, speed=None, ahead_s=None
):
    """A position row in `hour` of the mobility capture, `north` 1e-7 degree north of L; with
    `ahead_s`, its fix time that many seconds after we received it."""
    dt = H0 + hour * H_MS + 5000
    row = (dt, num, pid, L + north, L, bits, source, speed)
    return row if ahead_s is None else (*row, (T0 + dt) // 1000 + ahead_s)


@pytest.mark.parametrize(
    ("kw", "node", "verdict", "basis", "signal", "confidence"),
    [
        # Two full-precision fixes 1112 m apart: mobile, though its SNR holds.
        (
            {"positions": [_fix(0, STAY, 1), _fix(2, STAY, 2, 100_000)]},
            STAY,
            "mobile",
            "position",
            "stationary",
            "high",
        ),
        # So is DRIFT, whose drifting signal has only medium confidence.
        (
            {"positions": [_fix(0, DRIFT, 1), _fix(2, DRIFT, 2, 100_000)]},
            DRIFT,
            "mobile",
            "position",
            "drifting",
            "high",
        ),
        # At 16 bits each fix is within 515.3 m: 1060.6 m with the 30 m slack is no movement,
        # and fixes that coarse cannot be the basis: the signal decides, at most medium...
        (
            {"positions": [_fix(0, STAY, 1, 0, 16), _fix(2, STAY, 2, 95_000, 16)]},
            STAY,
            "stationary",
            "signal",
            "stationary",
            "medium",
        ),
        # ...and 1067.5 m is movement.
        (
            {"positions": [_fix(0, STAY, 1, 0, 16), _fix(2, STAY, 2, 96_000, 16)]},
            STAY,
            "mobile",
            "position",
            "stationary",
            "high",
        ),
        # Full-precision fixes, or 17 bits, that agree with a steady signal: a confident
        # stationary...
        (
            {"positions": [_fix(0, STAY, 1, 0, 17), _fix(2, STAY, 2, 0, 17)]},
            STAY,
            "stationary",
            "position",
            "stationary",
            "high",
        ),
        (
            {"positions": [_fix(0, STAY, 1), _fix(2, STAY, 2)]},
            STAY,
            "stationary",
            "position",
            "stationary",
            "high",
        ),
        # ...but not when the signal disagrees: DRIFT's SNR drifts. At 16 bits its fixes cannot
        # be the basis, and the ROUTER's drifting signal alone is signal varying.
        (
            {"positions": [_fix(0, DRIFT, 1), _fix(3, DRIFT, 2)]},
            DRIFT,
            "stationary",
            "position",
            "drifting",
            "medium",
        ),
        (
            {"positions": [_fix(0, DRIFT, 1, 0, 16), _fix(3, DRIFT, 2, 0, 16)]},
            DRIFT,
            "signal varying",
            "signal",
            "drifting",
            "medium",
        ),
        # One fix with a ground speed: too few fixes to sustain it, so the signal decides alone,
        # the speed ignored.
        (
            {"positions": [_fix(1, STAY, 1, speed=3)]},
            STAY,
            "stationary",
            "signal",
            "stationary",
            "medium",
        ),
        # A position set by hand settles an unknown...
        (
            {"nodedb_positions": {FEW: (L, L, 5, 1, 1, None)}},
            FEW,
            "stationary",
            "location_source",
            "unknown",
            "medium",
        ),
        (
            {"nodedb_positions": {FEW: (L, L, 5, 1, 2, None)}},
            FEW,
            "unknown",
            "signal",
            "unknown",
            None,
        ),
        # ...but not a signal that says mobile, which alone is signal varying.
        (
            {"nodedb_positions": {MOVER: (L, L, 5, 1, 1, None)}},
            MOVER,
            "signal varying",
            "location_source",
            "mobile",
            "low",
        ),
    ],
)
def test_positions_overrule_the_signal_verdict(
    tmp_path, kw, node, verdict, basis, signal, confidence
) -> None:
    """Guards the position rules, strongest first, each from both sides: fixes further apart
    than their uncertainties plus 30 m are mobile (high confidence), at any precision; fixes
    that agree are stationary at their precision, but only finer than 16 bits, and high
    confidence only when the signal agrees; a LOC_MANUAL position is stationary unless the
    signal says mobile (medium confidence, low on a low-confidence signal); otherwise the
    signal decides, at most medium. A ground speed from one fix is ignored (basis signal)."""
    e = _mobility(tmp_path / "m.db", **kw)[node]
    assert (e["verdict"], e["basis"], e["signal_verdict"], e["confidence"]) == (
        verdict,
        basis,
        signal,
        confidence,
    )


NONFLAT = [-10.0, -12.5, -12.5, -10.0]  # 2.5 dB, R² 0: stationary, high, not flat
STILL = [-10.0, -10.5, -10.5, -10.0]  # 0.5 dB, R² 0, 4 buckets: flat


@pytest.mark.parametrize(
    ("node", "medians", "speeds", "verdict", "basis", "confidence"),
    [
        # A sustained speed (median 2 m/s over 4 fixes) and a signal that is not flat: drifting,
        # never above medium...
        (BAND, NONFLAT, [2, 2, 2, 2], "drifting", "speed", "medium"),
        # ...but a flat signal wins: the fixes agree, stationary.
        (BAND, STILL, [2, 2, 2, 2], "stationary", "position", "high"),
        # Fewer than 3 fixes reporting a speed: ignored. Three are enough.
        (BAND, NONFLAT, [2, 3], "stationary", "position", "high"),
        (BAND, NONFLAT, [2, 3, 2], "drifting", "speed", "medium"),
        # A median of 1 m/s is not sustained; 1.5 m/s is.
        (BAND, NONFLAT, [0, 1, 1, 2], "stationary", "position", "high"),
        (BAND, NONFLAT, [1, 1, 2, 2], "drifting", "speed", "medium"),
        # Flat up to 2.0 dB of drift, not 2.25 dB.
        (BAND, [-10.0, -12.0, -12.0, -10.0], [2, 2, 2, 2], "stationary", "position", "high"),
        (BAND, [-10.0, -12.25, -12.25, -10.0], [2, 2, 2, 2], "drifting", "speed", "medium"),
        # Flat below an R² of 0.3 (0.298), not at it (0.3).
        (
            BAND,
            [-10.0, -10.75, -11.0, -10.0, -11.5],
            [2, 2, 2, 2],
            "stationary",
            "position",
            "high",
        ),
        (
            BAND,
            [-10.0, -10.0, -10.0, -11.0, -10.25],
            [2, 2, 2, 2],
            "drifting",
            "speed",
            "medium",
        ),
        # Flat from 4 counted buckets, not 3; the thin signal's low confidence carries over.
        (BAND, [-10.0, -10.5, -10.0], [2, 2, 2], "drifting", "speed", "low"),
        # A medium signal gives a medium speed verdict; an unknown one a low one.
        (BAND, [-10.0, -12.75, -12.75, -10.0], [2, 2, 2, 2], "drifting", "speed", "medium"),
        (FEW, None, [2, 2, 2], "drifting", "speed", "low"),
        # A ground speed never makes a node mobile: MOVER is mobile by its signal.
        (MOVER, None, [2, 2, 2], "mobile", "signal+speed", "low"),
    ],
)
def test_a_ground_speed_counts_only_when_sustained_and_the_signal_is_not_flat(
    tmp_path, node, medians, speeds, verdict, basis, confidence
) -> None:
    """Guards the ground-speed rules from both sides, every fix full precision at one spot: a
    speed counts only as a median above 1 m/s over at least 3 fixes, and only when the signal
    is not flat (at least 4 counted buckets, R² under 0.3 and drift_db at most 2 dB); it then
    makes a node drifting, at most medium confidence (low on a low or unknown signal), and
    never mobile. Otherwise the fixes agree and the node is stationary."""
    positions = [_fix(h, node, 900 + h, speed=v) for h, v in enumerate(speeds)]
    kw = {"extra": {BAND: medians}} if medians else {}
    e = _mobility(tmp_path / "m.db", positions=positions, **kw)[node]
    assert (e["verdict"], e["basis"], e["confidence"]) == (verdict, basis, confidence)
    assert e["position"]["speed_fixes"] == len(speeds)


def test_ground_speed_evidence_says_why_it_counted_or_not(tmp_path) -> None:
    """Guards what the speed rules say: a sustained speed gives its maximum and median over the
    fixes that report one (not a fix without) and the caveat that a still GPS reports speed
    too; one from too few fixes says it was ignored and why. Speeds of 0 on a flat signal are
    no jitter."""
    sustained = _mobility(
        tmp_path / "a.db",
        extra={BAND: NONFLAT},
        positions=[_fix(h, BAND, 900 + h, speed=v) for h, v in enumerate([3, 2, 2, 1, None])],
    )[BAND]
    assert (sustained["position"]["fixes"], sustained["position"]["speed_fixes"]) == (5, 4)
    assert sustained["evidence"][0] == "ground speed up to 3 m/s, median 2 m/s over 4 fixes"
    assert sustained["caveat"] == (
        "it reported a ground speed up to 3 m/s, median 2 m/s over 4 fixes, but its fixes agree"
        " to ±0 m (full precision); a still GPS can report a speed"
    )
    assert (
        sustained["position"]["max_ground_speed"],
        sustained["position"]["median_ground_speed"],
    ) == (3, 2.0)
    few = _mobility(
        tmp_path / "b.db",
        extra={BAND: NONFLAT},
        positions=[_fix(0, BAND, 900, speed=2), _fix(1, BAND, 901, speed=3)],
    )[BAND]
    assert few["evidence"][1] == (
        "ground speed up to 3 m/s, median 2.5 m/s over 2 fixes: ignored, not a median above 1"
        " m/s over at least 3 fixes"
    )
    assert few["evidence"][0].startswith("its 2 fixes agree within their precision")
    lone = _mobility(
        tmp_path / "d.db", extra={BAND: NONFLAT}, positions=[_fix(0, BAND, 900, speed=2)]
    )[BAND]
    assert lone["evidence"][0].endswith(": ignored, not a median above 1 m/s over at least 3 fixes")
    assert (lone["verdict"], lone["basis"]) == (lone["signal_verdict"], "signal")
    still = _mobility(
        tmp_path / "c.db",
        extra={BAND: STILL},
        positions=[_fix(h, BAND, 900 + h, speed=0) for h in range(3)],
    )[BAND]
    assert still["signal_flat"] is True
    assert not [line for line in still["evidence"] if "speed" in line]


MOB_3708 = 0x5A5A3708
# 3708's real RSSI: 11 hourly medians within 2 dB, trend +0.03 dB/h, R² 0.015.
RSSI_3708 = [-80, -80, -79, -79, -79, -79, -78, -78, -79, -80, -80]


def test_field_case_3708_gps_jitter_on_a_flat_signal_is_stationary(tmp_path) -> None:
    """Pins field case 3708, a node its owner confirms is stationary that read drifting (high)
    on precision-13 position packets reporting up to 3 m/s. Its RSSI is flat (11 buckets, 2 dB,
    R² 0.015), so the speeds are GPS jitter: stationary, with the jitter note giving the
    maximum and median speed. A 13-bit cell cannot show movement and the speeds were set
    aside, so the signal alone decides: medium confidence, with the precision note as the
    caveat."""
    e = _mobility(
        tmp_path / "m.db",
        extra_rssi={MOB_3708: RSSI_3708},
        positions=[
            _fix(h, MOB_3708, 900 + h, 0, 13, speed=v)
            for h, v in zip((0, 2, 4, 6, 8), [3, 2, 0, 2, 1], strict=True)
        ],
    )[MOB_3708]
    keys = ("metric", "spread_db", "trend_db_per_h", "trend_r2", "drift_db", "signal_flat")
    assert tuple(e[k] for k in keys) == ("rssi", 2.0, 0.03, 0.015, 2.0, True)
    assert (e["verdict"], e["basis"], e["confidence"]) == ("stationary", "signal", "medium")
    assert e["signal_confidence"] == "high"
    assert e["evidence"][0] == (
        "GPS speed reports inconsistent with a flat signal (likely jitter): up to 3 m/s, median"
        " 2 m/s over 5 fixes"
    )
    assert e["evidence"][-1] == "its 5 fixes agree within ±4122.2 m (precision 13 bits)"
    assert not [line for line in e["evidence"] if line.startswith("precision")]
    assert e["caveat"] == (
        "precision 13 bits: its position cannot show movement within its ±4122.2 m cell; below"
        " that, ground speed is the only position input, and the least reliable"
    )


MOB_D8AC = 0x5A5AD8AC
# d8ac's shape on the Pi: a CLIENT with no position, RSSI spread 7 dB over 14 buckets.
RSSI_D8AC = [-90, -88, -92, -95, -91, -89, -93, -94, -90, -88, -91, -92, -89, -90]
# 3708's later shape: RSSI spread 4 dB over 14 buckets, 11 precision-13 fixes whose ground
# speeds have a median of 0 m/s.
RSSI_3708_LATER = [-80, -79, -81, -83, -80, -79, -82, -80, -81, -79, -83, -80, -82, -81]


def test_a_signal_change_alone_is_signal_varying_at_medium(tmp_path) -> None:
    """Pins the Pi's d8ac and later 3708. d8ac, a CLIENT with no position and a 7 dB RSSI
    spread over 14 buckets (a confident drifting signal), read DRIFTING (high): it is signal
    varying, at most medium, whatever the role. 3708's 4 dB spread with ground speeds of median
    0 m/s over 11 fixes read DRIFTING by signal+speed: the speeds were ignored, so the basis is
    the signal alone."""
    nodes = _mobility(
        tmp_path / "m.db",
        extra_rssi={MOB_D8AC: RSSI_D8AC, MOB_3708: RSSI_3708_LATER},
        positions=[
            _fix(h, MOB_3708, 900 + h, 0, 13, speed=v)
            for h, v in enumerate([0, 0, 0, 0, 0, 0, 1, 2, 0, 3, 0])
        ],
    )
    d8ac, n3708 = nodes[MOB_D8AC], nodes[MOB_3708]
    assert (d8ac["spread_db"], len(d8ac["buckets"]), d8ac["role_name"]) == (7.0, 14, "CLIENT")
    assert (d8ac["signal_verdict"], d8ac["signal_confidence"]) == ("drifting", "high")
    assert (d8ac["verdict"], d8ac["basis"], d8ac["confidence"]) == (
        "signal varying",
        "signal",
        "medium",
    )
    assert d8ac["caveat"] == meshmap.DRIFT_CAVEAT
    assert (n3708["spread_db"], n3708["position"]["speed_fixes"]) == (4.0, 11)
    assert n3708["evidence"][0] == (
        "ground speed up to 3 m/s, median 0 m/s over 11 fixes: ignored, not a median above 1 m/s"
        " over at least 3 fixes"
    )
    assert (n3708["verdict"], n3708["basis"], n3708["confidence"]) == (
        "signal varying",
        "signal",
        "medium",
    )


BASE_LIKE = 0x5A5A0B5E
# base's live hourly medians, 09:00-17:00Z: -19.5 dB rising to -14.0 dB, R² 0.882.
BASE_MEDIANS = [-19.5, -19.0, -19.25, -16.5, -16.5, -15.0, -16.25, -14.5, -14.0]


@pytest.mark.parametrize(
    ("role", "confidence", "note"),
    [(ROLE_ROUTER, "medium", True), (ROLE_CLIENT, "medium", False)],
)
def test_a_fixed_role_drifting_by_signal_is_likely_propagation(
    tmp_path, role, confidence, note
) -> None:
    """Guards the fixed-role note from both sides with base's live trend (-19.5 to -14.0 dB
    over 9 hours, R² 0.882), a confident drifting signal: as a ROUTER it is signal varying at
    medium confidence with the note that propagation (e.g. diurnal) is likely; from a CLIENT
    it is signal varying at medium too (the signal alone decides), with no such note."""
    e = _mobility(tmp_path / "m.db", extra={BASE_LIKE: BASE_MEDIANS}, roles={BASE_LIKE: role})[
        BASE_LIKE
    ]
    assert (e["trend_r2"], e["verdict"], e["basis"]) == (0.882, "signal varying", "signal")
    assert (e["signal_confidence"], e["confidence"]) == ("high", confidence)
    assert e["caveat"].endswith("; fixed role: likely propagation (e.g. diurnal)") is note


# base's real shape as the field check read it: 7 hourly buckets, -19.5 rising to -8.5 dB
# (11 dB), trend +1.62 dB/h.
BASE_SHAPE = [-19.5, -17.0, -16.0, -15.0, -13.75, -12.0, -8.5]


@pytest.mark.parametrize(
    ("role", "note"),
    [(ROLE_ROUTER, meshmap.FIXED_ROLE_NOTE), (ROLE_CLIENT, meshmap.SIGNAL_ONLY_NOTE)],
)
def test_a_signal_alone_never_makes_a_node_mobile(tmp_path, role, note) -> None:
    """Pins the field check of base, a ROUTER that read mobile by signal (high) on an 11 dB
    rise over 7 buckets at +1.62 dB/h with no position or hop change behind it: signal varying
    at medium confidence with the note that propagation is likely. The same signal from a
    CLIENT reads the same way, with the note that a signal alone is not movement, while its
    signal verdict still reads mobile (high)."""
    e = _mobility(tmp_path / "m.db", extra={BASE_LIKE: BASE_SHAPE}, roles={BASE_LIKE: role})[
        BASE_LIKE
    ]
    assert (e["spread_db"], e["trend_db_per_h"], len(e["buckets"])) == (11.0, 1.62, 7)
    assert (e["signal_verdict"], e["signal_confidence"]) == ("mobile", "high")
    assert (e["verdict"], e["basis"], e["confidence"]) == ("signal varying", "signal", "medium")
    assert e["caveat"].endswith(note)
    assert (meshmap.FIXED_ROLE_NOTE in e["caveat"]) is (role == ROLE_ROUTER)


def test_a_hop_change_or_a_speed_backs_a_mobile_signal(tmp_path) -> None:
    """Guards what may still say mobile without a fix that moved: an 11.25 dB fall whose
    fewest hops also changed stays mobile at the signal's confidence (high), by signal+hops;
    base's rise from
    a CLIENT reporting a sustained ground speed is mobile, capped at medium."""
    hop = _mobility(tmp_path / "a.db", hopper_snr=(-3.0, -6.0, -9.0, -14.25))[HOPPER]
    assert hop["evidence"][-1] == "fewest hops per bucket: [0, 0, 1, 1]"
    assert (hop["verdict"], hop["basis"], hop["confidence"]) == ("mobile", "signal+hops", "high")
    assert hop["caveat"] is None
    speed = _mobility(
        tmp_path / "b.db",
        extra={BASE_LIKE: BASE_SHAPE},
        positions=[_fix(h, BASE_LIKE, 900 + h, speed=3) for h in range(4)],
    )[BASE_LIKE]
    assert (speed["verdict"], speed["basis"], speed["confidence"]) == (
        "mobile",
        "signal+speed",
        "medium",
    )


def test_position_evidence_names_the_distance_and_the_precision(tmp_path) -> None:
    """Guards what the position rules say: the distance moved against what precision allows,
    the precision a stationary verdict holds to, and the caveats when position and signal
    disagree."""
    moved = _mobility(
        tmp_path / "a.db", positions=[_fix(0, STAY, 1, 0, 16), _fix(2, STAY, 2, 96_000, 16)]
    )[STAY]
    assert {k: moved["position"][k] for k in ("fixes", "moved_m", "allowed_m")} == {
        "fixes": 2,
        "moved_m": 1067.5,
        "allowed_m": 1060.6,
    }
    assert moved["evidence"][0].startswith("moved 1067 m between fixes at")
    assert moved["position"]["latest"]["latitude"] == 0.5096
    assert (moved["basis"], moved["caveat"]) == ("position", None)
    router = _mobility(
        tmp_path / "r.db", positions=[_fix(0, DRIFT, 1), _fix(2, DRIFT, 2, 100_000)]
    )[DRIFT]
    assert (router["verdict"], router["caveat"]) == (
        "mobile",
        "its role (ROUTER) suggests a fixed node",
    )
    still = _mobility(
        tmp_path / "b.db", positions=[_fix(0, DRIFT, 1, 0, 16), _fix(3, DRIFT, 2, 0, 16)]
    )[DRIFT]
    assert (still["verdict"], still["basis"]) == ("signal varying", "signal")
    assert still["evidence"][-1] == "its 2 fixes agree within ±515.3 m (precision 16 bits)"
    assert still["caveat"].endswith(
        "; precision 16 bits: its position cannot show movement within its ±515.3 m cell; below"
        " that, ground speed is the only position input, and the least reliable; fixed role:"
        " likely propagation (e.g. diurnal)"
    )
    manual = _mobility(tmp_path / "c.db", nodedb_positions={MOVER: (L, L, 5, 1, 1, None)})[MOVER]
    assert manual["caveat"] == (
        f"its position is set by hand (LOC_MANUAL), a sign it is fixed; {meshmap.SIGNAL_ONLY_NOTE}"
    )
    assert manual["position"]["latest"]["source"] == "nodedb"
    assert _mobility(tmp_path / "d.db")[STAY]["position"] is None


# ---------- declared-fixed nodes ------------------------------------------------


def _known(tmp_path: Path, content: str) -> None:
    (tmp_path / meshmap.KNOWN_FILE).write_text(content, encoding="utf-8")


DECLARED_DRIFT = "declared fixed; SNR varied 3.25 dB over 3.05 h: propagation variation"


def test_a_node_declared_fixed_by_parameter_reads_fixed(tmp_path) -> None:
    """Guards known_fixed: DRIFT (a 3.25 dB signal change) declared by the caller reads fixed
    (declared), its change reported as propagation variation, never drift or movement; its
    evidence and signal fields stay. No file beside the database is fine."""
    with meshmap.open_db(_mobility_db(tmp_path / "m.db")) as db:
        r = db.mobility(known_fixed=["!5a5a0002"])
    drift = _by(r["nodes"], "nodenum")[DRIFT]
    assert (drift["verdict"], drift["basis"], drift["confidence"]) == (
        "fixed (declared)",
        "declared",
        "high",
    )
    assert drift["caveat"] == DECLARED_DRIFT
    assert not any(w in drift["caveat"] for w in ("drift", "mov"))
    assert drift["declared_fixed"] == {"note": None, "source": "parameter"}
    assert drift["evidence"][0].startswith("bucket median SNR spans 3.25 dB")
    assert (drift["signal_verdict"], drift["spread_db"]) == ("drifting", 3.25)
    assert r["known_file_found"] is False
    assert r["known_file"] == str(tmp_path / "meshmap-known.json")
    assert r["known_fixed"] == [
        {"id": "!5a5a0002", "nodenum": DRIFT, "note": None, "source": "parameter", "heard": True}
    ]
    assert _by(r["nodes"], "nodenum")[STAY]["declared_fixed"] is None


def test_a_node_declared_fixed_in_the_file_carries_its_note(tmp_path) -> None:
    """Guards meshmap-known.json: MOVER (11.25 dB) declared in the file reads fixed (declared)
    with the file's note; a declared node never heard is listed as not heard."""
    _known(tmp_path, '{"!5a5a0003": "permanent install", "0x0a0a0a0a": "on the roof"}')
    with meshmap.open_db(_mobility_db(tmp_path / "m.db")) as db:
        r = db.mobility()
    mover = _by(r["nodes"], "nodenum")[MOVER]
    assert (mover["verdict"], mover["declared_fixed"]) == (
        "fixed (declared)",
        {"note": "permanent install", "source": "file"},
    )
    assert mover["caveat"] == (
        "declared fixed (permanent install); SNR varied 11.25 dB over 2.05 h: propagation variation"
    )
    assert r["known_file_found"] is True
    assert [(k["id"], k["heard"]) for k in r["known_fixed"]] == [
        ("!0a0a0a0a", False),
        ("!5a5a0003", True),
    ]


def test_the_known_file_and_the_parameter_merge(tmp_path) -> None:
    """Guards the merge: the file declares MOVER, the parameter DRIFT and MOVER; both read
    fixed (declared), MOVER from both sources with the file's note."""
    _known(tmp_path, '{"!5a5a0003": "permanent install"}')
    with meshmap.open_db(_mobility_db(tmp_path / "m.db")) as db:
        r = db.mobility(known_fixed=[DRIFT, "!5a5a0003"])
    nodes = _by(r["nodes"], "nodenum")
    assert nodes[DRIFT]["declared_fixed"] == {"note": None, "source": "parameter"}
    assert nodes[MOVER]["declared_fixed"] == {
        "note": "permanent install",
        "source": "file+parameter",
    }
    assert {n["nodenum"] for n in r["nodes"] if n["verdict"] == "fixed (declared)"} == {
        DRIFT,
        MOVER,
    }
    assert [n["verdict"] for n in r["nodes"]][-3:] == [
        "fixed (declared)",
        "fixed (declared)",
        "unknown",
    ]


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("{not json", "is not valid JSON"),
        ('["!5a5a0002"]', "must be a JSON object of node id to note"),
        ('{"!5a5a0002": 1}', "must be a JSON object of node id to note"),
        ('{"base": "roof"}', "meshmap-known.json: not a node number: 'base'"),
    ],
)
def test_a_malformed_known_file_is_refused(tmp_path, content, message) -> None:
    _known(tmp_path, content)
    with (
        meshmap.open_db(_mobility_db(tmp_path / "m.db")) as db,
        pytest.raises(meshmap.MeshMapError, match=re.escape(message)),
    ):
        db.mobility()


def test_a_declared_node_on_rssi_reports_its_rssi_variation(tmp_path) -> None:
    """Guards the unit of the variation line: 3708, judged on RSSI (its SNR saturated), reads
    RSSI varied, not SNR."""
    with meshmap.open_db(_mobility_db(tmp_path / "m.db", extra_rssi={MOB_3708: RSSI_3708})) as db:
        e = _by(db.mobility(known_fixed=[MOB_3708])["nodes"], "nodenum")[MOB_3708]
    assert e["caveat"] == "declared fixed; RSSI varied 2 dB over 10.05 h: propagation variation"


def test_mobility_tool_takes_known_fixed(server, tmp_path) -> None:
    """Guards meshmap_mobility's known_fixed argument through the tool."""
    db = _mobility_db(tmp_path / "m.db")
    result = _call(server, "meshmap_mobility", {"db": str(db), "known_fixed": ["!5a5a0002"]})
    assert result.is_error is False, result.content
    r = result.structured_content
    assert [k["id"] for k in r["known_fixed"]] == ["!5a5a0002"]
    assert _by(r["nodes"], "nodenum")[DRIFT]["verdict"] == "fixed (declared)"


REF, CORR, UNCORR, SHORT = 0x5A5A0E01, 0x5A5A0E02, 0x5A5A0E03, 0x5A5A0E04
CLOSE, LOOSE = 0x5A5A0E05, 0x5A5A0E06
# REF, declared fixed, dips 4 dB and recovers over 5 buckets; CORR follows it 5 dB higher
# (r = 1); CLOSE dips a bucket early (r = 0.76, over the 0.7 floor); LOOSE dips twice
# (r = 0.6, under it); UNCORR swings every other bucket (r = 0.22); SHORT follows it for 5,
# but sends 2 frames in the last two, too few to count, so they share only 3.
REF_MEDIANS = [-10.0, -12.0, -14.0, -12.0, -10.0]


def test_a_node_that_moves_with_a_declared_fixed_one_cites_it(tmp_path) -> None:
    """Guards declared-fixed nodes as reference links: CORR's medians rise and fall with REF's
    (r = 1 over 5 shared buckets), so its likely-propagation caveat cites REF, as does CLOSE's
    (r 0.76); LOOSE (r 0.6), UNCORR (r 0.22) and SHORT (3 counted shared buckets, under 4)
    cite nothing. All of them stay signal varying."""
    nodes = _mobility(
        tmp_path / "m.db",
        extra={
            REF: REF_MEDIANS,
            CORR: [-5.0, -7.0, -9.0, -7.0, -5.0],
            UNCORR: [-5.0, -9.0, -5.0, -9.0, -5.0],
            SHORT: [-5.0, -7.0, -9.0, (-7.0, 2), (-5.0, 2)],
            CLOSE: [-5.0, -9.0, -9.0, -5.0, -5.0],
            LOOSE: [-5.0, -9.0, -7.0, -9.0, -5.0],
        },
        known_fixed=[REF],
    )
    corr = nodes[CORR]
    assert corr["moves_with"] == [{"id": "!5a5a0e01", "r": 1.0, "shared_buckets": 5}]
    assert corr["caveat"].endswith(
        "; likely propagation: moves with !5a5a0e01 (declared fixed), r=1"
    )
    assert (corr["verdict"], corr["confidence"]) == ("signal varying", "medium")
    assert nodes[CLOSE]["moves_with"] == [{"id": "!5a5a0e01", "r": 0.76, "shared_buckets": 5}]
    assert nodes[CLOSE]["caveat"].endswith("moves with !5a5a0e01 (declared fixed), r=0.76")
    for num in (UNCORR, SHORT, LOOSE):
        assert nodes[num]["moves_with"] == []
        assert "moves with" not in (nodes[num]["caveat"] or "")
        assert nodes[num]["verdict"] == "signal varying"
    assert nodes[REF]["moves_with"] == []


def test_moving_with_a_declared_node_lowers_a_hop_backed_verdict(tmp_path) -> None:
    """Guards the confidence rule: HOPPER, drifting at high confidence on a 6 dB swing backed by
    its hop change, moves with REF over 4 shared buckets (r 1), so its confidence drops to
    medium; without the declaration it stays high. It never rises."""
    kw = {"extra": {REF: REF_MEDIANS}, "hopper_snr": (-5.0, -8.0, -11.0, -8.0)}
    plain = _mobility(tmp_path / "a.db", **kw)[HOPPER]
    cited = _mobility(tmp_path / "b.db", known_fixed=[REF], **kw)[HOPPER]
    assert (plain["verdict"], plain["basis"], plain["confidence"]) == (
        "drifting",
        "signal+hops",
        "high",
    )
    assert (cited["verdict"], cited["confidence"]) == ("drifting", "medium")
    assert cited["moves_with"] == [{"id": "!5a5a0e01", "r": 1.0, "shared_buckets": 4}]


def test_a_node_its_fixes_show_moving_cites_no_declared_node(tmp_path) -> None:
    """Guards position over correlation: DRIFT's fixes are 1112 m apart, so it is mobile on its
    position at high confidence; though its SNR rises with REF's (r = 1), it cites nothing and
    keeps its confidence, because the fixes, not the signal, decided it."""
    nodes = _mobility(
        tmp_path / "p.db",
        extra={REF: [-16.0, -15.0, -14.0, -12.75]},
        positions=[_fix(0, DRIFT, 1), _fix(2, DRIFT, 2, 100_000)],
        known_fixed=[REF],
    )
    drift = nodes[DRIFT]
    assert (drift["verdict"], drift["basis"], drift["confidence"]) == ("mobile", "position", "high")
    assert drift["moves_with"] == []


def test_cli_declares_nodes_fixed(tmp_path, capsys) -> None:
    """Guards `meshmap mobility --known-fixed`: comma-separated and repeatable, listed first,
    and each declared node's line reads FIXED (DECLARED) with its propagation caveat."""
    from meshtastic_mcp import __main__ as cli

    db = str(_mobility_db(tmp_path / "m.db"))
    with pytest.raises(SystemExit) as exit_:
        cli.main(
            [
                *("meshmap", "mobility", "--db", db),
                *("--known-fixed", "!5a5a0002,!0a0a0a0a", "--known-fixed", "!5a5a0003"),
            ]
        )
    assert exit_.value.code == 0
    out = capsys.readouterr().out
    assert "  declared fixed: !0a0a0a0a (not heard), !5a5a0002, !5a5a0003\n" in out
    assert "!5a5a0002           FIXED (DECLARED) by declared (high confidence)" in out
    assert f"    caveat: {DECLARED_DRIFT}\n" in out


def test_cli_prints_mobility_verdicts_with_evidence_and_caveat(tmp_path, capsys) -> None:
    """Guards `meshmap mobility`: one line per node with its verdict and its confidence,
    whatever decided it, then its evidence and caveat."""
    from meshtastic_mcp import __main__ as cli

    db = _mobility_db(tmp_path / "m.db")
    with pytest.raises(SystemExit) as exit_:
        cli.main(["meshmap", "mobility", "--db", str(db)])
    assert exit_.value.code == 0
    out = capsys.readouterr().out
    assert (
        "!5a5a0002           SIGNAL VARYING   by signal (medium confidence)  snr spread 3.25 dB"
        "  frames 16  covered 3.05 h  ROUTER" in out
    )
    assert (
        "!5a5a0003           SIGNAL VARYING   by signal (low confidence)  snr spread 11.25 dB"
        in out
    )
    assert (
        "!5a5a0006           DRIFTING         by signal+hops (medium confidence)  snr spread 0 dB"
        in out
    )
    assert f"    caveat: {meshmap.SIGNAL_ONLY_NOTE}" in out
    assert "    caveat: a change of a few dB over hours fits slow movement" in out
    assert "!5a5a0004           UNKNOWN          by signal  snr spread -" in out
    db = _mobility_db(
        tmp_path / "s.db",
        extra={BAND: NONFLAT},
        positions=[_fix(h, BAND, 900 + h, speed=2) for h in range(4)],
    )
    with pytest.raises(SystemExit):
        cli.main(["meshmap", "mobility", "--db", str(db)])
    out = capsys.readouterr().out
    assert (
        "!5a5a0008           DRIFTING         by speed (medium confidence)  snr spread 2.5 dB"
        in out
    )


# ---------- via-MQTT copies ------------------------------------------------------
#
# Packets a gateway downlinked from MQTT and put on air, relayed to us over RF; every copy
# carries via_mqtt. A downlink gateway keeps the hop limit the uplink gateway published and
# rebroadcasts one hop down, so its own copy has at least one hop used: exactly one when the
# origin uplinked its own packet.
# - M1's MP1 (hop_start 5) mirrors field packet 0x8be33e42: via 0x54 (MQ_BD, hl 4), 0x7e
#   (MQ_BASE, hl 3), 0xf0 (hl 2), 0x98 and 0x08 (hl 1), then 0x54 again 17 s later at hl 4,
#   a re-injection. M2's MP3 mirrors 0x60f0adf8: hop_start 2, via 0x54 at hl 1. Both enter at
#   0x54 with one hop used, from two origins: MQ_BD is the gateway, high confidence.
# - M1's MP2 entered via 0xc7 (MQ_GW) with no hop used, non-standard, then via MQ_BD at hl 4.
#   MQ_GW's own 0x710 also came with no hop used. M3's 0x721 entered via 0xc7 with one hop
#   used: one gateway packet, medium confidence. M3 also sent 0x720 to us directly.
# - M4's 0x730 entered via 0x7e (MQ_BASE) with two hops used, and M5's 0x740 via 0xf0
#   (MQ_F0) with two: each the gateway or upstream of it, low confidence. NodeDB heard M4 over
#   RF, never M1, M2 or M5.
# - A's 0x700 is ordinary RF relayed by MQ_BD (a 200-byte frame); A's 0x701 came direct.
# - MQ_BASE heard our own traceroute request at -15 dB and sent nothing over RF but
#   via-MQTT copies.

M1, M2, M3, M4, M5 = 0x0A0B0C11, 0x0A0B0C12, 0x0A0B0C13, 0x0A0B0C14, 0x0A0B0C15
MQ_BD, MQ_BASE, MQ_F0 = 0x6600BD54, 0x6600007E, 0x6600AAF0
MQ_98, MQ_08, MQ_GW = 0x66000098, 0x66000008, 0x66FF00C7
MP1, MP2, MP3 = 0x8BE33E42, 0x8BE33E44, 0x60F0ADF8
BCAST = 0xFFFFFFFF
MQTT_FRAMES = [
    (0, M1, BCAST, MP1, 5, 4, 0x54, -12.75, -114, 90, 1, 1, 1),
    (300, M1, BCAST, MP1, 5, 3, 0x7E, -19.5, -121, 90, 1, 1, 1),
    (600, M1, BCAST, MP1, 5, 2, 0xF0, 6.0, -37, 90, 1, 1, 1),
    (900, M1, BCAST, MP1, 5, 1, 0x98, -7.75, -110, 90, 1, 1, 1),
    (1000, M1, BCAST, MP1, 5, 1, 0x08, 6.0, -31, 90, 1, 1, 1),
    (17000, M1, BCAST, MP1, 5, 4, 0x54, -12.5, -114, 90, 1, 1, 1),
    (60000, M1, BCAST, MP2, 5, 5, 0xC7, -9.0, -108, 90, 1, 1, 1),
    (60400, M1, BCAST, MP2, 5, 4, 0x54, -12.0, -113, 90, 1, 1, 1),
    (120000, M2, BCAST, MP3, 2, 1, 0x54, -12.25, -113, 90, 1, 1, 1),
    (180000, A, BCAST, 0x700, 3, 2, 0x54, -12.0, -112, 200, 1, 1, 0),
    (190000, A, BCAST, 0x701, 3, 3, 0x01, -3.0, -95, 90, 1, 1, 0),
    (220000, MQ_GW, BCAST, 0x710, 3, 3, 0xC7, -9.5, -108, 90, 1, 1, 1),
    (230000, M3, BCAST, 0x720, 3, 3, 0x13, -6.0, -100, 90, 1, 1, 0),
    (240000, M3, BCAST, 0x721, 3, 2, 0xC7, -9.25, -108, 90, 1, 1, 1),
    (250000, M4, BCAST, 0x730, 3, 1, 0x7E, -19.25, -120, 90, 1, 1, 1),
    (300000, M5, BCAST, 0x740, 4, 2, 0xF0, 5.75, -38, 90, 1, 1, 1),
]
MQTT_NODES = [
    (US, ROLE_CLIENT, 43),
    (A, ROLE_CLIENT, 43),
    (T, ROLE_CLIENT, 43),
    *(
        (n, ROLE_CLIENT, 9)
        for n in (M1, M2, M3, M4, M5, MQ_BD, MQ_BASE, MQ_F0, MQ_98, MQ_08, MQ_GW)
    ),
]
# (num, long, short, hw, role, hops_away, heard_rf): NodeDB heard M4 over RF, never M1, M2, M5.
MQTT_NODEDB = [
    (M1, "Remote One", "RM1", 9, ROLE_CLIENT, None, 0),
    (M2, "Remote Two", "RM2", 9, ROLE_CLIENT, None, 0),
    (M4, "Remote Four", "RM4", 9, ROLE_CLIENT, 2, 1),
    (M5, "Remote Five", "RM5", 9, ROLE_CLIENT, None, 0),
]
MQTT_HOPS = [(200000, US, 0x900, 0, 0, MQ_BASE, -60)]
MQTT_REPORTS = [(200000, US, T, 0x900, 0)]


def _mqtt_db(path: Path, frames: list[tuple] = MQTT_FRAMES) -> Path:
    return _build(
        path,
        frames=frames,
        nodes=MQTT_NODES,
        hops=MQTT_HOPS,
        reports=MQTT_REPORTS,
        nodedb=MQTT_NODEDB,
    )


@pytest.fixture
def mqtt_db(tmp_path) -> Path:
    return _mqtt_db(tmp_path / "mqtt.db")


def test_a_via_mqtt_copy_is_last_hop_evidence_for_its_relay(mqtt_db) -> None:
    """Guards the RF side: MQ_BASE sent nothing of its own, but relayed MP1 and 0x730 to us at
    -19.5 and -19.25 dB. Those via-MQTT copies are its transmissions as we measured them, so it
    is no longer outbound-only; the counts say how many came via MQTT, and the notes say so."""
    with meshmap.open_db(mqtt_db) as m:
        lq = _by(m.link_quality()["links"], "id")
        links = m.links()
        nodes = _by(m.nodes()["nodes"], "nodenum")
        noise = m.noise_floor()
    base = lq["!6600007e"]
    assert (base["outbound_only"], base["frames"], base["relayed_frames"]) == (False, 2, 2)
    assert (base["via_mqtt_copies"], base["snr"]["median"], base["outbound_snr"]["n"]) == (
        2,
        -19.38,
        1,
    )
    assert lq["!6600bd54"]["via_mqtt_copies"] == 4
    relay = {k["relay_byte"]: k for k in links["links"] if k["evidence"] == "relay"}
    assert (relay[0x7E]["src"], relay[0x7E]["samples"], relay[0x7E]["via_mqtt_copies"]) == (
        MQ_BASE,
        2,
        2,
    )
    assert (nodes[MQ_BASE]["neighbour"], nodes[MQ_BASE]["via_mqtt_copies"]) == (True, 2)
    assert (noise["copies"], noise["via_mqtt_copies"]) == (12, 10)
    mob = _by(m_mobility(mqtt_db), "nodenum")[MQ_BASE]
    assert (mob["frames"], mob["via_mqtt_copies"]) == (2, 2)
    assert any("includes 10 via-MQTT copies" in n for n in noise["notes"])
    assert any("includes 11 via-MQTT copies" in n for n in links["notes"])


def m_mobility(db: Path) -> list[dict]:
    with meshmap.open_db(db) as m:
        return m.mobility()["nodes"]


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("meshmap_nodes", {}),
        ("meshmap_links", {}),
        ("meshmap_relays", {}),
        ("meshmap_topology", {}),
        ("meshmap_link_quality", {}),
        ("meshmap_noise_floor", {}),
        ("meshmap_mobility", {}),
        ("meshmap_redundancy", {}),
        ("meshmap_packet", {"sender": "!0a0b0c11", "packet_id": "0x8be33e44"}),
        ("meshmap_mqtt", {}),
    ],
)
def test_tool_results_with_via_mqtt_copies_satisfy_their_schemas(
    server, mqtt_db, name, args
) -> None:
    result = _call(server, name, {"db": str(mqtt_db), **args})
    assert result.is_error is False, result.content
    assert "via_mqtt_copies" in str(result.structured_content)


def test_origin_side_fields_ignore_via_mqtt_copies(mqtt_db) -> None:
    """Guards the origin side: a via-MQTT copy's hop counts add the origin's uplink path to the
    downlink one, so M1's copies (MP2's even with no hops used) make it no neighbour, give it
    no origin hops, hop starts or originated frames, and count toward nobody's direct
    delivery. M1 is reported as seen only via MQTT. A's own packets keep their hops and direct
    delivery."""
    with meshmap.open_db(mqtt_db) as m:
        nodes = _by(m.nodes()["nodes"], "nodenum")
        lq = _by(m.link_quality()["links"], "id")
        red = _by(m.redundancy()["packet_list"], "packet_id")
        top = _by(m.topology()["nodes"], "id")
        mob = _by(m.mobility()["nodes"], "nodenum")
        notes = m.nodes()["notes"]
    m1 = nodes[M1]
    assert (m1["frames_originated"], m1["via_mqtt_frames"], m1["mqtt_only"]) == (0, 8, True)
    assert (m1["origin_hops"], m1["hop_starts"], m1["neighbour"], m1["direct"]["count"]) == (
        [],
        [],
        False,
        0,
    )
    assert any("3 nodes seen only via MQTT" in n for n in notes)
    assert (nodes[A]["origin_hops"], nodes[A]["mqtt_only"]) == ([0, 1], False)
    assert "!0a0b0c11" not in lq
    assert (top["!0a0b0c11"]["kind"], top["!0a0b0c11"]["origin_hops"]) == ("mqtt_only", [])
    assert top["!0a0b0c11"]["frames_originated"] == 0
    assert lq["!11110001"]["direct_delivery"] == {
        "origin_packets": 2,
        "direct_packets": 1,
        "ratio": 0.5,
    }
    assert (red[MP2]["direct_copies"], red[MP2]["via_mqtt_copies"]) == (0, 2)
    assert M1 not in mob
    # MQ_GW's own 0x710 came via MQTT: no hops or relays for it as an origin.
    assert (mob[MQ_GW]["hops_used"]["packets"], mob[MQ_GW]["relays"]) == (0, [])
    assert lq["!66ff00c7"]["direct_delivery"] is None


def test_a_via_mqtt_copy_with_no_hops_used_is_flagged_not_relayed(mqtt_db) -> None:
    """Guards the non-standard copy: a gateway rebroadcasts a downlinked packet one hop down, so
    MP2's and 0x710's copies via 0xc7 with no hops used come from no standard gateway. They
    are flagged nonstandard_hops and attribute nothing: MQ_GW is a neighbour only through
    0x721, which it relayed with one hop used, and is never the sender of MP2 or 0x710."""
    with meshmap.open_db(mqtt_db) as m:
        nodes = _by(m.nodes()["nodes"], "nodenum")
        lq = _by(m.link_quality()["links"], "id")
        top = m.topology()
        packet = m.packet(M1, MP2)
        relays = _by(m.relays()["relays"], "relay_byte")
        mob = _by(m.mobility()["nodes"], "nodenum")
    gw = nodes[MQ_GW]
    assert (gw["neighbour"], gw["frames_originated"], gw["relayed_copies"]) == (True, 0, 1)
    assert (gw["via_mqtt_copies"], gw["via_mqtt_frames"], gw["mqtt_only"]) == (1, 1, False)
    assert gw["transmitted"] == {"sole_candidate": 1}
    e = lq["!66ff00c7"]
    assert (e["direct_frames"], e["relayed_frames"], e["direct_delivery"]) == (0, 1, None)
    assert (relays[0xC7]["copies"], relays[0xC7]["via_mqtt_copies"]) == (1, 1)
    assert mob[MQ_GW]["frames"] == 1
    neighbour = {(k["source"], k["kind"]): k for k in top["links"]}
    assert neighbour[("!66ff00c7", "neighbour")]["via_mqtt_copies"] == 1
    paths = [(k["source"], k["target"]) for k in top["links"] if k["kind"] == "path"]
    assert paths == [("!11110001", "!6600bd54")]  # A's RF packet only, none from M1
    first, second = packet["copies"]
    assert (first["nonstandard_hops"], first["direct"], first["relay"]) == (True, False, None)
    assert (second["nonstandard_hops"], second["relay"]["resolved"]) == (False, MQ_BD)
    entry = {p["packet_id"]: p["entry"] for p in _mqtt(mqtt_db)["packet_list"]}[MP2]
    assert (entry["nonstandard_hops"], entry["uplink_hops_min"], entry["note"]) == (
        True,
        None,
        "no hops used: a gateway that doesn't decrement, or non-standard firmware",
    )


def test_a_relay_byte_heard_twice_via_mqtt_proves_no_collision(mqtt_db) -> None:
    """Guards the repeat proof: 0x54 relayed MP1 twice, 17 s apart, with the same hop limit.
    Over RF alone that proves two nodes share the byte; via MQTT it may be a second delivery
    or the gateway's retransmission, relayed afresh, so it proves nothing. The copies still
    count as 0x54's."""
    with meshmap.open_db(mqtt_db) as m:
        relays = _by(m.relays()["relays"], "relay_byte")
    bd = relays[0x54]
    assert (bd["collision_proven"], bd["resolved"], bd["copies"], bd["via_mqtt_copies"]) == (
        False,
        MQ_BD,
        5,
        4,
    )
    # A's 0x700 via 0x54 is a 200-byte frame; the four via-MQTT copies are 90 bytes each.
    assert (bd["airtime_ms"], bd["via_mqtt_airtime_ms"]) == (
        round(4 * LONGFAST_106_MS + LONGFAST_216_MS, 1),
        round(4 * LONGFAST_106_MS, 1),
    )


def test_cli_marks_mqtt_only_nodes_and_via_mqtt_relay_copies(mqtt_db, capsys) -> None:
    """Guards the CLI labels: M1 is printed as mqtt-only with its via-MQTT frame count, and
    relay byte 0x54 with how many of its copies, and how much airtime, came via MQTT."""
    from meshtastic_mcp import __main__ as cli

    out = {}
    for cmd in ("nodes", "relays"):
        with pytest.raises(SystemExit):
            cli.main(["meshmap", cmd, "--db", str(mqtt_db)])
        out[cmd] = capsys.readouterr().out
    assert "!0a0b0c11  CLIENT       mqtt-only  originated      0" in out["nodes"]
    assert "fail 0  via mqtt 8" in out["nodes"]
    assert "!6600007e  CLIENT       neighbour  originated      0" in out["nodes"]
    assert "0x54 !6600bd54 (sole_candidate)  copies 5" in out["relays"]
    assert "  via mqtt 4 (4202.5 ms)" in out["relays"]


def _mqtt(db: Path, **kwargs) -> dict:
    with meshmap.open_db(db) as m:
        return m.mqtt(**kwargs)


def test_each_via_mqtt_packet_enters_at_its_earliest_copy_with_most_hops_left(mqtt_db) -> None:
    """Guards the per-packet gateway pick. MP1 (hop_start 5) was heard first via 0x54 with 4
    hops left, the most of any copy: one hop used, so M1 uplinked it itself and MQ_BD is the
    downlink gateway. MP3 (2, 1 left via 0x54) the same. 0x730 entered via 0x7e with two
    hops used: the gateway with M4 a hop from its uplink, or a relay upstream of it. MP2's
    copy via 0xc7 had all 5 left: non-standard."""
    entries = {p["packet_id"]: p["entry"] for p in _mqtt(mqtt_db)["packet_list"]}
    pick = {
        pid: (e["relay_byte"], e["hop_limit"], e["hops_used"], e["uplink_hops_min"], e["gateway"])
        for pid, e in entries.items()
    }
    assert pick[MP1] == (0x54, 4, 1, 0, "!6600bd54")
    assert pick[MP3] == (0x54, 1, 1, 0, "!6600bd54")
    assert pick[0x721] == (0xC7, 2, 1, 0, "!66ff00c7")
    assert pick[0x730] == (0x7E, 1, 2, 1, "!6600007e")
    assert pick[MP2] == (0xC7, 5, 0, None, "!66ff00c7")
    notes = {pid: e["note"] for pid, e in entries.items()}
    assert (notes[MP1], notes[0x730]) == ("the gateway", "the gateway, or upstream of it")
    assert entries[MP1]["rx_time_ms"] == T0  # the earlier of the two hop-limit-4 copies
    assert (entries[MP1]["nonstandard_hops"], entries[MP1]["resolved"]) == (False, MQ_BD)
    assert set(entries) == {MP1, MP2, MP3, 0x710, 0x721, 0x730, 0x740}


def test_mqtt_ranks_gateway_entry_points_with_evidence_and_confidence(mqtt_db) -> None:
    """Guards the aggregation. 0x54 carried MP1 and MP3, from two origins, each with one hop
    used, and resolves to MQ_BD: the gateway, high confidence, as on the field data. 0xc7
    carried three packets, one with one hop used and two with none (non-standard): medium.
    0x7e and 0xf0 each carried one packet two hops from the origin: low, and possibly
    upstream of the gateway."""
    r = _mqtt(mqtt_db)
    gws = r["gateways"]
    assert [g["id"] for g in gws] == ["!66ff00c7", "!6600bd54", "!6600007e", "!6600aaf0"]
    summary = [
        (g["packets"], g["share"], g["origins"], g["gateway_packets"], g["hops_used"]) for g in gws
    ]
    assert summary == [
        (3, 0.429, 3, 1, [0, 1]),
        (2, 0.286, 2, 2, [1]),
        (1, 0.143, 1, 0, [2]),
        (1, 0.143, 1, 0, [2]),
    ]
    assert [g["uplink_hops_min"] for g in gws] == [[0], [0], [1], [1]]
    assert [g["confidence"] for g in gws] == ["medium", "high", "low", "low"]
    assert [(g["nonstandard_hops"], g["nonstandard_packets"]) for g in gws] == [
        (True, 2),
        (False, 0),
        (False, 0),
        (False, 0),
    ]
    assert [g["note"] for g in gws] == [
        "the gateway",
        "the gateway",
        "the gateway, or upstream of it",
        "the gateway, or upstream of it",
    ]
    bd = gws[1]
    assert (bd["nodenum"], bd["relay_byte"], bd["method"]) == (MQ_BD, 0x54, "sole_candidate")
    assert bd["evidence"] == [
        "2 via-MQTT packets from 2 origins entered at relay byte 0x54",
        "2 entered with one hop used: an origin uplinked its own packet and this node put it"
        " on air",
        "relay byte resolved by sole_candidate",
    ]
    assert gws[0]["evidence"][2] == (
        "2 entered with no hops used: a gateway that doesn't decrement, or non-standard firmware"
    )
    assert gws[2]["evidence"][1] == (
        "fewest hops used at entry 2: the gateway with the origin further from its uplink, or"
        " a relay upstream of it"
    )
    assert (r["packets"], r["copies"], r["unknown_entry_packets"]) == (7, 13, 0)
    assert any(n.startswith("nonstandard_hops:") for n in r["notes"])


def test_gateway_packets_via_an_unresolved_byte_are_not_high_confidence(tmp_path) -> None:
    """Guards confidence without a node: two nodes share 0xc7, so two packets entering with
    one hop used under that byte prove a gateway but not which; its id is relay:0xc7 and it
    rates medium on its two origins alone."""
    frames = [
        (0, M1, BCAST, 0x831, 5, 4, 0xC7, -9.0, -108, 90, 1, 1, 1),
        (60000, M2, BCAST, 0x832, 3, 2, 0xC7, -9.0, -108, 90, 1, 1, 1),
    ]
    db = _build(
        tmp_path / "u.db",
        frames=frames,
        nodes=[(US, ROLE_CLIENT, 43), (MQ_GW, ROLE_CLIENT, 9), (0x770000C7, ROLE_CLIENT, 9)],
        hops=[],
        reports=[],
    )
    (g,) = _mqtt(db)["gateways"]
    assert (g["id"], g["nodenum"], g["method"], g["gateway_packets"], g["confidence"]) == (
        "relay:0xc7",
        None,
        "ambiguous",
        2,
        "medium",
    )
    assert g["note"] == "the gateway"
    assert g["evidence"][2] == "relay byte unresolved (ambiguous, 2 candidates)"


def _small_mqtt_db(path: Path, frames: list[tuple]) -> Path:
    nodes = [(US, ROLE_CLIENT, 43), (M1, ROLE_CLIENT, 9), (M2, ROLE_CLIENT, 9)]
    nodes += [(MQ_BD, ROLE_CLIENT, 9), (MQ_BASE, ROLE_CLIENT, 9), (MQ_GW, ROLE_CLIENT, 9)]
    return _build(path, frames=frames, nodes=nodes, hops=[], reports=[])


def test_mqtt_confidence_rests_on_gateway_packets_then_origins(tmp_path) -> None:
    """Guards the confidence rules. Two packets from M1 alone entering two hops from it at 0x54
    could be one node's route, not a gateway's: low. One packet each from M1 and M2 at 0x7e is
    a shared entry point: medium. One packet from M1 entering at 0xc7 with one hop used names
    MQ_GW as the gateway, but once: medium."""
    frames = [
        (0, M1, BCAST, 0x801, 5, 3, 0x54, -12.0, -113, 90, 1, 1, 1),
        (60000, M1, BCAST, 0x802, 5, 3, 0x54, -12.0, -113, 90, 1, 1, 1),
        (120000, M1, BCAST, 0x803, 3, 1, 0x7E, -19.0, -120, 90, 1, 1, 1),
        (180000, M2, BCAST, 0x804, 3, 1, 0x7E, -19.0, -120, 90, 1, 1, 1),
        (240000, M1, BCAST, 0x805, 3, 2, 0xC7, -9.0, -108, 90, 1, 1, 1),
    ]
    gws = _by(_mqtt(_small_mqtt_db(tmp_path / "o.db", frames))["gateways"], "id")
    rated = {
        k: (g["packets"], g["origins"], g["gateway_packets"], g["confidence"])
        for k, g in gws.items()
    }
    assert rated == {
        "!6600bd54": (2, 1, 0, "low"),
        "!6600007e": (2, 2, 0, "medium"),
        "!66ff00c7": (1, 1, 1, "medium"),
    }


def test_a_packet_without_hops_or_a_relay_byte_has_no_entry_point(tmp_path) -> None:
    """Guards unknown entries: a pre-2.3 copy has no hop fields and relay byte 0 is unknown, so
    neither packet names a gateway; both are counted apart."""
    frames = [
        (0, M1, BCAST, 0x811, None, None, None, -12.0, -113, 90, 1, 1, 1),
        (60000, M2, BCAST, 0x812, 3, 2, 0x00, -12.0, -113, 90, 1, 1, 1),
        (120000, M2, BCAST, 0x813, 3, 2, 0x7E, -19.0, -120, 90, 1, 1, 1),
    ]
    r = _mqtt(_small_mqtt_db(tmp_path / "u.db", frames))
    assert (r["packets"], r["unknown_entry_packets"], r["copies"]) == (1, 2, 3)
    assert [g["id"] for g in r["gateways"]] == ["!6600007e"]
    assert any("2 via-MQTT packets have no entry point" in n for n in r["notes"])


def test_a_reinjection_needs_one_hop_limit_and_no_next_hop(tmp_path) -> None:
    """Guards what is not a re-injection: 0x54 carrying one packet at hop limits 4 and 3 is two
    hops of a route, and two copies at one hop limit naming a next hop may be a next-hop
    relay retransmitting. Only 0x823's two broadcast copies at hop limit 4 count."""
    frames = [
        (0, M1, BCAST, 0x821, 5, 4, 0x54, -12.0, -113, 90, 1, 1, 1),
        (5000, M1, BCAST, 0x821, 5, 3, 0x54, -12.0, -113, 90, 1, 1, 1),
        (60000, M1, US, 0x822, 5, 4, 0x54, -12.0, -113, 90, 1, 1, 1),
        (65000, M1, US, 0x822, 5, 4, 0x54, -12.0, -113, 90, 1, 1, 1),
        (120000, M1, BCAST, 0x823, 5, 4, 0x54, -12.0, -113, 90, 1, 1, 1),
        (125000, M1, BCAST, 0x823, 5, 4, 0x54, -12.0, -113, 90, 1, 1, 1),
    ]
    db = _small_mqtt_db(tmp_path / "r.db", frames)
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE rx_frame SET next_hop_byte = 0x7E WHERE packet_id = 0x822")
    r = _mqtt(db)
    reinjected = {p["packet_id"]: len(p["reinjections"]) for p in r["packet_list"]}
    assert reinjected == {0x821: 0, 0x822: 0, 0x823: 1}
    assert r["gateways"][0]["reinjections"]["packets"] == 1


def test_a_byte_carrying_a_via_mqtt_packet_twice_is_a_reinjection(mqtt_db) -> None:
    """Guards re-injection: 0x54 carried MP1 twice at hop limit 4, 17 s apart. MQTT delivered it
    twice or the gateway retransmitted its own copy; the note names both causes and neither
    is a collision. Copies via different bytes or hop limits (MP1's 0x98 and 0x08 at 1) are
    no re-injection."""
    r = _mqtt(mqtt_db)
    gws = _by(r["gateways"], "id")
    assert gws["!6600bd54"]["reinjections"] == {
        "packets": 1,
        "examples": [
            {
                "sender_id": "!0a0b0c11",
                "packet_id_hex": "0x8be33e42",
                "relay_byte": 0x54,
                "hop_limit": 4,
                "copies": 2,
                "dt_ms": 17000,
            }
        ],
    }
    assert gws["!66ff00c7"]["reinjections"]["packets"] == 0
    assert gws["!6600007e"]["reinjections"]["packets"] == 0
    packets = {p["packet_id"]: p["reinjections"] for p in r["packet_list"]}
    assert packets[MP1] == [{"relay_byte": 0x54, "hop_limit": 4, "copies": 2, "dt_ms": 17000}]
    assert packets[MP2] == []
    (note,) = [n for n in r["notes"] if n.startswith("reinjections:")]
    assert "MQTT delivered it twice, or the gateway retransmitted its own copy" in note


def test_mqtt_sorts_each_gateways_origins_into_mqtt_only_and_also_rf(mqtt_db) -> None:
    """Guards reachability. M1, M2 and M5 were heard only via MQTT and NodeDB never heard them
    over RF: mqtt_only, named from NodeDB. M3 also sent a frame over RF, MQ_GW transmitted to
    us, and NodeDB heard M4 over RF: each is also_rf, with how we know."""
    r = _mqtt(mqtt_db)
    gws = _by(r["gateways"], "id")
    c7, bd, base = gws["!66ff00c7"], gws["!6600bd54"], gws["!6600007e"]
    assert [(o["nodenum"], o["short_name"], o["packets"]) for o in c7["mqtt_only"]] == [
        (M1, "RM1", 1)
    ]
    assert [(o["nodenum"], o["rf"]) for o in c7["also_rf"]] == [
        (M3, "rf_frames"),
        (MQ_GW, "neighbour"),
    ]
    assert [(o["nodenum"], o["long_name"]) for o in bd["mqtt_only"]] == [
        (M1, "Remote One"),
        (M2, "Remote Two"),
    ]
    assert (bd["also_rf"], base["mqtt_only"]) == ([], [])
    assert [(o["nodenum"], o["rf"]) for o in base["also_rf"]] == [(M4, "nodedb_heard_rf")]
    assert (bd["mqtt_only"][0]["first_heard_ms"], bd["mqtt_only"][0]["last_heard_ms"]) == (
        T0,
        T0,
    )
    assert [o["nodenum"] for o in gws["!6600aaf0"]["mqtt_only"]] == [M5]
    assert (r["mqtt_only_origins"], r["also_rf_origins"]) == (3, 3)


def test_nodes_and_topology_place_mqtt_only_nodes_behind_their_gateway(mqtt_db) -> None:
    """Guards the map: M1, M2 and M5 are mqtt_only nodes, not RF origins, with the entry points
    they came through, most packets first (M1's tie goes to the busier MQ_GW). Topology draws
    an mqtt link from each to its entry point, `gateway` true where a packet entered with one
    hop used. Nodes seen both ways keep their kind and still list their gateway."""
    with meshmap.open_db(mqtt_db) as m:
        nodes = _by(m.nodes()["nodes"], "nodenum")
        top = m.topology()
    assert nodes[M1]["mqtt_gateways"] == ["!66ff00c7", "!6600bd54"]
    assert (nodes[M2]["mqtt_only"], nodes[M2]["mqtt_gateways"]) == (True, ["!6600bd54"])
    assert (nodes[M4]["mqtt_only"], nodes[M4]["mqtt_gateways"]) == (False, ["!6600007e"])
    assert (nodes[M3]["mqtt_only"], nodes[M3]["neighbour"]) == (False, True)
    assert nodes[A]["mqtt_gateways"] == []
    graph = _by(top["nodes"], "id")
    assert (graph["!0a0b0c11"]["kind"], graph["!0a0b0c12"]["kind"]) == ("mqtt_only", "mqtt_only")
    assert graph["!0a0b0c11"]["mqtt_gateways"] == ["!66ff00c7", "!6600bd54"]
    assert graph["!0a0b0c13"]["kind"] == "neighbour"
    assert graph["!0a0b0c13"]["mqtt_gateways"] == ["!66ff00c7"]
    assert "!0a0b0c14" not in graph
    mqtt = [
        (k["source"], k["target"], k["count"], k["gateway"], k["note"])
        for k in top["links"]
        if k["kind"] == "mqtt"
    ]
    assert mqtt == [
        ("!0a0b0c11", "!6600bd54", 1, True, "the gateway"),
        ("!0a0b0c11", "!66ff00c7", 1, True, "the gateway"),
        ("!0a0b0c12", "!6600bd54", 1, True, "the gateway"),
        ("!0a0b0c15", "!6600aaf0", 1, False, "the gateway, or upstream of it"),
    ]
    assert top["node_counts"]["mqtt_only"] == 3
    assert any(n.startswith("3 mqtt_only nodes") for n in top["notes"])


def test_mqtt_gives_each_relays_share_of_airtime_on_via_mqtt_traffic(mqtt_db) -> None:
    """Guards the airtime share: 0x54 spent 4 of its 5 copies on via-MQTT traffic, but its one
    other copy is a longer frame, so only 4202 of its 6072 ms of airtime; 0x7e and 0xc7
    carried nothing else. The note says a node ignoring MQTT never relays it."""
    r = _mqtt(mqtt_db)
    air = _by(r["airtime"], "relay_byte")
    bd = air[0x54]
    assert (bd["copies"], bd["via_mqtt_copies"], bd["copy_share"], bd["airtime_share"]) == (
        5,
        4,
        0.8,
        0.692,
    )
    assert (bd["airtime_ms"], bd["via_mqtt_airtime_ms"]) == (
        round(4 * LONGFAST_106_MS + LONGFAST_216_MS, 1),
        round(4 * LONGFAST_106_MS, 1),
    )
    assert (air[0x7E]["airtime_share"], air[0xC7]["airtime_share"]) == (1.0, 1.0)
    assert (air[0x7E]["copies"], air[0xC7]["copies"]) == (2, 1)
    assert any("lora.ignore_mqtt" in n for n in r["notes"])


def test_mqtt_counts_copies_and_packets_per_bucket_by_origin_and_gateway(mqtt_db) -> None:
    """Guards the buckets, 60 s wide: a packet counts in the bucket of its entry copy, each
    copy in its own. MP1's six copies fall in the first; 0x721 and 0x730 share one."""
    r = _mqtt(mqtt_db, bucket_s=60)
    rows = {
        b["start_ms"] - T0: (b["copies"], b["packets"], b["by_origin"], b["by_gateway"])
        for b in r["buckets"]
    }
    assert rows == {
        0: (6, 1, [{"id": "!0a0b0c11", "packets": 1}], [{"id": "!6600bd54", "packets": 1}]),
        60000: (2, 1, [{"id": "!0a0b0c11", "packets": 1}], [{"id": "!66ff00c7", "packets": 1}]),
        120000: (1, 1, [{"id": "!0a0b0c12", "packets": 1}], [{"id": "!6600bd54", "packets": 1}]),
        180000: (1, 1, [{"id": "!66ff00c7", "packets": 1}], [{"id": "!66ff00c7", "packets": 1}]),
        240000: (
            2,
            2,
            [{"id": "!0a0b0c13", "packets": 1}, {"id": "!0a0b0c14", "packets": 1}],
            [{"id": "!6600007e", "packets": 1}, {"id": "!66ff00c7", "packets": 1}],
        ),
        300000: (1, 1, [{"id": "!0a0b0c15", "packets": 1}], [{"id": "!6600aaf0", "packets": 1}]),
    }
    with pytest.raises(meshmap.MeshMapError, match="bucket_s"):
        _mqtt(mqtt_db, bucket_s=10)


def test_mqtt_notes_only_the_splits_of_bytes_that_carried_mqtt(tmp_path) -> None:
    """Guards the notes: 0xf0 is split by elimination on the field-capture fixture. With a
    via-MQTT packet entering only via 0x54, meshmap_mqtt does not repeat that note; with one
    via 0xf0, it does."""
    notes = {}
    for byte in (0x54, 0xF0):
        path = _field_f0_db(tmp_path / f"f{byte}.db", n1_direct_snr=None, n1_tr_snr=0.0)
        with sqlite3.connect(path) as conn:
            conn.execute(
                "INSERT INTO rx_frame(rx_time_ms, sender, destination, packet_id, hop_start,"
                " hop_limit, relay_byte, next_hop_byte, transport, snr, rssi, size, portnum,"
                " decoded, via_mqtt) VALUES (?, ?, ?, 0x850, 3, 2, ?, 0, 1, 5.75, -40, 90, 1, 1,"
                " 1)",
                (T0 + 1000, M1, BCAST, byte),
            )
        notes[byte] = _mqtt(path)["notes"]
    assert not any("split by elimination" in n for n in notes[0x54])
    assert any("0xf0 split by elimination" in n for n in notes[0xF0])


def test_cli_prints_mqtt_gateways_their_origins_and_airtime(mqtt_db, capsys) -> None:
    """Guards `meshmap mqtt`: each gateway with its confidence, share, hops used and uplink
    bound, its origins, the non-standard flag, the re-injection and each relay's via-MQTT
    airtime share; and `meshmap topology` printing mqtt_only nodes and their mqtt links."""
    from meshtastic_mcp import __main__ as cli

    with pytest.raises(SystemExit):
        cli.main(["meshmap", "mqtt", "--db", str(mqtt_db)])
    out = capsys.readouterr().out
    assert "  via-MQTT copies 13  packets 7  mqtt-only origins 3  also over RF 3" in out
    assert (
        "  gateway !6600bd54 (0x54 sole_candidate)  HIGH  packets 2 (29%)  origins 2"
        "  hops used [1] (uplink >= [0]): the gateway\n" in out
    )
    assert (
        "  gateway !66ff00c7 (0xc7 sole_candidate)  MEDIUM  packets 3 (43%)  origins 3"
        "  hops used [0, 1] (uplink >= [0]): the gateway\n"
        "    NONSTANDARD HOPS: 2 entered with no hops used\n" in out
    )
    assert (
        "  gateway !6600007e (0x7e sole_candidate)  LOW  packets 1 (14%)  origins 1"
        "  hops used [2] (uplink >= [1]): the gateway, or upstream of it" in out
    )
    assert "    mqtt-only !0a0b0c12 RM2  packets 1" in out
    assert "    also RF   !0a0b0c14 RM4  packets 1  (nodedb_heard_rf)" in out
    assert "    reinjections: 1 packet\n" in out
    assert "  relay 0x54 !6600bd54  via mqtt 4/5 copies  airtime 4202.5/6072.3 ms (69%)" in out
    with pytest.raises(SystemExit):
        cli.main(["meshmap", "topology", "--db", str(mqtt_db)])
    out = capsys.readouterr().out
    assert "  mqtt_only           !0a0b0c11    RM1    CLIENT" in out
    assert "  !0a0b0c12 ~> !6600bd54  mqtt  count 1  (the gateway)\n" in out
    assert "  !0a0b0c15 ~> !6600aaf0  mqtt  count 1  (the gateway, or upstream of it)" in out


# ---------- packet and redundancy -----------------------------------------------


@pytest.mark.parametrize(
    ("sender", "packet_id"), [(A, 100), ("!11110001", "100"), ("0x11110001", "0x64")]
)
def test_packet_lists_every_copy_with_delay_and_resolved_relay(mm_db, sender, packet_id) -> None:
    with meshmap.open_db(mm_db) as db:
        r = db.packet(sender, packet_id)
    assert (r["sender"], r["packet_id_hex"], r["self"]) == (A, "0x00000064", False)
    assert (r["copy_count"], r["extra_copies"], r["relay_bytes"]) == (3, 2, [0xA1, 0xB2])
    first, via_r1, via_r2 = r["copies"]
    assert (first["first"], first["direct"], first["delay_ms"], first["relay"]) == (
        True,
        True,
        0,
        None,
    )
    assert (via_r1["delay_ms"], via_r1["hops_used"]) == (400, 1)
    assert via_r1["relay"] == {
        "relay_byte": 0xA1,
        "resolved": R1,
        "resolved_id": "!222200a1",
        "method": "traceroute",
        "our_byte": False,
    }
    assert (via_r2["delay_ms"], via_r2["first"], via_r2["self_echo"]) == (900, False, False)


def test_packet_marks_our_own_packet_and_its_echoes(mm_db) -> None:
    with meshmap.open_db(mm_db) as db:
        r = db.packet(US, 200)
    assert (r["self"], r["extra_copies"]) == (True, 2)
    assert all(c["self_echo"] for c in r["copies"])


@pytest.mark.parametrize(
    ("sender", "packet_id", "match"),
    [("!zz", 1, "not a node number"), (A, "ten", "not a packet id"), (A, 999, "no copy")],
)
def test_packet_errors(mm_db, sender, packet_id, match) -> None:
    with meshmap.open_db(mm_db) as db, pytest.raises(meshmap.MeshMapError, match=match):
        db.packet(sender, packet_id)


def test_redundancy_counts_extra_copies_apart_from_our_echoes(mm_db) -> None:
    with meshmap.open_db(mm_db) as db:
        r = db.redundancy()
    assert (r["frames"], r["packets"], r["extra_copies"], r["self_echo_frames"]) == (10, 7, 3, 2)
    assert r["extra_fraction"] == 0.3
    assert r["copies_histogram"] == {"1": 5, "2": 1, "3": 1}
    assert r["summary_line"].startswith("3 of 10 LoRa frames from other nodes were extra copies")
    top = r["packet_list"][0]
    assert (top["sender"], top["packet_id"], top["copies"], top["direct_copies"]) == (A, 100, 3, 1)
    assert top["relay_bytes"] == [0xA1, 0xB2]
    ours = next(p for p in r["packet_list"] if p["self"])
    assert (ours["packet_id"], ours["extra_copies"]) == (200, 2)


# ---------- self labelling ------------------------------------------------------


def test_traceroute_rows_mark_our_own_node(bytes_db) -> None:
    with meshmap.open_db(bytes_db) as db:
        tr = db.traceroutes(per_copy=True)["copies"]
        links = db.links()["links"]
    reply = next(t for t in tr if t["packet_id"] == 501)
    assert (reply["sender_self"], reply["destination_self"]) == (False, True)
    assert reply["towards"]["origin_self"] is True
    assert [h["self"] for h in reply["towards"]["hops"]] == [False]
    us_to_d = next(k for k in links if k["evidence"] == "traceroute" and k["src"] == US)
    assert (us_to_d["src_self"], us_to_d["dst"], us_to_d["snr"]["mean"]) == (True, D, -8.0)


# ---------- CRC-failed frames ----------------------------------------------------
#
# A capture with encrypted payloads and rx_corrupt rows, on LongFast. Every frame is 16 + 40
# bytes and lasts 681.984 ms: 8.192 ms symbols, a 165.888 ms preamble, block 0 (8 symbols,
# frame bytes 0-1) to 231.424 ms, then 11 blocks of 5 symbols (40.96 ms) with 11 nibbles each,
# so block b >= 1 carries frame nibbles 4 + 11 (b - 1) to 14 + 11 (b - 1), low nibble first.
# Each corrupt frame is a good frame with chosen bits flipped:
#
# - C1: packet 0x1001 via 0xb2 (no good copy came via 0xb2), one bit flipped.
# - C2: packet 0x1002 via 0xa1, a 20-bit burst over the last 10 bytes; the only other copy
#   heard near it, B's packet 0x4000, started 100 ms after C2 ended.
# - C3: packet 0x3001's sender B with 3 bits of the from field and 1 bit of the first payload
#   byte flipped; that byte shares block 3 with the relay byte.
# - C4: packet 0x3000's header with 0x3001's payload, which differs from 0x3000's in one bit.
# - C5: a frame no good copy explains, with an implausible header.
# - C7: a LoRa header error, no bytes.
# - C8: packet 0x2002 via 0xb2 with the same burst; 0x2002's copy via 0xc3 started 14.9 ms
#   after C8's first error.

B = 0x88880088
C0 = T0 + 100_000
CHAN = 0x08
PAYLOAD_BYTES = 40
LONGFAST_56_MS = 681.984
SYMBOL_MS = 8.192
BLOCK_MS = 5 * SYMBOL_MS
BLOCK1_MS = (16 + 4.25 + 8) * SYMBOL_MS  # block 1 starts after the preamble and block 0

SINGLE_BIT = 29 * 8 + 4  # high nibble of byte 29: nibble 59, block 6; its low nibble is block 5
BURST = [b * 8 + k for b in range(46, 56) for k in (1, 6)]  # nibbles 92-111: blocks 9 and 10
FROM_BITS = [4 * 8, 4 * 8 + 5, 5 * 8 + 5]
PAYLOAD_BIT = 16 * 8 + 3  # nibble 32: block 3, which also carries the relay byte


def _payload(seed: int) -> bytes:
    return random.Random(seed).randbytes(PAYLOAD_BYTES)


def _flip(data: bytes, *bits: int) -> bytes:
    out = bytearray(data)
    for bit in bits:
        out[bit // 8] ^= 1 << (bit % 8)
    return bytes(out)


def _frame(
    sender: int,
    packet_id: int,
    hop_start: int,
    hop_limit: int,
    relay: int,
    payload: bytes,
    channel: int = CHAN,
) -> bytes:
    flags = hop_start << 5 | hop_limit
    return (
        struct.pack("<IIIBBBB", 0xFFFFFFFF, sender, packet_id, flags, channel, 0, relay) + payload
    )


P1, P2, P3, P4, P6 = (_payload(n) for n in (1, 2, 3, 4, 6))
P5 = _flip(P4, 20 * 8)
# (dt_ms, sender, packet_id, hop_start, hop_limit, relay_byte, payload)
GOOD = [
    (0, A, 0x1001, 3, 3, 0x01, P1),
    (400, A, 0x1001, 3, 2, 0xA1, P1),
    (100_000, A, 0x1002, 3, 2, 0xA1, P2),
    (130_782, B, 0x4000, 3, 3, 0x88, _payload(7)),
    (200_000, B, 0x3001, 3, 2, 0xA1, P3),
    (300_000, A, 0x3000, 3, 2, 0xA1, P4),
    (300_500, A, 0x3001, 3, 2, 0xA1, P5),
    (500_000, B, 0x2002, 3, 2, 0xA1, P6),
    (530_574, B, 0x2002, 3, 1, 0xC3, P6),
]
C1 = _flip(_frame(A, 0x1001, 3, 2, 0xB2, P1), SINGLE_BIT)
C2 = _flip(_frame(A, 0x1002, 3, 2, 0xA1, P2), *BURST)
C3 = _flip(_frame(B, 0x3001, 3, 2, 0xA1, P3), *FROM_BITS, PAYLOAD_BIT)
C4 = _frame(A, 0x3000, 3, 2, 0xA1, P5)
C5 = _frame(0xDEADBEEF, 0x9999, 1, 5, 0x42, _payload(99), channel=0x77)
C8 = _flip(_frame(B, 0x2002, 3, 1, 0xB2, P6), *BURST)
# (dt_ms, header_valid, raw)
CORRUPT = [
    (20_000, 1, C1),
    (130_000, 1, C2),
    (230_000, None, C3),
    (330_000, 1, C4),
    (400_000, 1, C5),
    (420_000, 0, None),
    (530_000, 1, C8),
]
CORRUPT_NODEDB = [
    (A, "Alpha", "A", 43, ROLE_CLIENT, 0, 1),
    (B, "Bravo", "B", 43, ROLE_CLIENT, 0, 1),
    (R1, "Router", "R1", 9, ROLE_ROUTER, 0, 1),
    (R2, "Relay", "R2", 9, ROLE_CLIENT, 0, 1),
]


def _build_corrupt(path: Path, *, session: bool = True, corrupt: list[tuple] = CORRUPT) -> Path:
    _build(path, session=session, frames=[], hops=[], reports=[], nodedb=CORRUPT_NODEDB)
    conn = sqlite3.connect(path)
    for dt, snd, pid, hs, hl, relay, payload in GOOD:
        conn.execute(
            "INSERT INTO rx_frame(rx_time_ms, sender, destination, packet_id, channel_hash,"
            " hop_start, hop_limit, relay_byte, next_hop_byte, transport, snr, rssi, size,"
            " decoded, payload) VALUES (?, ?, 4294967295, ?, ?, ?, ?, ?, 0, 1, -5.0, -100, ?, 0, ?)",
            (C0 + dt, snd, pid, CHAN, hs, hl, relay, len(payload), payload),
        )
    for dt, valid, raw in corrupt:
        conn.execute(
            "INSERT INTO rx_corrupt VALUES (?, 56, -12.5, -110, NULL, -7, ?, ?)",
            (C0 + dt, valid, raw),
        )
    conn.commit()
    conn.close()
    return path


@pytest.fixture
def corrupt_db(tmp_path) -> Path:
    return _build_corrupt(tmp_path / "corrupt.db")


def _corrupt_frames(db_path: Path, **kwargs) -> tuple[dict, dict[int, dict]]:
    with meshmap.open_db(db_path) as db:
        r = db.corrupt(**kwargs)
    return r, {f["rx_time_ms"] - C0: f for f in r["frames"]}


def test_lora_layout_maps_bits_to_blocks_low_nibble_first() -> None:
    """Guards the bit-to-block map: on LongFast block 0 holds frame bytes 0-1 and each later
    block 11 nibbles, low nibble first, so byte 7's low nibble ends block 1 and its high nibble
    starts block 2; at SF12/125 kHz (DE on) block 0 holds 5 payload nibbles and later blocks
    10; at SF7 block 0 holds none. The last block ends at the frame's airtime."""
    lf = meshmap.LoraLayout(11, 250, 5, 16)
    assert [lf.block_of_bit(b) for b in (0, 15, 16, 7 * 8, 7 * 8 + 4)] == [0, 0, 1, 1, 2]
    assert lf.block_of_bit(SINGLE_BIT) == 6 and lf.block_of_bit(SINGLE_BIT - 4) == 5
    assert lf.block_span_ms(0) == pytest.approx((165.888, BLOCK1_MS))
    assert lf.block_span_ms(11)[1] == pytest.approx(LONGFAST_56_MS)
    assert meshmap.lora_airtime_ms(56, 11, 250, 5, 16) == pytest.approx(LONGFAST_56_MS)
    sf12 = meshmap.LoraLayout(12, 125, 8, 16)
    assert sf12.ldro == 1
    assert [sf12.block_of_bit(b) for b in (2 * 8, 2 * 8 + 4, 7 * 8 + 0, 7 * 8 + 4)] == [0, 1, 1, 2]
    assert meshmap.LoraLayout(7, 125, 5, 16).block_of_bit(0) == 1


@pytest.mark.parametrize(
    ("blocks", "pattern"),
    [
        ({}, "clean"),
        ({4: 1}, "scattered"),
        ({2: 1, 6: 1}, "scattered"),
        ({2: 1, 3: 1}, "burst"),
        ({7: 3}, "burst"),
        ({7: 2}, "mixed"),
        ({1: 3, 9: 1}, "mixed"),
    ],
)
def test_error_patterns_and_their_thresholds(blocks, pattern) -> None:
    assert meshmap.error_pattern(blocks) == pattern


def test_a_single_bit_flip_matches_its_packet_and_times_its_block(corrupt_db) -> None:
    """Guards matching and timing: C1 differs from packet 0x1001 in one payload bit, which sits
    in block 6; its relay byte 0xb2 carried no good copy of 0x1001, so it is a near miss."""
    _, frames = _corrupt_frames(corrupt_db)
    c1 = frames[20_000]
    assert c1["tier"] == "matched"
    assert (c1["sender_id"], c1["packet_id_hex"]) == ("!11110001", "0x00001001")
    assert (c1["error_bits"], c1["error_bit_offsets"], c1["error_byte_offsets"]) == (
        1,
        [SINGLE_BIT],
        [29],
    )
    assert (c1["header_error_bits"], c1["payload_error_bits"], c1["compared_bits"]) == (
        0,
        1,
        13 * 8 - 3 + 8 + PAYLOAD_BYTES * 8,
    )
    assert (c1["relay_byte"], c1["hop_limit"], c1["hop_start"]) == (0xB2, 2, 3)
    assert (c1["relay_byte_seen"], c1["relay_byte_suspect"], c1["near_miss"]) == (
        False,
        False,
        True,
    )
    assert (c1["airtime_ms"], c1["airtime_source"]) == (round(LONGFAST_56_MS, 1), "computed")
    start = BLOCK1_MS + 5 * BLOCK_MS
    assert c1["blocks"] == [
        {
            "block": 6,
            "start_ms": round(start, 1),
            "end_ms": round(start + BLOCK_MS, 1),
            "error_bits": 1,
        }
    ]
    assert c1["first_error_ms"] == round(C0 + 20_000 - LONGFAST_56_MS + start)
    assert (c1["pattern"], c1["collider"], c1["colliders"]) == ("scattered", "n/a", [])
    assert c1["runner_up"] is None  # no other packet of its length within 60 s


def test_a_scattered_frame_names_no_collider_even_with_a_copy_starting_at_its_error(
    tmp_path, capsys
) -> None:
    """Guards the collider rule: C1's one flipped bit is noise-like, so it gets `collider` n/a
    and no colliders, even when a good copy (one with no payload, so never a match candidate)
    started right at its first error and would otherwise be named."""
    from meshtastic_mcp import __main__ as cli

    db = _build_corrupt(tmp_path / "c.db")
    first_error = C0 + 20_000 - LONGFAST_56_MS + BLOCK1_MS + 5 * BLOCK_MS
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO rx_frame(rx_time_ms, sender, destination, packet_id, transport, snr, rssi,"
        " size) VALUES (?, ?, 4294967295, 20480, 1, -5.0, -100, 40)",
        (round(first_error + LONGFAST_56_MS), B),
    )
    conn.commit()
    conn.close()
    _, frames = _corrupt_frames(db)
    c1 = frames[20_000]
    assert (c1["pattern"], c1["collider"], c1["colliders"]) == ("scattered", "n/a", [])
    with pytest.raises(SystemExit):
        cli.main(["meshmap", "corrupt", "--db", str(db)])
    assert "scattered  relay 0xb2 NEAR MISS  collider n/a (noise-like)" in capsys.readouterr().out


def test_a_trailing_burst_with_nothing_heard_nearby_has_an_unheard_collider(corrupt_db) -> None:
    """Guards burst classification and the collider test: C2's 20 error bits fill blocks 9 and
    10, a run of two; the next copy heard started after C2 ended, so no collider was heard."""
    _, frames = _corrupt_frames(corrupt_db)
    c2 = frames[130_000]
    assert (c2["tier"], c2["packet_id_hex"], c2["error_bits"]) == ("matched", "0x00001002", 20)
    assert [(b["block"], b["error_bits"]) for b in c2["blocks"]] == [(9, 11), (10, 9)]
    assert (c2["pattern"], c2["collider"]) == ("burst", "unheard")
    assert (c2["relay_byte_seen"], c2["near_miss"]) == (True, False)


def test_a_flipped_from_field_still_matches_because_the_header_is_not_trusted(corrupt_db) -> None:
    """Guards distrust of the header: C3's from field reads as another node, yet its bits match
    B's packet 0x3001 but for 4, three of them in the header. Its relay byte shares block 3
    with an error, so it is suspect and never a near miss."""
    _, frames = _corrupt_frames(corrupt_db)
    c3 = frames[230_000]
    assert C3[4:8] != B.to_bytes(4, "little")
    assert (c3["tier"], c3["sender"], c3["packet_id"]) == ("matched", B, 0x3001)
    assert c3["header_valid"] is None
    assert (c3["header_error_bits"], c3["payload_error_bits"]) == (3, 1)
    assert c3["error_bit_offsets"] == [*FROM_BITS, PAYLOAD_BIT]
    assert [b["block"] for b in c3["blocks"]] == [1, 3]
    assert c3["pattern"] == "mixed"
    assert (c3["relay_byte_suspect"], c3["hop_limit_suspect"], c3["near_miss"]) == (
        True,
        False,
        False,
    )


def test_two_equally_close_packets_leave_a_frame_unverified(corrupt_db) -> None:
    """Guards the runner-up rule: C4 is one bit from packet 0x3000 and one from 0x3001, so it
    matches neither, though its header passes every plausibility check."""
    _, frames = _corrupt_frames(corrupt_db)
    c4 = frames[330_000]
    assert (c4["tier"], c4["reason"], c4["candidates"]) == ("unverified", "ambiguous", 2)
    assert (c4["best"]["error_bits"], c4["runner_up"]["error_bits"]) == (1, 1)
    # Close enough (1 of 429 bits, under 0.125), but the runner-up is as close, not twice as far.
    assert (c4["best_error_fraction"], c4["max_error_fraction"]) == (0.0023, 0.125)
    assert (c4["runner_up_ratio"], c4["runner_up_factor"]) == (1.0, 2)
    assert c4["plausible"] is True
    assert "sender" not in c4 and "error_bits" not in c4


def test_an_unmatched_frame_reports_each_plausibility_check_as_maybe(corrupt_db) -> None:
    """Guards the unverified tier: C5 matches no good copy; its header as read sits under
    `maybe`, and an unknown sender, hop_start below hop_limit and an unseen channel hash each
    fail their check."""
    _, frames = _corrupt_frames(corrupt_db)
    c5 = frames[400_000]
    assert (c5["tier"], c5["reason"], c5["best"]) == ("unverified", "no_candidate", None)
    assert (c5["best_error_fraction"], c5["runner_up_ratio"]) == (None, None)
    m = c5["maybe"]
    assert (m["from_id"], m["packet_id_hex"], m["hop_start"], m["hop_limit"]) == (
        "!deadbeef",
        "0x00009999",
        1,
        5,
    )
    assert (m["channel_hash"], m["relay_byte"]) == (0x77, 0x42)
    assert c5["checks"] == {
        "from_in_nodedb": False,
        "hops": False,
        "channel_hash_seen": False,
        "size": True,
    }
    assert c5["plausible"] is False


def test_a_copy_of_the_same_packet_starting_at_the_burst_is_the_likely_collider(corrupt_db) -> None:
    """Guards the collider search: C8's burst starts in block 9, and packet 0x2002's copy via
    0xc3 started 14.9 ms later, within a block: the same packet, relayed by another node."""
    _, frames = _corrupt_frames(corrupt_db)
    c8 = frames[530_000]
    assert (c8["tier"], c8["pattern"], c8["near_miss"]) == ("matched", "burst", True)
    first = C0 + 530_000 - LONGFAST_56_MS + BLOCK1_MS + 8 * BLOCK_MS
    assert c8["first_error_ms"] == round(first)
    assert c8["collider"] == "same_packet"
    [hit] = c8["colliders"]
    assert (hit["kind"], hit["sender_id"], hit["packet_id_hex"], hit["relay_byte"]) == (
        "frame",
        "!88880088",
        "0x00002002",
        0xC3,
    )
    assert hit["offset_ms"] == round(C0 + 530_574 - LONGFAST_56_MS - first, 1) == 14.9
    assert (hit["verified"], hit["same_packet"], hit["overlaps"]) == (True, True, True)


def _with_cr(db: Path, *updates: tuple[str, tuple]) -> Path:
    conn = sqlite3.connect(db)
    for sql, args in updates:
        conn.execute(sql, args)
    conn.commit()
    conn.close()
    return db


def test_a_copys_coding_rate_times_it_when_meshtasticd_did_not(tmp_path) -> None:
    """Guards airtime with rx_frame.cr: R1's copy of packet 100 carried 4/8 and no airtime, so
    it is timed at 4/8 (1542.1 ms, not LongFast's 4/5 1050.6); its copy of 101 also carried
    4/8 but meshtasticd timed it at 1234 ms, which wins; a copy with cr 9, not a LoRa coding
    rate, and the copies with neither fall back to the session's 4/5. Link quality lists each
    transmitter's coding rates: R1 4/8 twice and 4/7 once, A (its own frames) 4/5 once."""
    db = _with_cr(
        _build(tmp_path / "cr.db"),
        ("UPDATE rx_frame SET cr = 8 WHERE packet_id = 100 AND relay_byte = 0xA1", ()),
        (
            "UPDATE rx_frame SET cr = 8, airtime_ms = 1234 WHERE packet_id = 101 AND relay_byte = ?",
            (0xA1,),
        ),
        ("UPDATE rx_frame SET cr = 9 WHERE packet_id = 200 AND relay_byte = 0xA1", ()),
        ("UPDATE rx_frame SET cr = 7 WHERE packet_id = 400", ()),
        ("UPDATE rx_frame SET cr = 5 WHERE packet_id = 100 AND relay_byte = 0x01", ()),
    )
    at8 = meshmap.lora_airtime_ms(106, 11, 250, 8, 16)
    at7 = meshmap.lora_airtime_ms(106, 11, 250, 7, 16)
    assert round(at8, 1) == 1542.1
    with meshmap.open_db(db) as m:
        r1 = _by(m.relays()["relays"], "relay_byte")[0xA1]
        lq = _by(m.link_quality()["links"], "id")
    assert r1["airtime_ms"] == round(at8 + 1234 + at7 + 2 * LONGFAST_106_MS, 1)
    assert lq["!222200a1"]["coding_rates"] == [
        {"cr": 7, "frames": 1},
        {"cr": 8, "frames": 2},
        {"cr": 9, "frames": 1},
    ]
    assert lq["!11110001"]["coding_rates"] == [{"cr": 5, "frames": 1}]
    assert lq["!333300b2"]["coding_rates"] == []


def test_an_outlier_copys_coding_rate_is_left_out_like_its_snr(pi_db) -> None:
    """Guards coding rates against outliers: relay:0xf0's -20.25 dB copy (packet 99) lies
    outside its main SNR cluster, so another node may have sent it; its 4/8 is left out, as
    its SNR is, and the 48 main-cluster copies give 4/5."""
    db = _with_cr(
        pi_db,
        ("UPDATE rx_frame SET cr = 5 WHERE relay_byte = 0xF0", ()),
        ("UPDATE rx_frame SET cr = 8 WHERE packet_id = 99", ()),
    )
    with meshmap.open_db(db) as m:
        f0 = _by(m.link_quality()["links"], "id")["relay:0xf0"]
    assert (f0["frames"], f0["outlier_frames"]) == (49, 1)
    assert f0["coding_rates"] == [{"cr": 5, "frames": 48}]


def test_cli_prints_each_neighbours_coding_rates(tmp_path, capsys) -> None:
    """Guards the link-quality line: the coding rates a neighbour's frames carried, with how
    many frames each."""
    from meshtastic_mcp import __main__ as cli

    db = _with_cr(
        _build(tmp_path / "cr.db"),
        ("UPDATE rx_frame SET cr = 8 WHERE relay_byte = 0xA1 AND packet_id IN (100, 101)", ()),
        ("UPDATE rx_frame SET cr = 7 WHERE packet_id = 400", ()),
    )
    with pytest.raises(SystemExit):
        cli.main(["meshmap", "link-quality", "--db", str(db)])
    out = capsys.readouterr().out
    line = next(x for x in out.splitlines() if x.startswith("  !222200a1"))
    assert line.endswith("  cr 4/7 x1  cr 4/8 x2")
    assert "  cr 4/" not in next(x for x in out.splitlines() if x.startswith("  !333300b2"))


def test_a_database_without_the_cr_column_times_copies_at_the_sessions_rate(tmp_path) -> None:
    """Guards older databases: one written before rx_frame.cr times every copy at the
    session's 4/5, as before, and lists no coding rates."""
    db = _with_cr(_build(tmp_path / "old.db"), ("ALTER TABLE rx_frame DROP COLUMN cr", ()))
    with meshmap.open_db(db) as m:
        r1 = _by(m.relays()["relays"], "relay_byte")[0xA1]
        lq = _by(m.link_quality()["links"], "id")
    assert r1["airtime_ms"] == round(5 * LONGFAST_106_MS, 1)
    assert all(e["coding_rates"] == [] for e in lq.values())


def test_a_colliders_coding_rate_sets_when_it_started(tmp_path) -> None:
    """Guards collider timing with rx_frame.cr: packet 0x2002's copy via 0xc3 carried 4/8, so
    it was on air longer and started earlier than at the session's 4/5: its offset from C8's
    first error moves back by the difference."""
    db = _with_cr(
        _build_corrupt(tmp_path / "corrupt.db"),
        ("UPDATE rx_frame SET cr = 8 WHERE packet_id = ? AND relay_byte = ?", (0x2002, 0xC3)),
    )
    _, frames = _corrupt_frames(db)
    c8 = frames[530_000]
    first = C0 + 530_000 - LONGFAST_56_MS + BLOCK1_MS + 8 * BLOCK_MS
    hit = next(h for h in c8["colliders"] if h["relay_byte"] == 0xC3)
    at8 = meshmap.lora_airtime_ms(56, 11, 250, 8, 16)
    assert hit["offset_ms"] == round(C0 + 530_574 - at8 - first, 1)
    assert hit["offset_ms"] < 14.9


def test_corrupt_summary_counts_tiers_patterns_near_misses_and_ratio(corrupt_db) -> None:
    """Guards the summary: four matched, two unverified, one header error with no bytes
    (counted, never listed); near misses per relay byte; one same-packet collider; and the
    hour's 7 corrupt against 9 good frames."""
    r, frames = _corrupt_frames(corrupt_db)
    assert r["tiers"] == {"matched": 4, "unverified": 2, "header_error": 1, "no_bytes": 0}
    assert r["patterns"] == {"burst": 2, "scattered": 1, "mixed": 1, "clean": 0}
    assert r["near_misses_by_relay_byte"] == {"0xb2": 2}
    assert r["same_packet_colliders"] == 1
    assert 420_000 not in frames and r["total"] == 6
    assert [f["rx_time_ms"] - C0 for f in r["frames"]][:2] == [530_000, 400_000]
    [bucket] = r["buckets"]
    assert (bucket["corrupt"], bucket["good"], bucket["corrupt_ratio"]) == (7, 9, 0.438)


def test_corrupt_rows_with_a_valid_header_but_no_bytes_are_counted_never_matched(
    tmp_path,
) -> None:
    """Guards the no_bytes tier: the firmware leaves raw NULL when the radio read failed before
    filling the buffer (header_valid 1, or unknown), and SQLite stores a zero-length read as an
    empty blob. Both rows, beside good copies they could otherwise be compared with, count as
    no_bytes, are not listed, and add nothing to a relay's corrupt_copies."""
    path = _build_corrupt(
        tmp_path / "no-bytes.db", corrupt=[*CORRUPT, (300_100, 1, None), (300_200, None, b"")]
    )
    with meshmap.open_db(path) as db:
        r = db.corrupt()
        relays = _by(db.relays()["relays"], "relay_byte")
    assert r["tiers"] == {"matched": 4, "unverified": 2, "header_error": 1, "no_bytes": 2}
    assert {300_100, 300_200}.isdisjoint(f["rx_time_ms"] - C0 for f in r["frames"])
    assert r["total"] == 6
    assert sum(b["corrupt"] for b in r["buckets"]) == len(CORRUPT) + 2
    assert relays[0xA1]["corrupt_copies"] == 1


def test_corrupt_match_window_and_error_fraction_are_parameters(corrupt_db, capsys) -> None:
    """Guards the parameters: a 10 s window leaves C1, 20 s from its good copies, with no
    candidate, and a 1/50 error fraction turns C2's 20 of 429 bits too far."""
    _, frames = _corrupt_frames(corrupt_db, match_window_s=10)
    assert (frames[20_000]["tier"], frames[20_000]["reason"]) == ("unverified", "no_candidate")
    _, frames = _corrupt_frames(corrupt_db, max_error_fraction=0.02)
    assert (frames[130_000]["tier"], frames[130_000]["reason"]) == ("unverified", "too_far")
    # 20 of 429 bits is 0.0466, over 0.02; B's 0x4000, the runner-up, is 169 bits off.
    c2 = frames[130_000]
    assert (c2["best_error_fraction"], c2["max_error_fraction"]) == (0.0466, 0.02)
    assert c2["runner_up_ratio"] == 8.45
    assert frames[20_000]["tier"] == "matched"
    from meshtastic_mcp import __main__ as cli

    with pytest.raises(SystemExit):
        cli.main(["meshmap", "corrupt", "--max-error-fraction", "0.02", "--db", str(corrupt_db)])
    assert "unverified (too_far: best !11110001 0x00001002 20/429 bits = 0.0466 > 0.02)" in (
        capsys.readouterr().out
    )
    with (
        meshmap.open_db(corrupt_db) as db,
        pytest.raises(meshmap.MeshMapError, match="match_window_s"),
    ):
        db.corrupt(match_window_s=0)


def test_without_a_session_row_matches_stand_but_timing_is_unknown(tmp_path) -> None:
    """Guards the timing's dependency on the session: without modem settings a match still
    stands, but blocks, pattern and collider are unknown and a note says so."""
    r, frames = _corrupt_frames(_build_corrupt(tmp_path / "nosession.db", session=False))
    c1 = frames[20_000]
    assert (c1["tier"], c1["error_bits"], c1["blocks"], c1["pattern"]) == ("matched", 1, [], None)
    assert (c1["airtime_ms"], c1["first_error_ms"], c1["collider"]) == (None, None, None)
    assert any("no session row for their modem settings" in n for n in r["notes"])


def test_relays_count_matched_corrupt_copies_per_relay_byte(corrupt_db) -> None:
    """Guards corrupt_copies: C2 counts for 0xa1, C1 and C8 for 0xb2, which carried no good
    relayed copy and so has no entry. C3's relay byte is suspect and C4 is unverified, so
    neither counts, though both read 0xa1."""
    with meshmap.open_db(corrupt_db) as db:
        r = db.relays()
    relays = _by(r["relays"], "relay_byte")
    assert relays[0xA1]["corrupt_copies"] == 1
    assert relays[0xC3]["corrupt_copies"] == 0
    assert 0xB2 not in relays and r["corrupt_copies_unlisted"] == 2


def test_a_database_without_rx_corrupt_or_payload_still_reads(tmp_path) -> None:
    """Guards older v1 databases: one written before MeshMap kept CRC-failed frames has neither
    rx_corrupt nor rx_frame.payload; summary and relays still read it and say so, and the
    corrupt analysis comes back empty."""
    path = tmp_path / "old.db"
    ddl = (SCHEMA_DIR / "schema_v1.sql").read_text()
    ddl = ddl.replace(",\n  payload BLOB)", ")")
    start = ddl.index("CREATE TABLE rx_corrupt")
    end = ddl.index("\n", ddl.index("CREATE INDEX rx_corrupt_time")) + 1
    ddl = ddl[:start] + ddl[end:]
    conn = sqlite3.connect(path)
    conn.executescript(ddl)
    conn.execute("PRAGMA user_version=1")
    conn.close()
    with meshmap.open_db(path) as db:
        assert (db.has_corrupt, db.has_payload) == (False, False)
        s, r, c = db.summary(), db.relays(), db.corrupt()
    assert "rx_corrupt" not in s["tables"]
    assert any("no rx_corrupt table" in n for n in s["notes"])
    assert r["corrupt_copies_unlisted"] == 0
    assert c["tiers"] == dict.fromkeys(meshmap.CORRUPT_TIERS, 0) and c["frames"] == []


@pytest.mark.parametrize(
    ("dt", "snr", "implausible"),
    [
        (130_000, 4.75, False),  # C2, matched: 9.75 dB above R1's own -5.0
        (130_000, 5.0, True),  # 10 dB above
        (130_000, -15.0, True),  # 10 dB below
        (330_000, 5.0, True),  # C4, unverified: its relay byte as read is R1's too
        (20_000, 5.0, None),  # C1 via 0xb2: R2 sent nothing we heard, so no own SNR
    ],
)
def test_a_relay_byte_whose_node_never_sounds_like_the_frame_is_flagged(
    tmp_path, dt, snr, implausible
) -> None:
    """Guards the relay SNR hint: every good copy R1 (0xa1) relayed came in at -5.0 dB, so a
    corrupt frame read as relayed by 0xa1 at 10 dB or more either side of that is flagged; the
    byte is wrong or something stronger overlapped. The relay attribution is left as read."""
    db = _build_corrupt(tmp_path / "c.db")
    conn = sqlite3.connect(db)
    conn.execute("UPDATE rx_corrupt SET snr = ? WHERE rx_time_ms = ?", (snr, C0 + dt))
    conn.commit()
    conn.close()
    _, frames = _corrupt_frames(db)
    f = frames[dt]
    assert f["relay_snr_implausible"] is implausible
    if implausible is not None:
        assert (f["relay_resolved_id"], f["relay_own_snr_db"]) == ("!222200a1", -5.0)
        assert f["relay_candidate_snrs"] == [{"id": "!222200a1", "own_snr_db": -5.0}]
    assert f["relay_snr_note"] is None
    if f["tier"] == "matched" and dt == 130_000:
        assert (f["relay_byte"], f["relay_byte_seen"]) == (0xA1, True)


def _f0_corrupt_db(path: Path, snr: float, proof: bool = True) -> Path:
    """The field 0xf0 byte (`_field_f0_db`, 88f0's reply copy unnamed so d8ac resolves the
    byte by traceroute) plus one CRC-failed frame read as relayed by 0xf0 at `snr`."""
    _field_f0_db(path, n2_traced=False, proof=proof)
    conn = sqlite3.connect(path)
    raw = _frame(ORIG, 0x77, 3, 1, 0xF0, _payload(5))
    conn.execute(
        "INSERT INTO rx_corrupt VALUES (?, ?, ?, -125, NULL, -7, 1, ?)",
        (T0 + 250, len(raw), snr, raw),
    )
    conn.commit()
    conn.close()
    return path


F0_FITS_88F0 = "fits !e66788f0, the other node on 0xf0"


@pytest.mark.parametrize(
    ("proof", "snr", "implausible", "note"),
    [
        (True, -20.75, False, F0_FITS_88F0),  # the field near miss: 88f0's -19.5 fits
        (True, -9.75, False, F0_FITS_88F0),  # 9.75 dB from 88f0
        (True, -9.5, True, None),  # 10 dB from 88f0, 15.75 dB from d8ac: neither fits
        (True, -6.5, True, None),
        (True, 6.0, False, None),  # d8ac, the node the byte resolves to, fits
        (False, -20.75, True, None),  # no proven split: the weak copies are not 88f0's
    ],
)
def test_a_split_relay_byte_tests_the_frame_against_each_node_on_it(
    tmp_path, proof, snr, implausible, note
) -> None:
    """Guards the relay SNR hint on a proven split byte, the field case: 0xf0 resolves to d8ac
    (own median +6.25 dB), but its weak cluster is 88f0's (-19.5 dB). A corrupt frame via 0xf0
    at -20.75 dB fits 88f0: not flagged, and the hint names it. Flagged only when it is 10 dB
    or more from both. Without the proof the byte is not split, 88f0 has no own SNR, and the
    frame is tested against d8ac alone."""
    _, frames = _corrupt_frames(_f0_corrupt_db(tmp_path / "f0.db", snr, proof))
    [f] = frames.values()
    assert (f["relay_resolved_id"], f["relay_own_snr_db"]) == ("!0e807cf0", 6.25)
    assert (f["relay_snr_implausible"], f["relay_snr_note"]) == (implausible, note)
    split = [{"id": "!0e807cf0", "own_snr_db": 6.25}, {"id": "!e66788f0", "own_snr_db": -19.5}]
    assert f["relay_candidate_snrs"] == (split if proof else split[:1])


def test_cli_says_which_node_on_a_split_byte_fits(tmp_path, capsys) -> None:
    """Guards `meshmap corrupt` on a split byte: a frame that fits the other node says so and
    is not flagged; one that fits neither is flagged with both nodes' own SNRs."""
    from meshtastic_mcp import __main__ as cli

    with pytest.raises(SystemExit):
        cli.main(["meshmap", "corrupt", "--db", str(_f0_corrupt_db(tmp_path / "a.db", -20.75))])
    out = capsys.readouterr().out
    assert "  relay SNR fits !e66788f0, the other node on 0xf0" in out
    assert "IMPLAUSIBLE" not in out
    with pytest.raises(SystemExit):
        cli.main(["meshmap", "corrupt", "--db", str(_f0_corrupt_db(tmp_path / "b.db", -6.5))])
    out = capsys.readouterr().out
    assert (
        "RELAY SNR IMPLAUSIBLE: !0e807cf0 reaches us at +6.25 dB, this frame -6.5 dB,"
        " !e66788f0 at -19.5 dB" in out
    )


@pytest.mark.parametrize(
    ("baseline_hours", "start", "end", "implausible", "note"),
    [
        # 48 h ending at the window's end reaches back past the first frame: every frame
        # before until, 88f0's proven split included.
        (48.0, 0, 300, False, F0_FITS_88F0),
        (0, 0, 310, False, F0_FITS_88F0),  # the whole database, past until
        # 72 ms back from until: the repeat proving 0xf0 split (210 ms) falls outside, so the
        # weak cluster is nobody's and only d8ac is tested.
        (0.00002, 228, 300, True, None),
    ],
)
def test_a_narrow_window_keeps_each_relays_snr_baseline(
    tmp_path, baseline_hours, start, end, implausible, note
) -> None:
    """Pins the narrow-window field case: `corrupt --since 17:37:00 --until 17:38:00` flagged
    a -20.75 dB frame via 0xf0 because 88f0's own SNR was taken inside the window, which held
    none of its frames. The own SNRs and the split behind them read `baseline_hours` ending at
    the window's end whatever the window is, and the span read is reported."""
    r, frames = _corrupt_frames(
        _f0_corrupt_db(tmp_path / "f0.db", -20.75),
        since=T0 + 240,
        until=T0 + 300,
        baseline_hours=baseline_hours,
    )
    [f] = frames.values()
    assert (f["relay_snr_implausible"], f["relay_snr_note"]) == (implausible, note)
    assert (r["baseline_hours"], r["baseline_start_ms"], r["baseline_end_ms"]) == (
        baseline_hours,
        T0 + start,
        T0 + end,
    )
    assert r["baseline_end_iso"] == meshmap.iso_ms(T0 + end)
    assert r["baseline_span_h"] == round((end - start) / 3_600_000, 2)


@pytest.mark.parametrize("hours", [-1, 8760.5])
def test_corrupt_refuses_a_baseline_outside_its_range(tmp_path, hours) -> None:
    with (
        meshmap.open_db(_f0_corrupt_db(tmp_path / "f0.db", -20.75)) as db,
        pytest.raises(meshmap.MeshMapError, match="baseline_hours must be 0"),
    ):
        db.corrupt(baseline_hours=hours)


def test_cli_prints_the_relay_snr_baseline_span(tmp_path, capsys) -> None:
    """Guards `meshmap corrupt --baseline-hours`: the span the relay SNR baselines read is
    printed, and 0 says it is the whole database."""
    from meshtastic_mcp import __main__ as cli

    db = str(_f0_corrupt_db(tmp_path / "f0.db", -20.75))
    since, until = str(T0 + 240), str(T0 + 300)
    with pytest.raises(SystemExit):
        cli.main(["meshmap", "corrupt", "--db", db, "--since", since, "--until", until])
    out = capsys.readouterr().out
    first, last = meshmap.iso_ms(T0), meshmap.iso_ms(T0 + 300)
    assert f"  relay SNR baselines: {first} to {last} (0 h)\n" in out
    assert "  relay SNR fits !e66788f0, the other node on 0xf0" in out
    with pytest.raises(SystemExit):
        cli.main(["meshmap", "corrupt", "--db", db, "--until", until, "--baseline-hours", "0"])
    out = capsys.readouterr().out
    last = meshmap.iso_ms(T0 + 310)
    assert f"  relay SNR baselines: {first} to {last} (0 h, whole database)\n" in out


def test_cli_flags_an_implausible_relay_snr(tmp_path, capsys) -> None:
    from meshtastic_mcp import __main__ as cli

    db = _build_corrupt(tmp_path / "c.db")
    conn = sqlite3.connect(db)
    conn.execute("UPDATE rx_corrupt SET snr = 5.0 WHERE rx_time_ms = ?", (C0 + 130_000,))
    conn.commit()
    conn.close()
    with pytest.raises(SystemExit):
        cli.main(["meshmap", "corrupt", "--db", str(db)])
    out = capsys.readouterr().out
    assert "RELAY SNR IMPLAUSIBLE: !222200a1 reaches us at -5 dB, this frame +5 dB" in out
    assert out.count("RELAY SNR IMPLAUSIBLE") == 1


def test_cli_prints_corrupt_frames(corrupt_db, capsys) -> None:
    from meshtastic_mcp import __main__ as cli

    with pytest.raises(SystemExit) as exit_:
        cli.main(["meshmap", "corrupt", "--db", str(corrupt_db)])
    assert exit_.value.code == 0
    out = capsys.readouterr().out
    assert "matched 4  unverified 2  header errors 1  no bytes 0" in out
    assert "!88880088 0x00002002  20 bits (header 0)  blocks [9,10]  burst  relay 0xb2" in out
    assert "PHY header ok  failed checks: from_in_nodedb, hops, channel_hash_seen" in out
    assert (
        "unverified (ambiguous: best !11110001 0x00003000 1/429 bits = 0.0023 <= 0.125,"
        " runner-up 1x as far, needs 2x)" in out
    )
    with pytest.raises(SystemExit):
        cli.main(["meshmap", "relays", "--db", str(corrupt_db)])
    assert "self 0  corrupt 1  airtime" in capsys.readouterr().out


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
def test_authorizer_denies_writes_attach_and_pragma_writes(mm_db, sql) -> None:
    with meshmap.open_db(mm_db) as db, pytest.raises(sqlite3.DatabaseError, match="not authorized"):
        db.conn.execute(sql)


def test_authorizer_allows_reading_pragmas(mm_db) -> None:
    with meshmap.open_db(mm_db) as db:
        assert db.conn.execute("PRAGMA user_version").fetchone()[0] == 1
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
def test_query_rejects_anything_but_one_select(mm_db, sql, match) -> None:
    with meshmap.open_db(mm_db) as db, pytest.raises(meshmap.MeshMapError, match=match):
        db.query(sql)


def test_query_returns_rows_and_hex_blobs(mm_db) -> None:
    with meshmap.open_db(mm_db) as db:
        r = db.query("/* first */ SELECT packet_id, payload FROM remote_report ORDER BY packet_id;")
    assert r["columns"] == ["packet_id", "payload"]
    assert r["rows"] == [[400, "0a00"], [401, "0a00"]]
    assert (r["row_count"], r["truncated"]) == (2, False)


def test_query_row_cap_holds(mm_db) -> None:
    many = "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 5000) SELECT i FROM n"
    with meshmap.open_db(mm_db) as db:
        r = db.query(many, limit=1000)
        assert (r["row_count"], r["truncated"], len(r["rows"])) == (1000, True, 1000)
        with pytest.raises(meshmap.MeshMapError, match="between 1 and 1000"):
            db.query(many, limit=1001)


def test_query_time_limit_stops_a_runaway_query(mm_db, monkeypatch) -> None:
    monkeypatch.setattr(meshmap, "QUERY_TIME_LIMIT_S", 0.0)
    forever = "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n) SELECT max(i) FROM n"
    with meshmap.open_db(mm_db) as db, pytest.raises(meshmap.MeshMapError, match="stopped"):
        db.query(forever)


# ---------- opening ----------------------------------------------------------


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


def test_unreadable_file_suggests_the_group_or_a_snapshot(mm_db, monkeypatch) -> None:
    monkeypatch.setattr(meshmap.os, "access", lambda *_: False)
    with pytest.raises(meshmap.MeshMapError, match=r"usermod -aG .*backup"):
        meshmap.open_db(mm_db)


def test_db_resolution_prefers_arg_then_env_then_default(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv(meshmap.DB_ENV, raising=False)
    assert meshmap.resolve_db() == meshmap.DEFAULT_DB
    monkeypatch.setenv(meshmap.DB_ENV, str(tmp_path))
    assert meshmap.resolve_db() == tmp_path / "meshmap.db"
    assert meshmap.resolve_db(tmp_path / "x.db") == tmp_path / "x.db"


def test_a_live_wal_database_reads_while_a_writer_holds_it(tmp_path) -> None:
    db = _build(tmp_path / "meshmap.db")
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


def test_snapshot_writes_a_readable_single_file_copy(mm_db, tmp_path) -> None:
    dest = tmp_path / "copies" / "snap.db"
    r = meshmap.snapshot(mm_db, dest)
    assert (r["path"], r["schema_version"], r["frames"]) == (str(dest), 1, len(FRAMES))
    assert not Path(f"{dest}-wal").exists()
    with meshmap.open_db(dest) as copy:
        assert copy.summary()["tables"]["rx_frame"] == len(FRAMES)
    with pytest.raises(meshmap.MeshMapError, match="already exists"):
        meshmap.snapshot(mm_db, dest)


def test_snapshot_defaults_into_the_mcp_data_dir(mm_db, tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("MESHTASTIC_MCP_DATA_DIR", str(tmp_path / "data"))
    r = meshmap.snapshot(mm_db)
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
        ("meshmap_nodes", {"since": "-1h"}),
        ("meshmap_topology", {}),
        ("meshmap_link_quality", {"since": "-1h"}),
        ("meshmap_noise_floor", {"bucket_s": 600}),
        ("meshmap_mobility", {"bucket_s": 600}),
        ("meshmap_mobility", {"known_fixed": ["!11110001", "!0a0a0a0a"]}),
        ("meshmap_packet", {"sender": "!11110001", "packet_id": 100}),
        ("meshmap_redundancy", {"until": T0 + 9000}),
        ("meshmap_corrupt", {"bucket_s": 600, "baseline_hours": 0}),
        ("meshmap_reach", {"tz_offset_min": 60}),
        ("meshmap_reach", {"mode": "direct", "units": "mi", "bands": [5]}),
        ("meshmap_links", {}),
        ("meshmap_relays", {}),
        ("meshmap_traceroutes", {"unknown_only": True}),
        ("meshmap_traceroutes", {"per_copy": True}),
        ("meshmap_query", {"sql": "SELECT * FROM remote_report"}),
    ],
)
@pytest.mark.parametrize("session", [True, False])
def test_tool_results_satisfy_their_schemas(server, tmp_path, name, args, session) -> None:
    db = _build(tmp_path / "meshmap.db", session=session, nodedb=NODEDB)
    result = _call(server, name, {**args, "db": str(db)})
    assert result.is_error is False, result.content


@pytest.mark.parametrize(
    "name",
    [
        "meshmap_nodes",
        "meshmap_links",
        "meshmap_relays",
        "meshmap_topology",
        "meshmap_link_quality",
        "meshmap_noise_floor",
        "meshmap_mobility",
    ],
)
def test_tool_results_on_the_pi_capture_satisfy_their_schemas(server, pi_capture_db, name) -> None:
    """Guards the output schemas against real data: repeat proofs, splits, floors and
    direct-delivery ratios from the Pi capture validate against each tool's outputSchema."""
    result = _call(server, name, {"db": str(pi_capture_db)})
    assert result.is_error is False, result.content


@pytest.mark.parametrize("session", [True, False])
@pytest.mark.parametrize("name", ["meshmap_corrupt", "meshmap_relays", "meshmap_summary"])
def test_tool_results_on_corrupt_frames_satisfy_their_schemas(
    server, tmp_path, name, session
) -> None:
    """Guards the output schemas of every corrupt-frame tier: matched with blocks and colliders,
    unverified with its header as read, and the untimed matches of a database with no session."""
    db = _build_corrupt(tmp_path / "corrupt.db", session=session)
    result = _call(server, name, {"db": str(db)})
    assert result.is_error is False, result.content
    if name == "meshmap_corrupt":
        assert result.structured_content["tiers"]["matched"] == 4


@pytest.mark.parametrize(
    "name", ["meshmap_relays", "meshmap_links", "meshmap_topology", "meshmap_link_quality"]
)
def test_tool_results_with_an_elimination_split_satisfy_their_schemas(
    server, tmp_path, name
) -> None:
    """Guards the output schemas of a split by elimination: evidence `elimination` with a null
    evidence_snr, and method snr_split_by_elimination."""
    db = _field_f0_db(tmp_path / "f0.db", n1_direct_snr=None, n1_tr_snr=0.0)
    result = _call(server, name, {"db": str(db)})
    assert result.is_error is False, result.content
    assert "split by elimination" in str(result.structured_content["notes"])


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("meshmap_links", {}),
        ("meshmap_topology", {}),
        ("meshmap_link_quality", {}),
        ("meshmap_packet", {"sender": "!f0cfe97e", "packet_id": 901}),
    ],
)
def test_tool_results_with_traceroute_copies_satisfy_their_schemas(
    server, tmp_path, name, args
) -> None:
    """Guards the output schemas of per-copy attribution: method traceroute_copy on a link part
    and on a packet copy's relay; topology and link quality place the copy under its node."""
    db = _field_f0_db(tmp_path / "f0.db", proof=False, n1_direct_snr=None, n1_tr_snr=0.0)
    result = _call(server, name, {"db": str(db), **args})
    assert result.is_error is False, result.content
    shown = "traceroute_copy" if name in ("meshmap_links", "meshmap_packet") else "!e66788f0"
    assert shown in str(result.structured_content)


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("meshmap_relays", {}),
        ("meshmap_links", {}),
        ("meshmap_packet", {"sender": "!0a0a0a0a", "packet_id": 100}),
    ],
)
def test_tool_results_with_an_anchor_satisfy_their_schemas(server, tmp_path, name, args) -> None:
    """Guards the output schemas of an anchored byte: `anchor`, `nearest_evidence` and the
    methods snr_anchor and snr_nearest."""
    result = _call(server, name, {"db": str(_anchor_f0_db(tmp_path / "f0.db")), **args})
    assert result.is_error is False, result.content
    assert "snr_anchor" in str(result.structured_content)


def test_snapshot_tool_result_satisfies_its_schema(server, mm_db, tmp_path) -> None:
    result = _call(server, "meshmap_snapshot", {"db": str(mm_db), "dest": str(tmp_path / "s.db")})
    assert result.is_error is False, result.content


def test_tool_errors_are_tool_errors(server, tmp_path) -> None:
    result = _call(server, "meshmap_summary", {"db": str(tmp_path / "absent.db")})
    assert result.is_error is True
    assert "no meshmap database" in str(result.content)


# ---------- frequency error (schema v2) ------------------------------------------
#
# The corrupt fixture migrated to v2. Good copies in time order get fei_hz 1000, 1010, ...
# and alternate cr 4/7, 4/5; CRC-failed frames in time order get 5000, 5100, ... The four
# matched failures: C1 (20 s, relay 0xB2), C2 (130 s, 0xA1), C3 (230 s, 0xA1 but its relay
# byte sits in an errored block) and C8 (530 s, 0xB2).


def _fei_db(path: Path, *, fei: bool = True) -> Path:
    _build_corrupt(path)
    _to_v2(path)
    if not fei:
        return path
    conn = sqlite3.connect(path)
    good = conn.execute("SELECT rowid FROM rx_frame ORDER BY rx_time_ms").fetchall()
    for i, (rid,) in enumerate(good):
        conn.execute(
            "UPDATE rx_frame SET fei_hz = ?, cr = ? WHERE rowid = ?",
            (1000 + 10 * i, 5 if i % 2 else 7, rid),
        )
    bad = conn.execute("SELECT rowid FROM rx_corrupt ORDER BY rx_time_ms").fetchall()
    for i, (rid,) in enumerate(bad):
        conn.execute("UPDATE rx_corrupt SET fei_hz = ? WHERE rowid = ?", (5000 + 100 * i, rid))
    conn.commit()
    conn.close()
    return path


def _by_transmitter(r: dict) -> dict:
    return {
        (t["node_id"] if t["kind"] == "direct" else f"0x{t['relay_byte']:02x}"): t
        for t in r["transmitters"]
    }


def test_fei_is_grouped_by_transmitter_and_coding_rate_with_confirmed_failures(tmp_path) -> None:
    """Guards meshmap_fei, built to test whether a relay's transmitter drifts on long frames:
    a copy's transmitter is its sender when heard direct and its relay byte when relayed, so
    one relay's copies of many senders pool together; its good copies split by coding rate;
    a CRC-failed frame counts toward a transmitter only when a good copy matches it and the
    byte naming the transmitter is not in an errored block (C3 is left unattributed). The
    common offset is the median of the transmitters' medians, and each offset is taken from
    it, so this radio's own crystal error cancels."""
    with meshmap.open_db(_fei_db(tmp_path / "fei.db")) as db:
        r = db.fei(min_frames=1)
    assert (r["frames"], r["frames_with_fei"], r["corrupt"], r["corrupt_with_fei"]) == (9, 9, 7, 7)
    assert r["common_offset_hz"] == 1037.5  # median of 1000, 1030, 1045, 1080
    t = _by_transmitter(r)
    assert set(t) == {"0xa1", "0xb2", "0xc3", meshmap.node_id(A), meshmap.node_id(B)}
    a1 = t["0xa1"]
    assert (a1["frames"], a1["fei_hz"]["median"], a1["offset_from_common_hz"]) == (6, 1045.0, 7.5)
    assert a1["resolved_id"] == meshmap.node_id(R1)
    assert [(b["cr"], b["frames"], b["fei_hz"]["median"]) for b in a1["by_cr"]] == [
        (5, 3, 1050.0),
        (7, 3, 1040.0),
    ]
    assert (a1["corrupt_frames"], a1["corrupt_fei_hz"]["median"]) == (1, 5100.0)
    assert a1["corrupt_minus_good_median_hz"] == 4055.0
    assert (t[meshmap.node_id(A)]["frames"], t[meshmap.node_id(A)]["offset_from_common_hz"]) == (
        1,
        -37.5,
    )
    b2 = t["0xb2"]
    assert (b2["frames"], b2["corrupt_frames"], b2["corrupt_fei_hz"]["median"]) == (0, 2, 5300.0)
    assert b2["offset_from_common_hz"] is None and b2["corrupt_minus_good_median_hz"] is None
    # C3 (relay byte in an errored block), C4 (ambiguous), C5 (unverified), the header error
    assert (r["corrupt_unattributed"], r["corrupt_unattributed_fei_hz"]["median"]) == (4, 5350.0)
    assert r["transmitters"][0] is a1  # busiest first


def test_fei_min_frames_leaves_out_sparse_transmitters_and_their_medians(tmp_path) -> None:
    """Guards min_frames: a transmitter with fewer good plus failed frames is left out, and the
    common offset takes only the medians of transmitters with min_frames good copies, so one
    stray copy cannot move it."""
    with meshmap.open_db(_fei_db(tmp_path / "fei.db")) as db:
        r = db.fei(min_frames=2)
    assert set(_by_transmitter(r)) == {"0xa1", "0xb2"}
    assert r["common_offset_hz"] == 1045.0
    assert _by_transmitter(r)["0xa1"]["offset_from_common_hz"] == 0.0


def test_fei_without_the_column_or_its_values_says_why(tmp_path) -> None:
    """Guards the empty cases: a v1 database has no fei_hz at all, and a v2 one whose radio
    reports none (or a recorded one) has only NULLs; each returns no transmitters and a note
    instead of an error or a misleading zero."""
    with meshmap.open_db(_build_corrupt(tmp_path / "v1.db")) as db:
        r = db.fei()
    assert (r["transmitters"], r["frames"]) == ([], 0)
    assert any("schema v1 has no fei_hz" in n for n in r["notes"])
    with meshmap.open_db(_fei_db(tmp_path / "null.db", fei=False)) as db:
        r = db.fei()
    assert (r["transmitters"], r["frames"], r["frames_with_fei"]) == ([], 9, 0)
    assert r["corrupt_with_fei"] == 0
    assert any("no LoRa copy has fei_hz" in n for n in r["notes"])


@pytest.mark.parametrize("fei", [True, False])
def test_fei_tool_result_satisfies_its_schema(server, tmp_path, fei) -> None:
    """Guards meshmap_fei's outputSchema with direct and relay-byte transmitters, unresolved
    bytes, failures with no good copies, and the empty v2 case."""
    db = _fei_db(tmp_path / "fei.db", fei=fei)
    result = _call(server, "meshmap_fei", {"db": str(db), "min_frames": 1})
    assert result.is_error is False, result.content
    assert result.structured_content["total"] == (5 if fei else 0)


# ---------- RSSI samples and noise (schema v3) ----------------------------------
#
# On the CRC-failed fixture: good copy i (time order, 0-8) has rise i and span i + 10 dB, and
# the last (F9, via 0xc3) has no samples. Failed frame j (0-6) has rise 10 (j + 1) and span
# rise + 5, and j = 5 (the header error) has none. Matched failures: C2 -> 0xa1, C1 and C7 ->
# 0xb2.


def _rssi_db(path: Path) -> Path:
    _fei_db(path)
    _to_v3(path)
    conn = sqlite3.connect(path)
    good = conn.execute("SELECT rowid, rssi FROM rx_frame ORDER BY rx_time_ms").fetchall()
    for i, (rid, rssi) in enumerate(good[:-1]):
        conn.execute(
            "UPDATE rx_frame SET rssi_n = 4, rssi_max = ?, rssi_min = ?, rssi_mean = ?"
            " WHERE rowid = ?",
            (rssi + i, rssi - 10, rssi - 1.5, rid),
        )
    bad = conn.execute("SELECT rowid, rssi FROM rx_corrupt ORDER BY rx_time_ms").fetchall()
    for j, (rid, rssi) in enumerate(bad):
        if j == 5:
            continue
        rise = 10 * (j + 1)
        conn.execute(
            "UPDATE rx_corrupt SET rssi_n = 3, rssi_max = ?, rssi_min = ?, rssi_mean = ?"
            " WHERE rowid = ?",
            (rssi + rise, rssi - 5, float(rssi), rid),
        )
    conn.commit()
    conn.close()
    return path


def test_frame_rssi_compares_failed_frames_with_good_ones_per_transmitter(tmp_path) -> None:
    """Guards meshmap_frame_rssi, built to test whether CRC failures come from bursts of
    interference: rise (the highest sample over the frame's own RSSI) and span (highest minus
    lowest) are compared between failed and good frames, overall and per transmitter, with a
    failed frame counted toward a transmitter only when a good copy matches it. Frames with no
    samples count in the totals but in no statistics, so 0xc3 (its only copy unsampled) is
    absent."""
    with meshmap.open_db(_rssi_db(tmp_path / "rssi.db")) as db:
        r = db.frame_rssi(min_frames=1)
    assert (r["frames"], r["frames_sampled"], r["corrupt"], r["corrupt_sampled"]) == (9, 8, 7, 6)
    assert (r["good"]["rise_db"]["median"], r["good"]["span_db"]["median"]) == (3.5, 13.5)
    assert r["good"]["samples_per_frame"]["median"] == 4
    bad = r["corrupt_frames"]
    assert (bad["rise_db"]["median"], bad["span_db"]["median"]) == (35.0, 40.0)
    assert r["corrupt_minus_good_median_db"] == {"rise": 31.5, "span": 26.5}
    t = _by_transmitter(r)
    assert set(t) == {"0xa1", "0xb2", meshmap.node_id(A), meshmap.node_id(B)}
    a1 = t["0xa1"]
    assert (a1["frames"], a1["rise_db"]["median"], a1["span_db"]["median"]) == (6, 4.5, 14.5)
    assert (a1["corrupt_frames"], a1["corrupt_rise_db"]["median"]) == (1, 20.0)
    assert a1["corrupt_minus_good_median_db"] == {"rise": 15.5, "span": 10.5}
    b2 = t["0xb2"]
    assert (b2["frames"], b2["corrupt_frames"], b2["corrupt_rise_db"]["median"]) == (0, 2, 40.0)
    assert b2["corrupt_minus_good_median_db"] == {"rise": None, "span": None}
    assert (t[meshmap.node_id(B)]["frames"], t[meshmap.node_id(B)]["rise_db"]["median"]) == (1, 3)
    assert r["transmitters"][0] is a1  # busiest first
    with meshmap.open_db(tmp_path / "rssi.db") as db:
        assert set(_by_transmitter(db.frame_rssi(min_frames=2))) == {"0xa1", "0xb2"}


def test_frame_rssi_without_the_columns_or_samples_says_why(tmp_path) -> None:
    """Guards the empty cases: a v2 database has no sample columns, and a v3 one recorded with
    sampling off has only NULLs; each returns no transmitters and a note saying why."""
    with meshmap.open_db(_fei_db(tmp_path / "v2.db")) as db:
        r = db.frame_rssi()
    assert (r["transmitters"], r["frames"]) == ([], 0)
    assert any("schema v2 has no RSSI samples" in n for n in r["notes"])
    off = _fei_db(tmp_path / "off.db")
    _to_v3(off)
    with meshmap.open_db(off) as db:
        r = db.frame_rssi()
    assert (r["transmitters"], r["frames"], r["frames_sampled"]) == ([], 9, 0)
    assert any("sampling is off" in n for n in r["notes"])


# Noise buckets of 60 s from NOISE0: k = 0-10, k = 6 (holding C4) unsampled. Bucket k's six 10 s
# rows r = 0-5 have n r + 1, mean M - 10 - r, min -120 - k (row 0 one lower) and max M (row 0)
# or M - 5. So its n-weighted mean is M - 13.33 where averaging the rows would give M - 12.5,
# its min and max are both on its first row, and ranking by min would order the
# buckets by k. The loud buckets hold the failures.
NOISE0 = 1_700_000_160_000
NOISE_MAX = {0: -95, 1: -60, 2: -62, 3: -96, 4: -64, 5: -97, 7: -58, 8: -98, 9: -66, 10: -99}


def _noise_db(path: Path) -> Path:
    _rssi_db(path)
    conn = sqlite3.connect(path)
    for k, m in NOISE_MAX.items():
        for r in range(6):
            conn.execute(
                "INSERT INTO noise VALUES (?, ?, ?, ?, ?)",
                (
                    NOISE0 + k * 60_000 + r * 10_000,
                    r + 1,
                    -120 - k - (r == 0),
                    m - 10 - r,
                    m if r == 0 else m - 5,
                ),
            )
    conn.commit()
    conn.close()
    return path


def test_sampled_noise_buckets_and_ranks_failures_by_loudest_sample(tmp_path) -> None:
    """Guards meshmap_sampled_noise: the 10 s noise rows are combined per bucket_s with an
    n-weighted mean, each bucket counts the good LoRa copies and CRC-failed frames received in
    it, and by_noise_max splits the sampled buckets into quartiles by their loudest sample
    with the corrupt share of each, which is how a burst-interference cause would show. A
    failure in an unsampled bucket is counted apart; `buckets` keeps the newest `limit`."""
    with meshmap.open_db(_noise_db(tmp_path / "noise.db")) as db:
        r = db.sampled_noise(bucket_s=60)
        short = db.sampled_noise(bucket_s=60, limit=3)
    assert (r["samples"], r["buckets_sampled"], r["frames"], r["corrupt"]) == (210, 10, 9, 7)
    assert r["noise_dbm"] == {"min": -131, "mean": -92.8, "max": -58, "median_bucket_mean": -93.8}
    assert r["corrupt_in_unsampled_buckets"] == 1
    q = [(x["buckets"], x["frames"], x["corrupt"], x["corrupt_ratio"]) for x in r["by_noise_max"]]
    assert q == [(2, 0, 0, None), (3, 4, 0, 0.0), (2, 3, 2, 0.4), (3, 2, 4, 0.667)]
    assert r["by_noise_max"][3]["noise_max_dbm"] == {"min": -62, "max": -58}
    k1 = r["buckets"][1]
    assert k1["start_ms"] == NOISE0 + 60_000
    assert (k1["samples"], k1["noise_dbm"], k1["frames"], k1["corrupt"]) == (
        21,
        {"min": -122, "mean": -73.3, "max": -60},
        0,
        1,
    )
    k6 = r["buckets"][6]
    assert (k6["start_ms"], k6["samples"], k6["noise_dbm"], k6["corrupt"]) == (
        NOISE0 + 6 * 60_000,
        0,
        None,
        1,
    )
    assert (r["total"], r["truncated"], len(r["buckets"])) == (11, False, 11)
    assert (short["total"], short["truncated"]) == (11, True)
    assert [b["start_ms"] for b in short["buckets"]] == [NOISE0 + k * 60_000 for k in (8, 9, 10)]


def test_sampled_noise_bucket_s_must_be_whole_noise_rows(tmp_path) -> None:
    """Guards bucket_s: meshtasticd's noise rows are 10 s, so a bucket that is not a multiple of
    10 s would split rows between buckets; it is refused, and 10 s itself reads row by row."""
    with meshmap.open_db(_noise_db(tmp_path / "noise.db")) as db:
        with pytest.raises(meshmap.MeshMapError, match="multiple of 10"):
            db.sampled_noise(bucket_s=15)
        r = db.sampled_noise(bucket_s=10, limit=1000)
    assert r["buckets_sampled"] == 60


def test_sampled_noise_without_the_table_or_samples_says_why(tmp_path) -> None:
    with meshmap.open_db(_fei_db(tmp_path / "v2.db")) as db:
        r = db.sampled_noise()
    assert (r["buckets"], r["samples"]) == ([], 0)
    assert any("schema v2 has no noise table" in n for n in r["notes"])
    with meshmap.open_db(_rssi_db(tmp_path / "off.db")) as db:
        r = db.sampled_noise()
    assert (r["buckets_sampled"], r["corrupt"], r["by_noise_max"]) == (0, 7, [])
    assert any("sampling is off" in n for n in r["notes"])


@pytest.mark.parametrize("noise", [True, False])
def test_frame_rssi_and_sampled_noise_tool_results_satisfy_their_schemas(
    server, tmp_path, noise
) -> None:
    """Guards both tools' outputSchemas, with samples and without (sampling off)."""
    db = _noise_db(tmp_path / "n.db") if noise else _fei_db(tmp_path / "n.db")
    if not noise:
        _to_v3(db)
    for tool in ("meshmap_frame_rssi", "meshmap_sampled_noise"):
        result = _call(server, tool, {"db": str(db)})
        assert result.is_error is False, (tool, result.content)


def test_cli_frame_rssi_and_sampled_noise_print_their_own_blocks(tmp_path, capsys) -> None:
    """Guards the dashed subcommands: the CLI dispatches on the name with dashes turned to
    underscores, so `frame-rssi` and `sampled-noise` must be matched that way or they fall
    through to another analysis's arguments (`--limit` read as bucket_s) and the generic
    printer; the truncation line counts the rows shown."""
    from meshtastic_mcp import __main__ as cli

    db = str(_noise_db(tmp_path / "noise.db"))
    with pytest.raises(SystemExit) as exit_:
        cli.main(["meshmap", "sampled-noise", "--db", db, "--limit", "2"])
    assert exit_.value.code == 0
    out = capsys.readouterr().out
    assert "210 samples in 10 buckets: min -131 mean -92.8 max -58 dBm" in out
    assert "quartile 4 (max -62..-58 dBm): 3 buckets, 2 good, 4 failed, ratio 0.667" in out
    assert "(showing 2 of 11; raise --limit)" in out
    with pytest.raises(SystemExit) as exit_:
        cli.main(["meshmap", "frame-rssi", "--db", db, "--min-frames", "1", "--limit", "1"])
    assert exit_.value.code == 0
    out = capsys.readouterr().out
    assert "corrupt - good median: rise 31.5 dB, span 26.5 dB" in out
    assert "relay 0xa1 -> !222200a1: 6 good, rise median 4.5  | 1 failed, rise median 20" in out
    assert "(showing 1 of 4; raise --limit)" in out
