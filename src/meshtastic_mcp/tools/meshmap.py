# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""MeshMap tools: read-only analysis of the database meshtasticd's MeshMap module records,
and `meshmap_record_*`, which records the same database from any node's client API.

Always registered, like the power-meter tools: an absent or unreadable database is a
`ToolError` that says how to fix it, not a hidden tool.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Literal, cast

from fastmcp.exceptions import ToolError

from .. import meshmap as mm
from .. import meshmap_record as mr
from ..schemas import (
    MeshmapCorrupt,
    MeshmapFei,
    MeshmapFrameRssi,
    MeshmapLinkQuality,
    MeshmapLinks,
    MeshmapMobility,
    MeshmapMqtt,
    MeshmapNodes,
    MeshmapNoiseFloor,
    MeshmapPacket,
    MeshmapQueryResult,
    MeshmapReach,
    MeshmapRecording,
    MeshmapRecordings,
    MeshmapRedundancy,
    MeshmapRelays,
    MeshmapSampledNoise,
    MeshmapSnapshot,
    MeshmapSummary,
    MeshmapTopology,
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
    Until meshtasticd writes its first session row, our node and airtime are unknown; `notes`
    says so.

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
    since: str | int | None = None,
    until: str | int | None = None,
    limit: int = 50,
    db: str | None = None,
) -> MeshmapNodes:
    """List the nodes a MeshMap database heard, busiest first, our own node left out.

    `direct` counts frames heard straight from the node (no hops taken, over LoRa) with
    their SNR and RSSI at our radio. A null in `hop_starts` means a pre-2.3 sender. Names,
    role and hardware come from the nodedb table ahead of NODEINFO. `all_undecoded` marks a
    sender none of whose packets decoded through any relay: a channel or key we do not share
    (or PKI direct messages), not a weak link, since frames failing CRC never reach rx_frame.
    `neighbour`: we decoded a frame it transmitted, one of its own with no hops used or a
    relayed copy attributed to it; `transmitted` counts those by how we know (direct, or the
    relay-byte method), so a relay whose own packets never reach us is listed too, with
    frames_originated 0. `origin_hops` is the hops its own packets took, apart from that.
    Via-MQTT copies (a gateway put the packet on air from MQTT) count as relayed copies of
    their relay, the gateway's own rebroadcast included, never as the origin's:
    `via_mqtt_frames` counts them per origin, and `mqtt_only` marks a node heard only that
    way (nothing of its own over RF, nothing it transmitted to us, NodeDB never heard it over
    RF); `mqtt_gateways` names the entry points its via-MQTT packets came through (see
    meshmap_mqtt).
    `position` is its latest
    position: its newest position packet in the window, else NodeDB's stored one (`source`),
    as degrees with `precision_bits`, `uncertainty_m` (how far the truncated position can lie
    from the true one) and `age_s`; null if none. `clock_ahead`: its fix time is over 10 min
    after we received it (NodeDB's: after the snapshot), so the sender's clock is wrong and the
    age counts from the receive (snapshot) time.

    Returns `{window_start_ms, window_end_ms, total, truncated, nodes: [{nodenum, node_id,
    role_name, hw_model_name, long_name, short_name, nodedb_last_heard_ms, first_heard_ms,
    last_heard_ms, frames_originated, via_mqtt_frames, mqtt_only, mqtt_gateways,
    direct: {count, snr, rssi}, decode_failures, packets, undecoded_packets, all_undecoded,
    hop_starts, pre_2_3, neighbour, transmitted, relayed_copies, via_mqtt_copies, origin_hops,
    position:
    {source, latitude, longitude, altitude, precision_bits, uncertainty_m,
    location_source_name, clock_ahead, age_s}}], notes}`.

    Args:
        since: Window start: relative to the newest frame ("-2h", "-30m", "-1d"), ISO 8601
            (no zone = UTC) or epoch ms; omit for the first frame.
        until: Window end, in the same forms; omit for the newest frame.
        limit: Most nodes to return (1-1000).
        db: Path to meshmap.db or its directory; default `$MESHTASTIC_MCP_MESHMAP_DB`, then
            /var/lib/meshtasticd/meshmap.db.
    """
    return cast(MeshmapNodes, _run(lambda m: m.nodes(since, until, limit), db))


@app.tool()
def meshmap_links(
    since: str | int | None = None,
    until: str | int | None = None,
    limit: int = 50,
    db: str | None = None,
) -> MeshmapLinks:
    """List directed radio links seen in a MeshMap database, most samples first.

    `direct` links are senders heard with no hops taken. `relay` links name the last relay
    of a relayed frame by its one-byte relay byte; `src` is the node it resolves to and
    `method` says how (traceroute, direct_sender, nodedb_direct, sole_candidate, snr_anchor,
    snr_split_by_elimination), or null with method ambiguous / no_candidate. A traceroute copy
    whose last route entry ends in its relay byte names its own sender; `anchor` is the
    candidate whose own SNR matches the main cluster, and with `nearest_evidence` each other
    copy goes to the candidate whose own SNR is nearest. A part made only of such copies has
    method traceroute_copy or snr_nearest. `possible_collision` flags a byte that looks
    like two nodes, and `collision_proven` with `repeat_in_packet` a byte that relayed one
    packet twice; a byte split by SNR (`split`, `split_nodes`) gives one link per node.
    `traceroute` links are consecutive traceroute hops; each hop's SNR was measured by `dst`.
    `src_self` / `dst_self` mark our own node.

    Returns `{total, truncated, links: [{evidence, src_id, src_self, dst_id, dst_self,
    relay_byte, method, candidates, possible_collision, collision_proven, repeat_in_packet,
    snr_clusters, split, split_nodes, our_byte, samples,
    snr: {n, mean, median, min, max}, first_seen_ms, last_seen_ms, via_mqtt_copies}], notes}`.

    Args:
        since: Window start: relative to the newest frame ("-2h", "-30m", "-1d"), ISO 8601
            (no zone = UTC) or epoch ms; omit for the first frame.
        until: Window end, in the same forms; omit for the newest frame.
        limit: Most links to return (1-1000).
        db: Path to meshmap.db or its directory; default `$MESHTASTIC_MCP_MESHMAP_DB`, then
            /var/lib/meshtasticd/meshmap.db.
    """
    return cast(MeshmapLinks, _run(lambda m: m.links(since, until, limit), db))


