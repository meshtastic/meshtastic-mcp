---
name: meshtastic-meshmap
license: GPL-3.0-only
description: Analyse the passive mesh capture meshtasticd's MeshMap module records (meshmap.db) through the meshtastic-mcp `meshmap_*` tools or the `meshtastic-mcp meshmap` CLI. Use when asked who hears whom, how reliable a link is, which relays or ROUTER-role nodes spend airtime on redundant rebroadcasts, where traceroutes show unknown hops, which senders run pre-2.3 firmware, why frames fail CRC (collisions or weak links), or for any question answered from a MeshMap database.
---

# MeshMap analysis

MeshMap (meshtasticd, `MeshMap: Enabled: true`) writes one row per copy of every frame the
node's radio hears, before duplicate filtering, into `/var/lib/meshtasticd/meshmap.db`. These
tools read it; nothing here transmits or writes to it. Full reference: `docs/meshmap.md` in
meshtastic-mcp.

## Start

1. `meshmap_summary()` — schema version, our node, modem settings, time span, row counts.
   Read `notes`: with no session row yet, our node, self echoes and airtime are unknown.
   Only schema v1 opens; a v2/v3 file is from a pre-release build: move it aside, recollect.
2. Not found or permission denied: pass `db=` (a file or its directory), set
   `MESHTASTIC_MCP_MESHMAP_DB`, or take a copy: `meshmap_snapshot()` (or
   `sudo sqlite3 /var/lib/meshtasticd/meshmap.db '.backup /tmp/meshmap.db'`) and pass its path.
3. Prefer the CLI from a shell (no schema tokens): `meshtastic-mcp meshmap summary|nodes|links|relays|traceroutes|topology|link-quality|noise-floor|mobility|mqtt|reach|packet|redundancy|corrupt|query|snapshot [--db PATH] [--since T] [--until T] [--json]`.

Windows: `since` / `until` take `-2h`, `-30m`, `-1d` (counted back from the newest frame, not
from now, so a copy analysed later still has a window; on the CLI write `--since=-2h` or
`--since 2h`), ISO 8601 (no zone = UTC) or epoch ms. Results echo the resolved window in ms
and ISO. Lists are capped by `limit`; check `truncated`.

## What is and is not recorded

- Recorded: every copy (sender, packet id, hop start/limit, relay byte, next-hop byte, SNR,
  RSSI, size, port, decode state); roles and hardware from NODEINFO; a
  snapshot of meshtasticd's NodeDB (`nodedb`: names, role, hops away, heard over RF); TRACEROUTE,
  NEIGHBORINFO, TELEMETRY and ROUTING payloads in `remote_report`; traceroute routes in
  `route_hop`; a `session` row per start or radio change; one `position` row per
  POSITION_APP packet decoded, and NodeDB's stored position in `nodedb` (our own node's is our
  only location).
- `rx_frame.airtime_ms` (the radio's timing) and `rx_frame.cr` (the copy's coding rate 4/x) may
  be NULL, and older databases lack `cr`: airtime is `airtime_ms`, else computed at `cr`, else
  at the session's rate. `meshmap_link_quality` lists each neighbour's `coding_rates`. Not yet
  written: `rx_frame.our_action`.
- `remote_report` stores a payload once per copy heard, so count distinct
  (sender, packet_id) when counting reports.

## Caveats

