# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""MeshMap tools: read-only analysis of the database meshtasticd's MeshMap module records.

Always registered, like the power-meter tools: an absent or unreadable database is a
`ToolError` that says how to fix it, not a hidden tool.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, cast

from fastmcp.exceptions import ToolError

from .. import meshmap as mm
from ..schemas import (
    MeshmapLinks,
    MeshmapNodes,
    MeshmapQueryResult,
    MeshmapRelays,
    MeshmapSnapshot,
    MeshmapSummary,
    MeshmapTraceroutes,
)
from ._app import app


def _run(fn: Callable[[mm.MeshMap], dict[str, Any]], db: str | None) -> dict[str, Any]:
    try:
        return mm.run(fn, db)
    except mm.MeshMapError as exc:
        raise ToolError(str(exc)) from exc


@app.tool()
def meshmap_summary(db: str | None = None) -> MeshmapSummary:
    """Summarize a meshtasticd MeshMap database: what it holds and over what time.

    Start here. MeshMap records every copy of every frame a meshtasticd node's radio hears.
    Schema v1 has no session table, so our node and airtime are unknown; `notes` says so.

    Returns `{db, schema_version, sessions: [{started_at, our_nodenum, our_node_id, firmware,
    region_name, modem_preset_name, frequency_mhz, bandwidth_khz, spread_factor, coding_rate,
    preamble_symbols}], our_nodenums, first_rx_ms, last_rx_ms, span_hours, tables,
    frames_by_decoded, senders, self_frames, notes}`.

    Args:
        db: Path to meshmap.db or its directory; default `$MESHTASTIC_MCP_MESHMAP_DB`, then
            /var/lib/meshtasticd/meshmap.db.
    """
    return cast(MeshmapSummary, _run(lambda m: m.summary(), db))


@app.tool()
def meshmap_nodes(
    since_hours: float | None = None, limit: int = 50, db: str | None = None
) -> MeshmapNodes:
    """List the nodes a MeshMap database heard, busiest first, our own node left out.

    `direct` counts frames heard straight from the node (no hops taken, over LoRa) with
    their SNR and RSSI at our radio. A null in `hop_starts` means a pre-2.3 sender.

    Returns `{total, truncated, nodes: [{nodenum, node_id, role_name, hw_model_name,
    first_heard_ms, last_heard_ms, frames, direct: {count, snr, rssi}, decode_failures,
    hop_starts, pre_2_3}], notes}`.

    Args:
        since_hours: Only frames this many hours before the newest one; omit for all.
        limit: Most nodes to return (1-1000).
        db: Path to meshmap.db or its directory; default `$MESHTASTIC_MCP_MESHMAP_DB`, then
            /var/lib/meshtasticd/meshmap.db.
    """
    return cast(MeshmapNodes, _run(lambda m: m.nodes(since_hours, limit), db))


@app.tool()
def meshmap_links(
    since_hours: float | None = None, limit: int = 50, db: str | None = None
) -> MeshmapLinks:
    """List directed radio links seen in a MeshMap database, most samples first.

    `direct` links are senders heard with no hops taken. `relay` links name the last relay
    of a relayed frame by its relay byte, the low byte of its node number, so `src` is null
    and `ambiguous` true unless exactly one known node matches. `traceroute` links are
    consecutive hops of traceroute routes; each hop's SNR was measured by `dst`. Unknown
    hops never form a link.

    Returns `{total, truncated, links: [{evidence, src, src_id, dst, dst_id, relay_byte,
    src_candidates, ambiguous, samples, snr: {n, mean, median, min, max}, first_seen_ms,
    last_seen_ms}], notes}`.

    Args:
        since_hours: Only frames this many hours before the newest one; omit for all.
        limit: Most links to return (1-1000).
        db: Path to meshmap.db or its directory; default `$MESHTASTIC_MCP_MESHMAP_DB`, then
            /var/lib/meshtasticd/meshmap.db.
    """
    return cast(MeshmapLinks, _run(lambda m: m.links(since_hours, limit), db))