@app.tool()
def meshmap_relays(
    since: str | int | None = None,
    until: str | int | None = None,
    limit: int = 50,
    db: str | None = None,
) -> MeshmapRelays:
    """Rank the relays our radio heard by the airtime they spent on copies we already had.

    One entry per relay byte, resolved to a node where the database allows (`resolved`,
    `method`, ranked `candidates` with their evidence): the view for asking whether a ROUTER
    is harming the mesh. `possible_collision` with `snr_clusters` flags a byte shared by two
    nodes; `split_nodes` gives each its copies when their own SNRs tell them apart, else
    `outlier_copies` counts the copies outside the larger cluster. `collision_proven` means
    the byte relayed one packet twice (`repeat_in_packet` gives examples): two nodes share it
    for certain, though not which. A copy is first if it was the first we heard of that
    packet (sole if the only one), redundant otherwise, and `redundant_after_strong` counts
    redundant copies after one at 0 dB or better; copies of our own packets count as self
    echoes. Airtime is rx_frame.airtime_ms, else computed from the session row at the copy's
    rx_frame.cr (coding rate 4/cr) when recorded, else the session's rate. Via-MQTT
    copies count like any other (`via_mqtt_copies`, `via_mqtt_airtime_ms`), the gateway's own
    rebroadcast included, but never prove a collision: MQTT can deliver a packet twice.

    `corrupt_copies` counts CRC-failed copies via the byte that a good copy matched (see
    meshmap_corrupt); `corrupt_copies_unlisted` those via bytes with no good relayed copy.

    `route_append` says whether the relay adds itself to traceroutes it forwards, from the
    relayed traceroute copies whose route names a node with its byte (`traceroutes_appended`)
    or ends in an unknown hop (`traceroutes_not_appended`): `appends`, `never` (firmware that
    does not, or no channel key so it forwards them undecoded), `mixed` (both, or a shared
    byte whose other node does not), null with no such copy. `traceroutes_appended_by` names
    the nodes that did.

    Returns `{airtime_available, unknown_relay_copies, corrupt_copies_unlisted, total, truncated,
    relays: [{relay_byte, resolved_id, method, candidates, possible_collision, collision_proven,
    repeat_in_packet, snr_clusters, main_cluster, split, split_nodes, outlier_copies, our_byte,
    copies, first_copies, sole_copies, redundant_copies, redundant_after_strong, self_echoes,
    corrupt_copies, redundant_fraction, median_delay_ms, snr, hop_limit_left, airtime_ms,
    redundant_airtime_ms, via_mqtt_copies, via_mqtt_airtime_ms, traceroutes_appended,
    traceroutes_appended_by, traceroutes_not_appended, route_append}], notes}`.

    Args:
        since: Window start: relative to the newest frame ("-2h", "-30m", "-1d"), ISO 8601
            (no zone = UTC) or epoch ms; omit for the first frame.
        until: Window end, in the same forms; omit for the newest frame.
        limit: Most relays to return (1-1000).
        db: Path to meshmap.db or its directory; default `$MESHTASTIC_MCP_MESHMAP_DB`, then
            /var/lib/meshtasticd/meshmap.db.
    """
    return cast(MeshmapRelays, _run(lambda m: m.relays(since, until, limit), db))


@app.tool()
def meshmap_traceroutes(
    since: str | int | None = None,
    until: str | int | None = None,
    limit: int = 50,
    unknown_only: bool = False,
    per_copy: bool = False,
    db: str | None = None,
) -> MeshmapTraceroutes:
    """List the traceroutes a MeshMap database heard, one per trip, newest first.

    A trip is one request (its origin and packet id) and the replies to it. Each gives
    `answered`, how many request and reply copies we heard, and the fullest `forward` route
    (origin -> destination: a reply's, which carries it complete, else a request copy's) and
    `back` route (destination -> origin, from the replies). An `unknown` hop is a relay that
    forwarded without adding itself (firmware that does not, or no channel key); when it is
    the relay that sent us the copy, the hop carries that relay's `relay_byte`. `snr_db` was
    measured by that hop. `*_self` and a hop's `self` mark our own node. A hop's `source` is
    `route`, except our node ending `back` on a trip we requested and heard answered:
    `rx_frame`, with the SNR we heard the reply at. `partial`: `forward` came from request
    copies only, so it ends at the last relay overheard. `per_copy` adds every copy heard,
    each with its own `towards` and `back` routes.

    Returns `{total, truncated, trips: [{origin_id, origin_self, destination_id,
    destination_self, request_id, answered, copies, request_copies, reply_copies, first_ms,
    last_ms, forward: [{nodenum, node_id, snr_db, unknown, self, source, relay_byte?}], back,
    partial,
    unknown_hops}],
    copies_total, copies: [{rx_time_ms, sender_id, packet_id, request_id, is_reply, relay_byte,
    relay_appended, towards: {origin_id, hops}, back, unknown_hops}], notes}`.

    Args:
        since: Window start: relative to the newest frame ("-2h", "-30m", "-1d"), ISO 8601
            (no zone = UTC) or epoch ms; omit for the first frame.
        until: Window end, in the same forms; omit for the newest frame.
        limit: Most trips (and copies) to return (1-1000).
        unknown_only: Only trips (and copies) with at least one unknown hop.
        per_copy: Also list every traceroute copy heard.
        db: Path to meshmap.db or its directory; default `$MESHTASTIC_MCP_MESHMAP_DB`, then
            /var/lib/meshtasticd/meshmap.db.
    """
    return cast(
        MeshmapTraceroutes,
        _run(lambda m: m.traceroutes(since, until, limit, unknown_only, per_copy), db),
    )