- **Relay bytes are one byte.** The relay of a relayed copy is known only by the low byte of
  its node number. `resolved` names the node and `method` says how sure: `traceroute`
  (confirmed by full node number) > `direct_sender` (the only candidate heard with 0 hops) >
  `nodedb_direct` (the only 0-hop radio neighbour in meshtasticd's NodeDB) >
  `sole_candidate` (the only known node with that byte). `ambiguous` / `no_candidate` leave
  it null. Treat `possible_collision` as two nodes sharing the byte; `snr_clusters` shows the
  two SNR groups. A traceroute copy names its own transmitter (the last node on the route it
  extended, when it ends in the copy's byte): such a copy goes to that node whatever the byte
  resolves to (method `traceroute_copy`), and its SNR is that node's own. A candidate whose
  own SNR (its traceroute copies, then its direct frames; never NodeDB's, which only breaks
  a tie) is within 3 dB of the main group sent that group (`anchor`, method `snr_anchor`),
  proof or not. When candidates' own SNRs lie at least 10 dB apart (`nearest_evidence`), each
  other copy goes to the nearest within 3 dB (`snr_nearest`). With a proven collision, two
  candidates and only one matching a group, the other group goes to the other candidate
  (`snr_split_by_elimination`; a third node missing from NodeDB is still possible). Two
  groups given to two nodes are a split (`split`, `split_nodes`) and links follow it.
  Otherwise `outlier_copies` / `outlier_frames` count the copies left out of the link's SNR.
  Byte 0 means unknown. Until NodeDB is first snapshotted, relays that never send a frame of
  their own rarely resolve.
- **A repeat is proof.** One node relays a packet once, so `collision_proven` (one byte
  carried two copies of one packet; `repeat_in_packet` shows them) means two nodes share the
  byte for certain. It does not say which: the SNR split or candidates do.
- **SNR saturates on strong links** (about +5.5 to +7.75 dB whatever the RSSI): rank those by
  RSSI. `meshmap_link_quality` marks them `saturated`.
- **A neighbour is a node we heard transmit**, its own frames or copies it relayed.
  `meshmap_nodes` marks `neighbour` and counts what it `transmitted`; a relay whose own
  packets come through another node is still a neighbour (`origin_hops` 1, not 0).
- **Via-MQTT copies are RF last hops, not origin paths.** A LoRa frame with `via_mqtt` set
  was put on air by a gateway from MQTT. Its relay byte and SNR are real, so relays, links,
  link quality, noise floor and mobility count it (`via_mqtt_copies`, "includes N via-MQTT
  copies" in `notes`); its hops add the origin -> uplink path to the downlink one, so origin
  hops, `hops_used`, direct reception, `direct_delivery` and `frames_originated` leave it out.
  A gateway rebroadcasts one hop down, so a via-MQTT copy with no hops used is
  `nonstandard_hops` and attributes nothing. `mqtt_only` marks a node heard
  only via MQTT (no RF frame of its own, nothing transmitted to us, NodeDB never heard it
  over RF); never place one on the RF map: topology draws it behind its gateway with an
  `mqtt` link. Two via-MQTT copies via one byte at one hop limit never prove a collision:
  MQTT delivered the packet twice, or the gateway retransmitted its own copy (`meshmap_mqtt`
  reports them as `reinjections`, without picking a cause).
- **A gateway entry point may be upstream of the gateway.** `meshmap_mqtt` names each via-MQTT
  packet's entry point from its earliest copy with the most hops left. One hop used proves
  that node is the gateway (the origin uplinked its own packet); two or more is "the gateway,
  or upstream of it", and `uplink_hops_min` bounds how far the uplink was from the origin.
  Read `confidence` with its `evidence`: one origin's packets entering at one byte (`low`)
  can be that origin's own route. A relay with no via-MQTT airtime may have
  `lora.ignore_mqtt` set rather than sit off the gateway's path.
- **NodeDB SNR and hops_away are the last packet's.** They flip with routing: a neighbour
  whose NodeInfo came through another node reads 1 hop away at that relay's SNR.
- **Our own node.** Never read our node as a remote one: rows carry `self`, `*_self`,
  `self_echo` or kind `self`, from the session table. With no session row every flag is
  false; `notes` says so.
- **Self echoes.** Copies of our own packets coming back from relays are `self_echoes`, not
  redundant copies; they show a relay forwarding us. Without a session row they cannot be
  told apart.
- **SNR is measured by the receiver.** A direct or relay link's SNR is what our radio measured;
  a traceroute hop's SNR is what that hop's node measured from the hop before. Links are
  directed; A→B and B→A differ.
- **Pre-2.3 senders** send no hop start: their `hop_starts` holds null, their copies have no
  hop, relay or next-hop fields, and they never count as direct or relayed.
- **Decode state**: `decoded` 0 = no channel of ours matched, 1 = decoded, 2 = channel hash
  matched but decryption or decoding failed. CRC failures go to `rx_corrupt`, never
  `rx_frame`, so a sender with `all_undecoded` (no copy decoded via any relay) has a channel or key
  we do not share, or sends PKI direct messages; it is not a weak link.
- **Traceroute size varies by copy.** RouteDiscovery SNR lists are `int32`, so every
  negative SNR costs 10 bytes on the wire. Copies of one traceroute differ in size as hops
  are added; a size jump is not a payload change.
- **CRC-failed frames are untrusted.** `rx_corrupt` holds frames that failed the LoRa CRC.
  Only `meshmap_corrupt` reads them, and nothing in one counts unless a good copy confirms
  its packet (tier `matched`). An `unverified` frame's header is a guess (`maybe`), whatever
  its `checks` say; never count it as a node, link or relay. `header_valid` only says the
  LoRa PHY header passed its CRC (the length is right); the 16-byte mesh header is payload to
  the PHY and can be garbage with it true. A database written before
  MeshMap kept these frames has no `rx_corrupt` table and no `rx_frame.payload`.
- **Unknown hops** (null node) are relays that forwarded without adding themselves, usually
  firmware too old to. They never form a link.

## Recipes

### Network map
`meshmap_topology()` returns `{nodes, links}` ready for a graph: colour neighbour links by
inbound `snr` mean and compare with `outbound_snr` (how the neighbour heard us) for
asymmetric links; draw `path` links origin → neighbour weighted by `count`, and `observed`
links (other nodes hearing each other in traceroutes we overheard: `snr` as the target
measured it, `reverse_snr` the other way) between neighbours. Show
`ambiguous_neighbour` nodes as unconfirmed, with their `candidates`. Give the evidence a node
is a neighbour from `neighbour_evidence` counts (own packets heard directly of those heard,
copies relayed, traceroutes, nodes sharing its relay byte), not the resolver `method`: a
method such as `traceroute` names how a relay byte was resolved, not how we know the node. For the full set of
directed links with evidence, `meshmap_links(limit=1000)`; draw `relay` links only when `src`
is set, and treat an edge with a handful of samples as unconfirmed.

### Who is gatewaying MQTT onto our channel?
`meshmap_mqtt()`: `gateways` ranks entry points by packets, with `share`, `origins`,
`confidence`, `gateway_packets` and `uplink_hops_min`. Each lists the nodes reachable only through it (`mqtt_only`, with
NodeDB names and first/last heard) and those also heard over RF (`also_rf`, with `rf`).
`airtime` shows how much of each relay's airtime goes on via-MQTT traffic; `buckets` shows when
it arrives. `meshmap_nodes` and `meshmap_topology` carry `mqtt_gateways` per node.

### Redundancy
`meshmap_redundancy()` gives "N of M frames were extra copies" and the busiest packets;
`meshmap_packet(sender, packet_id)` shows each copy of one packet with its delay and relay.

### Link quality and noise
- `meshmap_link_quality()` rates each neighbour: `margin_db` over `floor_db` (the lowest SNR
  heard when below the nominal SF floor, else nominal; `floor_source`), `saturated` links
  ranked by RSSI, `direct_delivery` (`direct_packets` of `origin_packets`: of packets it
  originated, heard directly; a lower bound, cancelled rebroadcasts are not losses) and
  `asymmetry_db` (median inbound SNR minus median outbound SNR, how it heard us in our
  traceroutes; check `n`).
- Positions: `meshmap_nodes()` and `meshmap_topology()` nodes carry `position` (latest, in
  degrees, with `uncertainty_m` from `precision_bits` and `age_s`) for a map; `clock_ahead:
  true` means the sender's fix time ran over 10 min past our receive time, so trust `age_s`
  (from the receive or snapshot time), not `fix_time_ms`;
  `meshmap_link_quality()` gives `distance_m` ± `distance_uncertainty_m` from us, rounded to
  0.5 km with at least ±0.5 km so several of them cannot locate us (`precise_distances=true`
  only when the user asks for exact figures; reach and topology do the same) (with
  `distance_note: "same or adjacent precision cell"` once the uncertainty reaches the distance:
  report "within ~N km", never the bare distance) and
  `fspl_db` beside `rssi_median` (only when the uncertainty is under half the distance;
  then `fspl_db_range`, the loss at the nearest and furthest the node can be, until the
  uncertainty reaches the distance: then no path loss, `fspl_note` "distance within its
  uncertainty"). FSPL assumes no transmit power: the gap to RSSI is transmit power plus
  antenna gains minus excess loss.
- `meshmap_mobility()` gives each neighbour a verdict from its hourly median SNR (RSSI when
  saturated): `drift_db` (the spread, or the trend times the hours it covers if larger) up to
  3 dB `stationary`, over 10 dB `mobile`, between `drifting`, as is a consistent trend (5+
  hours, 2+ dB across them, `trend_r2` ≥ 0.6) and a change in the fewest hops its own packets
  took; fewer than 2 hours with 3 frames is `unknown`. `signal_confidence` is
  `medium` for a drift of 2.5-4 dB (a verdict either side of 3 dB is a coin toss) and `low`
  from fewer than 4 hours: say so rather than calling the node fixed or moving. That is
  `signal_verdict`. In `verdict`, a signal change with no fix that moved, no hop change and no
  sustained speed is `signal varying`, never `drifting` or `mobile`, and anything the signal
  decides alone is at most `medium`: a few dB over hours is as likely propagation as movement.
  On a ROUTER / ROUTER_LATE / CLIENT_BASE the caveat says likely propagation (e.g. diurnal).
  Say "signal varying", not "moving slowly". The role is otherwise a fixed hint only.
  Positions overrule the signal (`basis`): fixes apart by more than their uncertainties plus
  30 m are `mobile`, fixes that agree `stationary` to their precision. A ground speed counts
  only as a median above 1 m/s over 3+ fixes and a signal that is not flat (`signal_flat`),
  then `drifting` at most `medium`; on a flat signal it is GPS jitter. At 16 precision bits
  or fewer the position cannot show movement within its cell, so it is never the `basis`.
  `signal+speed` means a sustained speed backs a mobile signal; `signal+hops` that a hop
  change backs a drifting or mobile one. Speeds that were ignored leave the basis `signal`.
  When the operator says a node is a permanent install, pass it in `known_fixed` (or have
  them list it in `meshmap-known.json` beside the database): it reads `fixed (declared)` and
  its signal change is reported as propagation variation. A changing node whose signal rises
  and falls with a declared one's (r >= 0.7 over 4+ shared buckets) cites it in `moves_with`
  and its caveat ("likely propagation: moves with !... (declared fixed), r=0.8"); drifting or
  mobile then drops a confidence step. Declaring a few known installs sharpens the rest.
- `meshmap_reach(tz_offset_min=...)` counts, by local hour and distance band (default <10,
  10-40, >=40 km; `units="mi"` gives 6 and 25 mi), the packets that reached us via the mesh
  by their origin's distance, with distinct origins and the fewest and median hops: far bands
  filling at night are long-range propagation (e.g. a temperature inversion), often over
  several hops. `mode="direct"` (CLI `--direct`) counts only frames heard straight from
  their sender; a far band empty there but full in origin mode means the far nodes reach us
  only through relays. Via-MQTT copies never count; `band_uncertain` marks a distance whose
  uncertainty crosses a band edge. Pass `db` a list of databases, or a directory of
  meshmap*.db, to read rotated captures together: each packet counts once, `dbs` lists each
  database with its span.
- `meshmap_noise_floor()` gives RSSI − SNR over copies below -3 dB per hour; a steady value
  (about -100 dBm on a quiet LongFast site) is the local noise, a step is new interference.

### Unreliable links
- In `meshmap_nodes`, senders with many frames but few `direct` receptions are heard mostly
  through relays; a direct SNR mean below about -10 dB (LongFast) is near the noise floor.
- A wide SNR range (`min` to `max`) on a link points at a mobile node or fading path.
- Per-hour reception of a sender:
  ```sql
  SELECT rx_time_ms / 3600000 AS hour, COUNT(*) AS copies,
         SUM(hop_start = hop_limit) AS direct, AVG(snr) AS snr
  FROM rx_frame WHERE sender = 0x11110001 GROUP BY hour ORDER BY hour
  ```

### Is a ROUTER harming the mesh?
`meshmap_relays()` ranks relays by `redundant_airtime_ms`. Look for a candidate with
`role_name` ROUTER (or ROUTER_LATE, REPEATER) and high `redundant_fraction`: it spends airtime
repeating packets we, and likely its neighbours, already had. `sole_copies` is its value (the
only path a packet reached us by); `redundant_after_strong` is the clearest waste (a copy
after we already had one at 0 dB or better). Low `median_delay_ms` with a high
redundant fraction means it rebroadcasts on top of others; low `hop_limit_left` means it
forwards packets that have already travelled far. Some redundancy is normal; compare against
the other relays heard over the same window, and confirm an ambiguous relay byte before
naming a node.

### Lost frames: collisions or weak links?
`meshmap_corrupt()` matches each CRC-failed frame to its packet by comparing its bits with
good copies (relays rebroadcast the encrypted payload unchanged), then maps the error bits to
LoRa blocks and times. Read `patterns`: a `burst` (errors in consecutive blocks) suggests a
collision and `colliders` lists the copies heard that started near the first error;
`collider: same_packet` is another relay rebroadcasting the same packet (a relay storm).
`scattered` single-bit errors suggest a weak link; they get `collider: n/a`, never a
collider. `near_misses_by_relay_byte` counts copies
from relays whose transmission of that packet never arrived intact. `buckets` gives the
corrupt-to-good ratio per hour; a rising ratio is congestion or interference.
`relay_snr_implausible: true` means no node on the relay byte as read has own frames within
10 dB of this frame's SNR (`relay_candidate_snrs` vs `snr`; a split byte's nodes each on
their own cluster): treat that relay as doubtful (misread byte or an overlap), though the
tool leaves it as read. `relay_snr_note` "fits <id>, the other node on 0x<byte>" means the
frame came from the other node sharing the byte, not a misread. Own SNRs read
`baseline_hours` (48) ending at the window's end, not the window, so a narrow `since` /
`until` still tests against every node's usual SNR; `baseline_span_h` says how much was read.

### Unknown hops and old firmware
- `meshmap_traceroutes(unknown_only=True)` lists the trips with unknown hops; the node on
  each side of the null brackets the old relay. A trip groups a request and its replies:
  `answered`, copies heard, and the fullest forward and return routes with the SNR at each
  hop. `per_copy=True` adds each copy's own routes. On our own trips `back` ends with us
  (`source: rx_frame`, the SNR we heard the reply at). `partial: true` (CLI "(partial,
  overheard)"): the forward route is only as far as a rebroadcast we overheard, not a route
  to the destination.
- `meshmap_nodes()` entries with `pre_2_3: true` are pre-2.3 senders.
- Which relay bytes carried the copies whose routes have unknown hops:
  ```sql
  SELECT f.relay_byte, COUNT(*) AS copies
  FROM route_hop h JOIN rx_frame f
    ON f.sender = h.sender AND f.packet_id = h.packet_id AND f.rx_time_ms = h.rx_time_ms
  WHERE h.nodenum IS NULL GROUP BY f.relay_byte ORDER BY copies DESC
  ```

## Raw SQL

`meshmap_query(sql)` runs one SELECT (max 1000 rows, 10 s); writes, ATTACH and PRAGMA writes
are refused. `*_ms` columns are epoch milliseconds, other times epoch seconds; node numbers
are unsigned 32-bit, written in hex as `!xxxxxxxx` (`printf('!%08x', sender)`).