@app.tool()
def meshmap_relays(
    since_hours: float | None = None, limit: int = 50, db: str | None = None
) -> MeshmapRelays:
    """Rank the relays our radio heard by the airtime they spent on copies we already had.

    One entry per relay byte, with the known nodes that byte could be and their roles: the
    view for asking whether a ROUTER is harming the mesh. A copy is first if it was the
    first we heard of that packet, redundant otherwise; copies of our own packets count
    as self echoes. Airtime uses the session's modem settings and needs schema v2.

    Returns `{airtime_available, unknown_relay_copies, total, truncated, relays:
    [{relay_byte, candidates, ambiguous, copies, first_copies, redundant_copies,
    self_echoes, redundant_fraction, median_delay_ms, snr, hop_limit_left, airtime_ms,
    redundant_airtime_ms}], notes}`.

    Args:
        since_hours: Only frames this many hours before the newest one; omit for all.
        limit: Most relays to return (1-1000).
        db: Path to meshmap.db or its directory; default `$MESHTASTIC_MCP_MESHMAP_DB`, then
            /var/lib/meshtasticd/meshmap.db.
    """
    return cast(MeshmapRelays, _run(lambda m: m.relays(since_hours, limit), db))


@app.tool()
def meshmap_traceroutes(
    since_hours: float | None = None,
    limit: int = 50,
    unknown_only: bool = False,
    db: str | None = None,
) -> MeshmapTraceroutes:
    """List the traceroute copies a MeshMap database heard, newest first, with their routes.

    Each copy carries its forward route (`towards`) and, for a reply, its return route
    (`back`), each starting at its origin node. An `unknown` hop is a relay that forwarded
    without adding itself, usually firmware too old to; `snr_db` was measured by that hop.

    Returns `{total, truncated, traceroutes: [{rx_time_ms, sender_id, destination_id,
    packet_id, request_id, is_reply, towards: {origin_id, hops: [{nodenum, node_id, snr_db,
    unknown}]}, back, unknown_hops}], notes}`.

    Args:
        since_hours: Only copies this many hours before the newest frame; omit for all.
        limit: Most copies to return (1-1000).
        unknown_only: Only copies with at least one unknown hop.
        db: Path to meshmap.db or its directory; default `$MESHTASTIC_MCP_MESHMAP_DB`, then
            /var/lib/meshtasticd/meshmap.db.
    """
    return cast(
        MeshmapTraceroutes,
        _run(lambda m: m.traceroutes(since_hours, limit, unknown_only), db),
    )


@app.tool()
def meshmap_query(sql: str, limit: int = 200, db: str | None = None) -> MeshmapQueryResult:
    """Run one read-only SQL SELECT against a MeshMap database.

    Only a single SELECT or WITH ... SELECT runs; writes, ATTACH and PRAGMA writes are
    refused, and a query stops after 10 s. Tables: rx_frame, node, link, remote_report,
    route_hop, position, session (v2). `*_ms` columns are epoch ms, other times epoch s.

    Returns `{columns, rows, row_count, truncated}`; BLOBs come back as hex.

    Args:
        sql: One SELECT or WITH ... SELECT statement.
        limit: Most rows to return (1-1000).
        db: Path to meshmap.db or its directory; default `$MESHTASTIC_MCP_MESHMAP_DB`, then
            /var/lib/meshtasticd/meshmap.db.
    """
    return cast(MeshmapQueryResult, _run(lambda m: m.query(sql, limit), db))


@app.tool()
def meshmap_snapshot(dest: str | None = None, db: str | None = None) -> MeshmapSnapshot:
    """Copy a MeshMap database to a new single file, consistent while meshtasticd writes it.

    Uses SQLite's backup API. Analyse the copy with the other tools' `db`, or move it to
    another machine. Never overwrites an existing file.

    Returns `{source, path, bytes, schema_version, frames}`.

    Args:
        dest: The new file; default meshmap/meshmap-<time>.db under the MCP data dir.
        db: Path to meshmap.db or its directory; default `$MESHTASTIC_MCP_MESHMAP_DB`, then
            /var/lib/meshtasticd/meshmap.db.
    """
    try:
        return cast(MeshmapSnapshot, mm.snapshot(db, dest))
    except mm.MeshMapError as exc:
        raise ToolError(str(exc)) from exc