@app.tool()
def meshmap_topology(
    since: str | int | None = None,
    until: str | int | None = None,
    precise_distances: bool = False,
    db: str | None = None,
) -> MeshmapTopology:
    """Build the mesh graph our radio sees: us, the neighbours we hear transmit, their origins.

    Ready for a graph template. Node `kind`: self; neighbour (we decoded a frame it
    transmitted: its own with 0 hops used, or a relayed copy attributed to it, whatever hops
    its own packets take, which `origin_hops` gives); ambiguous_neighbour (an unresolved
    relay byte, id `relay:0xNN`, with `candidates`); origin (heard only through relays);
    mqtt_only (heard only through an MQTT gateway; an `mqtt` link with `count` packets runs
    to each entry point it came through, `gateway` false and its `note` meaning the gateway,
    or upstream of it); route_only (known only from traceroute routes we overheard). Every node
    lists `mqtt_gateways`.
    `neighbour` links run neighbour -> self with inbound `snr`, `outbound_snr` (how it heard
    us, from traceroutes), `frames` (everything heard from it: its own direct frames plus relays),
    `self_echoes`, and for a byte that may be two nodes `possible_collision`,
    `collision_proven` and `repeat_in_packet` (the byte relayed one packet twice),
    `candidates`, `snr_clusters`, `split` and `outlier_frames` (copies outside the main
    cluster, left out of `snr`); `path` links run origin -> neighbour with `count` and the
    `hops_used` seen; `observed` links run hop -> next hop in a traceroute we overheard,
    neither end ours: `count` measurements (once per trip and direction), `snr` as the
    target measured it, `reverse_snr` (the opposite direction's), `first_seen_ms` and
    `last_seen_ms`. Each node has `position` (its latest, else null; ours is our NodeDB
    row's) to place it on a map; each link has `distance_m` and `distance_uncertainty_m`
    between its ends where both have one, `distance_note` "same or adjacent precision cell"
    when the uncertainty is at least the distance, and `position_source` per end; distances
    are rounded to 0.5 km, uncertainty at least that, unless `precise_distances`. Without it
    our own position has latitude, longitude and altitude null and `withheld` true, since it
    would locate the rounded distances. Our node is named from its nodedb row. Neighbour and
    ambiguous_neighbour nodes carry `neighbour_evidence`, why it is a neighbour as counts:
    {own_packets, own_packets_direct (no hops used, its own relay byte), relayed_copies,
    traceroute_copies (in the window, route ending with it), relay_byte,
    shares_relay_byte_with}, and as detail how the byte was named {relay_byte_method,
    relay_byte_resolved_id, relay_byte_split}.

    Returns `{window_start_ms, window_end_ms, node_counts, nodes: [{id, nodenum, kind, self,
    role_name, hw_model_name, long_name, short_name, nodedb_last_heard_ms, frames_originated,
    pre_2_3, origin_hops, position, mqtt_gateways, neighbour_evidence}], links: [{source,
    target, kind, frames, direct_frames, relayed_frames, self_echoes, outlier_frames,
    via_mqtt_copies, possible_collision, collision_proven, relay_byte, candidates, repeat_in_packet,
    snr_clusters, split, snr, outbound_snr, reverse_snr, count, first_seen_ms, last_seen_ms,
    gateway, note, hops_used, distance_m, distance_uncertainty_m, distance_note,
    position_source}], notes}`.

    Args:
        since: Window start: relative to the newest frame ("-2h", "-30m", "-1d"), ISO 8601
            (no zone = UTC) or epoch ms; omit for the first frame.
        until: Window end, in the same forms; omit for the newest frame.
        precise_distances: Full-precision distances and our own coordinates; default False
            rounds each distance from us to 0.5 km (0.5 mi in miles) with an uncertainty of at
            least that, so several of them cannot locate our node, and withholds our position.
        db: Path to meshmap.db or its directory; default `$MESHTASTIC_MCP_MESHMAP_DB`, then
            /var/lib/meshtasticd/meshmap.db.
    """
    return cast(MeshmapTopology, _run(lambda m: m.topology(since, until, precise_distances), db))


@app.tool()
def meshmap_link_quality(
    since: str | int | None = None,
    until: str | int | None = None,
    limit: int = 50,
    precise_distances: bool = False,
    db: str | None = None,
) -> MeshmapLinkQuality:
    """Rate each neighbour our radio hears transmit, best first: SNR, RSSI, margin, asymmetry.

    One entry per node heard with 0 hops used or behind a relay byte (resolved, split by SNR,
    or `relay:0xNN` when ambiguous), over every copy it transmitted, plus each node that heard
    us in a traceroute but sent nothing we heard (`outbound_only`, inbound fields null). SNR
    saturates on strong links: a `saturated` link (median SNR above `saturation_db`) ranks by
    RSSI. `margin_db`
    is the median SNR above `floor_db`, the lowest SNR heard in the window when that is below
    the spreading factor's nominal floor, else the nominal one (`floor_source`).
    `direct_delivery`: of the packets it originated (`origin_packets`), how many we heard
    directly from it (`direct_packets`); the ratio is a lower bound: missing relay copies are
    cancelled rebroadcasts, not losses. Via-MQTT copies count in the inbound statistics
    (`via_mqtt_copies`), never in `direct_delivery`. `outbound_snr` is how it heard us in
    traceroutes;
    `asymmetry_db` is median inbound SNR minus median outbound SNR (positive: we hear it
    better than it hears us). `distance_m` is great-circle from our NodeDB position to its
    latest (`position_source` says where each end came from), `distance_uncertainty_m` the two
    precision uncertainties added; `distance_note` reads "same or adjacent precision cell" when
    that is at least the distance, which then only bounds how far apart the two are.
    `fspl_db` is the free-space path loss over that distance at the session's
    `frequency_mhz`, only when the uncertainty is under half the distance; otherwise
    `fspl_db_range` gives the loss at max(distance - uncertainty, 1 m) and at distance +
    uncertainty, until the uncertainty reaches the distance: then both are null and
    `fspl_note` reads "distance within its uncertainty". Set beside `rssi_median` it is for
    comparing, not a link budget: no transmit power or antenna gain is assumed. Distances are
    rounded to 0.5 km with at least ±0.5 km, and path loss computed from them, unless
    `precise_distances`.
    `neighbour_evidence` gives why it is a neighbour as counts, as in meshmap_topology.
    `coding_rates` counts its frames by the coding rate 4/cr their LoRa header carried
    (rx_frame.cr; outliers left out, empty when unrecorded).

    Returns `{spread_factor, nominal_floor_db, observed_floor_db, floor_db, floor_source,
    saturation_db, total, truncated, links: [{id, node_id, kind, short_name, relay_byte,
    outbound_only, frames, direct_frames, relayed_frames, self_echoes, outlier_frames,
    via_mqtt_copies, possible_collision, collision_proven, snr, snr_stddev, rssi, saturated,
    rank_by, margin_db,
    below_nominal_floor, direct_delivery: {origin_packets, direct_packets, ratio},
    neighbour_evidence, coding_rates: [{cr, frames}], outbound_snr,
    asymmetry_db, origin_hops, position, distance_m, distance_uncertainty_m, distance_note,
    position_source:
    {ours, theirs}, frequency_mhz, fspl_db, fspl_db_range, fspl_note, rssi_median}], notes}`.

    Args:
        since: Window start: relative to the newest frame ("-2h", "-30m", "-1d"), ISO 8601
            (no zone = UTC) or epoch ms; omit for the first frame.
        until: Window end, in the same forms; omit for the newest frame.
        limit: Most neighbours to return (1-1000).
        precise_distances: Full-precision distances; default False rounds each distance from
            us to 0.5 km (0.5 mi in miles) with an uncertainty of at least that, so several
            of them cannot locate our node.
        db: Path to meshmap.db or its directory; default `$MESHTASTIC_MCP_MESHMAP_DB`, then
            /var/lib/meshtasticd/meshmap.db.
    """
    return cast(
        MeshmapLinkQuality,
        _run(lambda m: m.link_quality(since, until, limit, precise_distances), db),
    )


@app.tool()
def meshmap_noise_floor(
    since: str | int | None = None,
    until: str | int | None = None,
    snr_below: float = -3.0,
    bucket_s: int = 3600,
    db: str | None = None,
) -> MeshmapNoiseFloor:
    """Estimate the noise floor at our radio: RSSI minus SNR over weak copies, per time bucket.

    Only copies with SNR below `snr_below` count: on strong copies SNR saturates, so RSSI -
    SNR there is not the noise. Buckets start on multiples of `bucket_s` since the epoch (UTC
    hours by default). A floor that holds steady across buckets and relays is the local noise;
    a step points at a new interferer.

    Returns `{snr_below, bucket_s, copies, strong_copies, via_mqtt_copies, noise_dbm: {n, mean,
    median, min, max}, buckets: [{start_ms, start_iso, noise_dbm}], notes}`.

    Args:
        since: Window start: relative to the newest frame ("-2h", "-30m", "-1d"), ISO 8601
            (no zone = UTC) or epoch ms; omit for the first frame.
        until: Window end, in the same forms; omit for the newest frame.
        snr_below: Use copies with SNR below this, in dB.
        bucket_s: Bucket width in seconds (60-604800).
        db: Path to meshmap.db or its directory; default `$MESHTASTIC_MCP_MESHMAP_DB`, then
            /var/lib/meshtasticd/meshmap.db.
    """
    return cast(
        MeshmapNoiseFloor, _run(lambda m: m.noise_floor(since, until, snr_below, bucket_s), db)
    )


@app.tool()
def meshmap_mobility(
    since: str | int | None = None,
    until: str | int | None = None,
    limit: int = 50,
    bucket_s: int = 3600,
    known_fixed: list[str] | None = None,
    db: str | None = None,
) -> MeshmapMobility:
    """Judge whether each neighbour stays put: stationary, signal varying, drifting, mobile or
    unknown.

    Rests on the median SNR of the frames it transmitted per `bucket_s` (UTC hours by
    default), or RSSI on a saturated link (median SNR above `saturation_db`). Buckets with
    fewer than `min_frames_per_bucket` frames are left out; fewer than `min_buckets` counted
    is `unknown`. `drift_db`, the larger of the bucket medians' spread and the trend's change
    across them (slope x hours from the first counted bucket to the last), up to
    `stationary_spread_db` (3 dB) is `stationary`, above `mobile_spread_db` (10 dB) `mobile`,
    and in between `drifting`, as is a consistent trend (at least `trend_min_buckets` (5)
    counted buckets, `trend_change_db` at least `trend_min_db` (2) and `trend_r2`, the linear
    fit's R², at least `trend_min_r2` (0.6)) and a change in the fewest hops its own packets
    took between buckets holding at least `min_frames_per_bucket` of them. `signal_confidence`
    is `low` under `thin_below_buckets` (4) counted buckets, else `medium` with drift_db in
    `uncertain_band_db` (2.5-4 dB) or on a change of hops alone, else `high`. That is
    `signal_verdict`; `verdict` reserves `drifting` and `mobile` for position or hop-pattern
    evidence: a drifting or mobile signal with no fix that moved, no change in the fewest hops
    and no sustained ground speed behind it is `signal varying`, since a signal alone cannot
    tell a moved node from changing propagation. Every verdict the signal decides alone
    (`basis` `signal`) is at most `medium` `confidence`, for every role. A drifting signal's
    `caveat` says a few dB over hours fits slow movement and a fixed node under changing
    propagation alike. A ROUTER, ROUTER_LATE or CLIENT_BASE role is reported as a fixed hint
    and never changes the verdict; `signal varying` with one adds "fixed role: likely
    propagation (e.g. diurnal)", and `drifting` or `mobile` "its role (X) suggests a fixed
    node".
    The relays its packets came through are reported, not scored: flooding varies them for a
    fixed node too. `evidence` says what was seen, including a node not heard for
    `silent_after_s` before the window's end and a traceroute after that showing it heard us.
    Positions overrule the signal (`signal_verdict`), strongest first (`basis`): two fixes
    further apart than their `uncertainty_m` plus `position_slack_m` (30 m) is `mobile`; a
    sustained ground speed (median above `speed_sustained_m_s` (1) over at least
    `speed_min_fixes` (3) fixes reporting one) is `drifting` unless the signal is flat
    (`signal_flat`: at least `flat_min_buckets` (4) counted buckets, `trend_r2` under
    `flat_max_r2` (0.3), `drift_db` at most `flat_max_db` (2)); a ground speed never makes a
    node `mobile`, and one that is not sustained, or comes with a flat signal (GPS jitter), is
    only noted in `evidence`; two or more fixes finer than `coarse_precision_bits` (16) that
    agree is `stationary` to their precision; a position set by hand (LOC_MANUAL) is
    `stationary` unless the signal says `mobile`. `confidence` qualifies `verdict`: a ground
    speed's is at most `medium`. A mobile signal backed by a sustained speed stays `mobile`
    (`basis` `signal+speed`, at most `medium`); a drifting or mobile signal backed by a hop
    change keeps its verdict and `signal_confidence` (`basis` `signal+hops`). Speeds set aside
    (jitter, not sustained) leave the `basis` `signal`. At `coarse_precision_bits` or coarser,
    position is never the `basis` and the caveat says it cannot show movement within its
    cell.

    Nodes the operator declares fixed, `known_fixed` merged with `meshmap-known.json` beside
    the database (a JSON object of node id to a free-text note, e.g. {"!0e807cf0": "permanent
    install"}; a missing file is fine, a malformed one an error; nothing is written to it),
    read `fixed (declared)` (`basis` `declared`, `declared_fixed` {note, source}): any signal
    change is propagation variation ("RSSI varied 7 dB over 12 h"), never drift or movement.
    Their evidence and signal fields stay. An undeclared signal varying, drifting or mobile
    node not decided by position whose bucket medians correlate with a declared node's
    (Pearson r >= 0.7 over >= 4 shared counted buckets) lists it in `moves_with` [{id, r,
    shared_buckets}] and its caveat ("likely propagation: moves with !... (declared fixed),
    r=0.8"); drifting or mobile then drops one confidence step. It never raises confidence.

    Returns `{bucket_s, thresholds, known_file, known_file_found, known_fixed: [{id, note,
    source, heard}], total, truncated, nodes: [{id, short_name, role_name,
    role_hint, verdict, confidence, signal_confidence, caveat, evidence, metric, saturated,
    frames, via_mqtt_copies, first_ms, last_ms, covered_h, silent_h, buckets: [{start_iso, n,
    median, counted}], spread_db, trend_db_per_h, trend_change_db, trend_r2, drift_db,
    signal_flat, hops_used: {packets, values, variance, fewest_per_bucket}, relays: [{via, copies}],
    heard_us_after, signal_verdict, basis, declared_fixed, moves_with, position: {fixes, latest,
    moved_m, allowed_m, max_ground_speed, median_ground_speed, speed_fixes}}], notes}`.

    Args:
        since: Window start: relative to the newest frame ("-2h", "-30m", "-1d"), ISO 8601
            (no zone = UTC) or epoch ms; omit for the first frame.
        until: Window end, in the same forms; omit for the newest frame.
        limit: Most nodes to return (1-1000), moving ones first.
        bucket_s: Bucket width in seconds (60-604800).
        known_fixed: Node ids ("!0e807cf0", "0x0e807cf0" or a number) the operator knows are
            fixed, merged with meshmap-known.json.
        db: Path to meshmap.db or its directory; default `$MESHTASTIC_MCP_MESHMAP_DB`, then
            /var/lib/meshtasticd/meshmap.db.
    """
    return cast(
        MeshmapMobility,
        _run(lambda m: m.mobility(since, until, limit, bucket_s, known_fixed), db),
    )


@app.tool()
def meshmap_mqtt(
    since: str | int | None = None,
    until: str | int | None = None,
    bucket_s: int = 3600,
    limit: int = 50,
    db: str | None = None,
) -> MeshmapMqtt:
    """Find the MQTT gateways putting traffic on our LoRa channel and the nodes behind them.

    A gateway downlinking a packet from MQTT keeps the hop_limit the uplink gateway published
    and rebroadcasts it one hop down under its own relay byte (via_mqtt set). Each packet's
    `entry` is its earliest copy with the most hops left; its relay byte, attributed as links
    do, is the packet's entry point. One hop used (`hops_used` 1) proves the gateway itself:
    the origin uplinked its own packet. More is "the gateway, or upstream of it";
    `uplink_hops_min` (hops_used - 1) is the fewest hops the uplink gateway can have been
    from the origin. No hops used is `nonstandard_hops`: a gateway that doesn't decrement, or
    non-standard firmware. `gateways` aggregates entry points over packets: `packets`,
    `share`, `origins`, `gateway_packets` (one hop used), `confidence` (high: at least
    `high_gateway_packets` (2) gateway packets via a byte that resolves to a node; medium: one
    such packet, or packets from at least `min_origins` (2) origins; low otherwise) with
    `evidence`, and `reinjections` (one byte carrying a packet twice at one hop limit: MQTT
    delivered it twice, or the gateway retransmitted its own copy; not a collision). Each lists
    its origins: `mqtt_only` (no LoRa frame of their own without via_mqtt, nothing
    transmitted to us, NodeDB never heard them over RF) and `also_rf` (with how we know,
    `rf`). `airtime` gives each relay byte's share of copies and airtime spent on via-MQTT
    traffic; a node with lora.ignore_mqtt drops via-MQTT packets, so one that never relays
    them may have it set. `buckets` counts copies and packets per `bucket_s` by origin and by
    gateway. `packet_list` is oldest first.

    Returns `{bucket_s, thresholds, copies, packets, unknown_entry_packets, mqtt_only_origins,
    also_rf_origins, gateways: [{id, nodenum, node_id, short_name, long_name, relay_byte,
    method, candidates, packets, share, origins, gateway_packets, nonstandard_packets,
    nonstandard_hops, hops_used, uplink_hops_min, note, confidence, evidence, reinjections:
    {packets, examples}, mqtt_only: [{id, nodenum, short_name, long_name, packets,
    first_heard_ms, last_heard_ms}], also_rf: [{..., rf}]}], airtime: [{relay_byte,
    resolved_id, method, copies, via_mqtt_copies, copy_share, airtime_ms, via_mqtt_airtime_ms,
    airtime_share}], buckets: [{start_ms, start_iso, copies, packets, by_origin, by_gateway}],
    total, truncated, packet_list: [{sender_id, packet_id_hex, copies, hop_start, entry:
    {relay_byte, hop_limit, hops_used, uplink_hops_min, nonstandard_hops, gateway,
    resolved_id, method, note}, reinjections}], notes}`.

    Args:
        since: Window start: relative to the newest frame ("-2h", "-30m", "-1d"), ISO 8601
            (no zone = UTC) or epoch ms; omit for the first frame.
        until: Window end, in the same forms; omit for the newest frame.
        bucket_s: Bucket width in seconds (60-604800).
        limit: Most packets to list (1-1000), oldest first.
        db: Path to meshmap.db or its directory; default `$MESHTASTIC_MCP_MESHMAP_DB`, then
            /var/lib/meshtasticd/meshmap.db.
    """
    return cast(MeshmapMqtt, _run(lambda m: m.mqtt(since, until, bucket_s, limit), db))


@app.tool()
def meshmap_reach(
    since: str | int | None = None,
    until: str | int | None = None,
    mode: Literal["origin", "direct"] = "origin",
    units: Literal["km", "mi"] = "km",
    bands: list[float] | None = None,
    tz_offset_min: int | None = None,
    bands_km: list[float] | None = None,
    precise_distances: bool = False,
    db: str | list[str] | None = None,
) -> MeshmapReach:
    """Count what reaches us from how far, by local hour and distance band: shows when far
    nodes come in, such as long-range propagation at night.

    `mode` `origin` (default) counts the packets that reached us via the mesh: each packet
    (sender, packet id) heard over LoRa with any hops, not via MQTT, counts once at its first
    copy's hour, placed by its origin's (sender's) distance; `hops_min` and `hops_median` are
    over each packet's fewest hops. `mode` `direct` counts frames heard straight from their
    sender (no hops used, not via MQTT), placed by that sender's distance. Distance runs from
    our NodeDB position to the sender's latest position (its newest position packet in the
    window, else NodeDB's), as in `meshmap_topology`; senders, or an us, without a position
    are `unplaced`. `bands` are edges in `units` (km or mi; default 10 and 40 km, or 6 and 25
    mi); `bands_km` gives them in km, with units km only. `band_uncertain` marks a sender
    whose distance plus or minus its uncertainty crosses an edge. `hours` gives, for each
    local hour 0-23, the distinct senders (origins in origin mode), packets, frames and hops
    per band and unplaced. Hours are this machine's local time, or UTC plus `tz_offset_min`.
    `senders` lists each sender's distance (`distance_m` in metres, `distance` in `units`),
    band, packets, frames and hops, furthest first; no coordinates are returned. Distances
    are rounded to 0.5 `units`, uncertainty at least that, unless `precise_distances`.

    `db` may list several databases of our node, or name a directory meaning every
    meshmap*.db in it: they are read together, each packet (sender, packet id) once, from the
    database that heard it first, and our position from the newest NodeDB row among them.
    `dbs` gives each database read with its frame count and first and last frame times.

    Returns `{db, mode, mode_label, units, precise_distances, dbs: [{db, frames, first_ms,
    last_ms, first_iso, last_iso}], bands: [{label, min, max, min_km, max_km}],
    tz_offset_min, our_position_known, senders_total, packets_total, unplaced_senders, hours:
    [{hour, bands: [{senders, packets, frames, hops_min, hops_median}], unplaced}], senders:
    [{id, short_name, distance_m, distance_uncertainty_m, distance, distance_uncertainty,
    distance_note, band, band_uncertain, packets, frames, hops_min, hops_median}], notes}`.

    Args:
        since: Window start: relative to the newest frame ("-2h", "-30m", "-1d"), ISO 8601
            (no zone = UTC) or epoch ms; omit for the first frame.
        until: Window end, in the same forms; omit for the newest frame.
        mode: "origin" (packets that reached us via the mesh) or "direct" (frames heard
            straight from their sender).
        units: "km" or "mi" for the bands and distances.
        bands: Band edges in `units`, increasing (1-7 of them); default [10, 40] km or
            [6, 25] mi.
        tz_offset_min: Minutes east of UTC for the hours (-720 to 840); omit for this
            machine's local time.
        bands_km: Band edges in km, as `bands` (units km only).
        precise_distances: Full-precision distances; default False rounds each distance from
            us to 0.5 km (0.5 mi in miles) with an uncertainty of at least that, so several
            of them cannot locate our node.
        db: A meshmap database, a directory of meshmap*.db, or a list of them read together;
            default `$MESHTASTIC_MCP_MESHMAP_DB`, then /var/lib/meshtasticd/meshmap.db.
    """
    try:
        result = mm.run_merged(
            lambda m: m.reach(
                since, until, bands, tz_offset_min, mode, units, bands_km, precise_distances
            ),
            db,
        )
    except mm.MeshMapError as exc:
        raise ToolError(str(exc)) from exc
    return cast(MeshmapReach, result)


@app.tool()
def meshmap_packet(sender: str | int, packet_id: str | int, db: str | None = None) -> MeshmapPacket:
    """Show every copy of one packet our radio heard, oldest first, with who relayed each.

    `delay_ms` is behind the first LoRa copy; `relay` resolves the copy's relay byte (method
    traceroute_copy: the copy's own route names its sender); `self_echo` marks copies of our
    own packet, which are all extra. `nonstandard_hops` marks a via-MQTT copy with no hops
    used (a gateway that doesn't decrement, or non-standard firmware); it gets no `relay`.

    Returns `{sender_id, self, packet_id_hex, copy_count, lora_copies, via_mqtt_copies,
    extra_copies, relay_bytes, copies: [{rx_time_iso, delay_ms, first, hops_used, direct,
    nonstandard_hops, relay: {relay_byte, resolved_id, method, our_byte}, snr, rssi, via_mqtt,
    decoded, self_echo}], notes}`.

    Args:
        sender: The sending node: !89abcdef, 0x89abcdef or its number.
        packet_id: The packet id: a number or 0x... .
        db: Path to meshmap.db or its directory; default `$MESHTASTIC_MCP_MESHMAP_DB`, then
            /var/lib/meshtasticd/meshmap.db.
    """
    return cast(MeshmapPacket, _run(lambda m: m.packet(sender, packet_id), db))


@app.tool()
def meshmap_redundancy(
    since: str | int | None = None,
    until: str | int | None = None,
    limit: int = 50,
    db: str | None = None,
) -> MeshmapRedundancy:
    """Count how many LoRa copies of each packet our radio heard: how much was repeats.

    `summary_line` reads "N of M LoRa frames from other nodes were extra copies"; echoes of
    our own packets and frames not heard over LoRa are counted apart; via-MQTT copies count,
    never as direct. `packet_list` is busiest first;
    inspect one with meshmap_packet.

    Returns `{frames, packets, extra_copies, extra_fraction, self_echo_frames,
    mqtt_frames_excluded, via_mqtt_copies, copies_histogram, summary_line, total, truncated,
    packet_list:
    [{sender_id, self, packet_id_hex, copies, direct_copies, via_mqtt_copies, extra_copies,
    relay_bytes, span_ms}], notes}`.

    Args:
        since: Window start: relative to the newest frame ("-2h", "-30m", "-1d"), ISO 8601
            (no zone = UTC) or epoch ms; omit for the first frame.
        until: Window end, in the same forms; omit for the newest frame.
        limit: Most packets to list (1-1000).
        db: Path to meshmap.db or its directory; default `$MESHTASTIC_MCP_MESHMAP_DB`, then
            /var/lib/meshtasticd/meshmap.db.
    """
    return cast(MeshmapRedundancy, _run(lambda m: m.redundancy(since, until, limit), db))


@app.tool()
def meshmap_fei(
    since: str | int | None = None,
    until: str | int | None = None,
    limit: int = 50,
    min_frames: int = 5,
    db: str | None = None,
) -> MeshmapFei:
    """The radio's frequency error estimate (`fei_hz`, schema v2, SX126x) per transmitter.

    A copy's transmitter is its sender when heard direct (`kind` direct) and its relay byte
    when relayed (`kind` relay_byte, resolved as in meshmap_relays). Each gets the stats of its
    good LoRa copies, the same split by coding rate (`by_cr`), and the CRC-failed frames a good
    copy matches to it (as meshmap_corrupt's `matched` tier, with the relay byte or hop limit
    not in an errored block). `fei_hz` is relative to this radio's crystal:
    `common_offset_hz`, the median of the transmitters' medians, is mostly this radio's own
    offset, and `offset_from_common_hz` the transmitter's. A transmitter whose failed frames
    sit apart from its good ones shows it in `corrupt_minus_good_median_hz`. Busiest first.

    Returns `{min_frames, frames, frames_with_fei, corrupt, corrupt_with_fei, common_offset_hz,
    corrupt_unattributed, corrupt_unattributed_fei_hz, total, truncated, transmitters: [{kind,
    nodenum, node_id, relay_byte, resolved_id, method, frames, fei_hz: {n, mean, median, min,
    max, stdev}, offset_from_common_hz, by_cr: [{cr, frames, fei_hz}], corrupt_frames,
    corrupt_fei_hz, corrupt_minus_good_median_hz}], notes}`.

    Args:
        since: Window start: relative to the newest frame ("-2h", "-30m", "-1d"), ISO 8601
            (no zone = UTC) or epoch ms; omit for the first frame.
        until: Window end, in the same forms; omit for the newest frame.
        limit: Most transmitters to return (1-1000).
        min_frames: Leave out transmitters with fewer good plus failed frames.
        db: Path to meshmap.db or its directory; default `$MESHTASTIC_MCP_MESHMAP_DB`, then
            /var/lib/meshtasticd/meshmap.db.
    """
    return cast(MeshmapFei, _run(lambda m: m.fei(since, until, limit, min_frames), db))


@app.tool()
def meshmap_frame_rssi(
    since: str | int | None = None,
    until: str | int | None = None,
    limit: int = 50,
    min_frames: int = 5,
    db: str | None = None,
) -> MeshmapFrameRssi:
    """RSSI sampled during each frame's airtime (schema v3), good copies against CRC-failed.

    meshtasticd samples the radio's instantaneous RSSI while a frame arrives (when
    MeshMap.RssiSampleMs is set) and stores n, min, max and mean per frame. `rise` is the
    highest sample minus the frame's own RSSI and `span` the highest minus the lowest: a burst
    of interference over a frame shows as a larger rise or span. Overall for every sampled
    LoRa copy (`good`) and every sampled CRC-failed frame (`corrupt_frames`), then per
    transmitter as in meshmap_fei: the sender when heard direct, the relay byte when relayed,
    with only the failed frames a good copy matches to it. Busiest first.

    Returns `{min_frames, frames, frames_sampled, corrupt, corrupt_sampled, good:
    {samples_per_frame, rise_db, span_db}, corrupt_frames: {...}, corrupt_minus_good_median_db:
    {rise, span}, total, truncated, transmitters: [{kind, nodenum, node_id, relay_byte,
    resolved_id, method, frames, rise_db, span_db, corrupt_frames, corrupt_rise_db,
    corrupt_span_db, corrupt_minus_good_median_db}], notes}`; each stats object is
    `{n, mean, median, min, max, stdev}`.

    Args:
        since: Window start: relative to the newest frame ("-2h", "-30m", "-1d"), ISO 8601
            (no zone = UTC) or epoch ms; omit for the first frame.
        until: Window end, in the same forms; omit for the newest frame.
        limit: Most transmitters to return (1-1000).
        min_frames: Leave out transmitters with fewer sampled good plus failed frames.
        db: Path to meshmap.db or its directory; default `$MESHTASTIC_MCP_MESHMAP_DB`, then
            /var/lib/meshtasticd/meshmap.db.
    """
    return cast(MeshmapFrameRssi, _run(lambda m: m.frame_rssi(since, until, limit, min_frames), db))


@app.tool()
def meshmap_sampled_noise(
    since: str | int | None = None,
    until: str | int | None = None,
    bucket_s: int = 60,
    limit: int = 50,
    db: str | None = None,
) -> MeshmapSampledNoise:
    """The radio's sampled RSSI over time (schema v3 noise table), with CRC failures per bucket.

    meshtasticd keeps every instantaneous RSSI sample (when MeshMap.RssiSampleMs is set), frames
    included, as n/min/mean/max per 10 s. This groups them per `bucket_s` and counts the LoRa
    copies and CRC-failed frames received in each bucket. `by_noise_max` ranks the sampled
    buckets by their loudest sample and splits them into quartiles with the corrupt share of
    each: failures caused by bursts of interference crowd into the top quartile. Unlike
    meshmap_noise_floor, which estimates the floor from weak copies' rssi - snr, this reads the
    radio directly. `buckets` is oldest first, the newest `limit` of them.

    Returns `{bucket_s, samples, noise_dbm: {min, mean, max, median_bucket_mean},
    buckets_sampled, frames, corrupt, corrupt_in_unsampled_buckets, by_noise_max: [{quartile,
    noise_max_dbm: {min, max}, buckets, frames, corrupt, corrupt_ratio}], total, truncated,
    buckets: [{start_ms, start_iso, samples, noise_dbm: {min, mean, max}, frames, corrupt}],
    notes}`.

    Args:
        since: Window start: relative to the newest frame ("-2h", "-30m", "-1d"), ISO 8601
            (no zone = UTC) or epoch ms; omit for the first frame.
        until: Window end, in the same forms; omit for the newest frame.
        bucket_s: Bucket width in seconds, a multiple of 10 (10-604800).
        limit: Most buckets to return, the newest (1-1000).
        db: Path to meshmap.db or its directory; default `$MESHTASTIC_MCP_MESHMAP_DB`, then
            /var/lib/meshtasticd/meshmap.db.
    """
    return cast(
        MeshmapSampledNoise, _run(lambda m: m.sampled_noise(since, until, bucket_s, limit), db)
    )


@app.tool()
def meshmap_corrupt(
    since: str | int | None = None,
    until: str | int | None = None,
    limit: int = 50,
    match_window_s: float = 60.0,
    max_error_fraction: float = 0.125,
    bucket_s: int = 3600,
    baseline_hours: float = 48.0,
    db: str | None = None,
) -> MeshmapCorrupt:
    """Analyse the CRC-failed LoRa frames (rx_corrupt): which packet, where the bit errors fell,
    when, and what collided.

    Nothing in a corrupt frame is trusted unless a good copy confirms it. Tier `matched`: a good
    rx_frame copy of the same length within `match_window_s` differs in at most
    `max_error_fraction` of the compared bits (all but hop_limit, next_hop and relay_node) and
    every other packet's best copy is at least twice as far; the error bits, their LoRa blocks
    and times, `pattern` (burst / scattered / mixed / clean) and the `colliders` heard
    (`collider` same_packet / other / unheard, for burst and mixed frames; n/a for scattered,
    noise-like ones) follow. `near_miss` marks a copy via a relay
    byte no good copy of the packet carried. Tier `unverified`: no match; the header as read
    is under `maybe` with plausibility `checks`. `header_valid` true means only that the LoRa
    PHY header passed its CRC, so the length is right; the 16-byte mesh header is payload to the
    PHY and can be garbage with it true. `too_far` and `ambiguous` give `best_error_fraction`
    against `max_error_fraction` and `runner_up_ratio` against `runner_up_factor`.
    `relay_candidate_snrs` gives the own median SNR of every node on the relay byte as read,
    the one it resolves to (`relay_resolved_id`, `relay_own_snr_db`) first; a split byte's
    nodes each on their own cluster. `relay_snr_implausible` is true when the frame's SNR is
    10 dB or more from all of them; when only another node fits, it is false and
    `relay_snr_note` names that node. The attribution is left as read. Those own SNRs, and
    the split and attribution evidence behind them, read `baseline_hours` (48) of frames
    ending at the window's end, or the whole database when shorter or `baseline_hours` is 0,
    whatever `since` and `until` are: a narrow window does not lose a node's baseline. The span
    read is `baseline_start_ms` to `baseline_end_ms` (`baseline_span_h`).
    `header_error` rows (and `no_bytes` rows, whose
    radio read failed) have no bytes and are only counted. Newest first.

    Returns `{baseline_hours, baseline_start_ms, baseline_end_ms, baseline_span_h, tiers,
    patterns, near_misses_by_relay_byte, same_packet_colliders, buckets:
    [{start_ms, corrupt, good, corrupt_ratio}], total, truncated, frames: [{tier, rx_time_ms,
    sender_id, packet_id_hex, error_bits, error_bit_offsets, header_error_bits,
    payload_error_bits, relay_byte, hop_limit, relay_byte_seen, near_miss, relay_resolved_id,
    relay_own_snr_db, relay_candidate_snrs, relay_snr_implausible, relay_snr_note, blocks:
    [{block, start_ms, end_ms, error_bits}], first_error_ms, pattern, collider, colliders,
    reason, maybe, best_error_fraction, max_error_fraction, runner_up_ratio, runner_up_factor,
    checks, plausible}], notes}`.

    Args:
        since: Window start: relative to the newest frame ("-2h", "-30m", "-1d"), ISO 8601
            (no zone = UTC) or epoch ms; omit for the first frame.
        until: Window end, in the same forms; omit for the newest frame.
        limit: Most frames to list (1-1000).
        match_window_s: Seconds either side of a corrupt frame to look for good copies (0-3600).
        max_error_fraction: Most error bits a match may have, as a share of the bits compared
            (0-0.5).
        bucket_s: Bucket width in seconds for the corrupt-to-good ratio (60-604800).
        baseline_hours: Hours of frames ending at the window's end that relay SNR baselines
            read (0-8760); 0 reads the whole database.
        db: Path to meshmap.db or its directory; default `$MESHTASTIC_MCP_MESHMAP_DB`, then
            /var/lib/meshtasticd/meshmap.db.
    """
    return cast(
        MeshmapCorrupt,
        _run(
            lambda m: m.corrupt(
                since, until, limit, match_window_s, max_error_fraction, bucket_s, baseline_hours
            ),
            db,
        ),
    )


@app.tool()
def meshmap_query(sql: str, limit: int = 200, db: str | None = None) -> MeshmapQueryResult:
    """Run one read-only SQL SELECT against a MeshMap database.

    Only a single SELECT or WITH ... SELECT runs; writes, ATTACH and PRAGMA writes are
    refused, and a query stops after 10 s. Tables: rx_frame, rx_corrupt, node, link,
    remote_report, route_hop, position, session, nodedb. `*_ms` columns and nodedb.updated_at are
    epoch ms, other times epoch s.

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


@app.tool()
def meshmap_record_start(port: str | None = None, db: str | None = None) -> MeshmapRecording:
    """Record a MeshMap database from a node's client API, in the background.

    For a node without meshtasticd's MeshMap module: the node must run firmware that sends
    receive reports (`ToRadio.rx_report_subscription`). The recording holds the port until
    `meshmap_record_stop`, so other tools on it get a busy error; meshtasticd serves one TCP
    client at a time, and another client connecting ends this one's connection. It reconnects
    and resubscribes on its own. Pass the returned `db` to the other `meshmap_*` tools. What
    the client API cannot carry is missing: `rx_frame.payload`, `rx_corrupt`, and payload rows
    for unicasts between two other nodes (traceroutes excepted). `reports` staying 0 while the
    mesh is busy means the firmware does not send reports.

    Returns the recording's state: `{running, port, db, started_at, connected, connects,
    subscribes, our_nodenum, last_report_ms, reports, repeats, traceroutes, packets_paired,
    packets_unpaired, remote_reports, route_hops, positions, nodedb_rows, sessions,
    queue_dropped, write_errors, last_error}`.

    Args:
        port: Serial port or `tcp://host[:port]`; omit to auto-select the one node attached.
        db: The database file, created or appended to (a meshmap v1 file only); default
            meshmap/recorded-<port>.db under the MCP data dir.
    """
    try:
        recording = mr.start(port, db)
    except (mr.RecordError, ConnectionError, OSError) as exc:
        raise ToolError(str(exc)) from exc
    return cast(MeshmapRecording, recording.status())


@app.tool()
def meshmap_record_status() -> MeshmapRecordings:
    """State and row counts of every running `meshmap_record_start` recording.

    Returns `{recordings: [{running, port, db, started_at, connected, connects, subscribes,
    our_nodenum, last_report_ms, reports, repeats, traceroutes, packets_paired,
    packets_unpaired, remote_reports, route_hops, positions, nodedb_rows, sessions,
    queue_dropped, write_errors, last_error}]}`.
    """
    return {"recordings": [cast(MeshmapRecording, r.status()) for r in mr.recordings()]}


@app.tool()
def meshmap_record_stop(port: str | None = None) -> MeshmapRecordings:
    """Stop a recording, write what it holds and release its port.

    Returns the stopped recordings' final state, as `meshmap_record_status` gives it.

    Args:
        port: The recording's port; omit to stop every recording.
    """
    try:
        stopped = mr.stop(port)
    except (mr.RecordError, ConnectionError) as exc:
        raise ToolError(str(exc)) from exc
    return {"recordings": [cast(MeshmapRecording, r.status()) for r in stopped]}
