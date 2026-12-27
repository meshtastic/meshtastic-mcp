# MeshMap analysis

meshtasticd's MeshMap module records every copy of every frame its radio hears into a SQLite
database. The `meshmap_*` tools and the `meshtastic-mcp meshmap` CLI read that database and
derive who hears whom, through which relays, how well, and at what airtime cost. They never
write to it. For a node without the MeshMap module, `meshmap_record_start` records the same
database from the node's client API (see Recording from any node).

## Enabling the recorder

MeshMap runs only in meshtasticd builds linked with libsqlite3. In meshtasticd's `config.yaml`:

```yaml
MeshMap:
  Enabled: true
  DBPath: /var/lib/meshtasticd/  # directory holding meshmap.db
  RetentionDays: 30              # 0 keeps everything
```

## Recording from any node

A node whose firmware sends receive reports can be recorded over its client connection, serial
or TCP. The recorder sends `ToRadio.rx_report_subscription` with `rx_reports` and
`overheard_traceroutes` on, then writes one `rx_frame` row per `FromRadio.rx_report` and the
payload rows from the packets the node delivers. The result is a schema v1 database that
every `meshmap_*` tool reads.

| Tool | CLI | Does |
| --- | --- | --- |
| `meshmap_record_start` | `meshmap record` | Connects to `port` (default: the one node attached), subscribes, and records into `db` (default `<MCP data dir>/meshmap/recorded-<port>.db`) in the background. The CLI records in the foreground until Ctrl-C or `--duration` seconds, printing a status line every `--interval` seconds (default 60). |
| `meshmap_record_status` | | Each running recording: port, `db`, connection state, our node, `subscribed` (the node's answer), rows written by kind, `reports_lost`, `failures` (connection attempts or sessions that ended in an error), `last_error`. |
| `meshmap_record_stop` | | Stops one recording (`port`) or all of them, commits and releases the port. |

- The recording holds the port. Other tools on that port get a busy error. meshtasticd serves
  one TCP client at a time, so another client that connects ends the recording's connection.
- A dropped link is reopened with backoff (2 s, doubling to 60 s), whatever ended it, a
  `sys.exit()` inside the meshtastic library included; that one is logged with its
  traceback. `meshmap record` exits 1 if the recording ends without being asked to. The subscription is sent
  again whenever the node finishes a config dump, because the node drops it on disconnect and
  at every config request.
- `db` must be a new file or a schema v1 database. Rows are appended. A `session` row is added
  when the radio settings differ from the last one written. `nodedb` is snapshotted on
  connect and every 5 minutes.
- `rx_time_ms` is the node's uptime mapped to this host's clock, using the fastest delivery
  seen. It may lag that by up to 100 ppm of elapsed time, and it is re-anchored after a
  reboot.
- `subscribed` is what the node put in effect, all false when it refused (lockdown, no free
  subscriber slot, a build without receive reports) or ended it because lockdown came on.
  After an unlock the node does not resubscribe by itself; the recorder subscribes again
  at its next config dump (a reconnect). It stays null on firmware that sends no
  answer; there, `reports` staying 0 while the mesh is active means the same.
- `reports_lost` counts reports the node overwrote before this host read them (gaps in
  `RxReport.seq`). Their frames are missing from `rx_frame`.
- `rssi` is NULL when the node gave none; 0 is a real reading.

Differences from a database meshtasticd writes:

- `rx_frame.payload`, `fei_hz` and the RSSI sample columns are NULL, and `rx_corrupt` and
  `noise` are empty: reports carry no air bytes, frequency error or samples.
- Payload rows (`remote_report`, `route_hop`, `position`, `node.role`/`hw_model`) come from
  overheard traceroutes (every copy) and from packets the node delivers to its client: those
  addressed to it or broadcast on its channels. A unicast between two other nodes is recorded
  in `rx_frame` only. Each later copy of a delivered packet reuses the first copy's payload
  for its `remote_report` row. A traceroute addressed to the node is recorded for its first
  copy only, with the route as the node delivered it.
- `nodedb` comes from the client's node list: `next_hop` is NULL, and `heard_rf` is the node's
  `heard_on_current_lora`.

## Finding the database

Every tool and subcommand takes a `db` path (a file, or a directory holding `meshmap.db`).
Without one they use `$MESHTASTIC_MCP_MESHMAP_DB`, then `/var/lib/meshtasticd/meshmap.db`.
`doctor` reports whether that database is readable and its schema version.

The database must be schema version 1 (`PRAGMA user_version`). A file written by an older v1
build may lack later columns (`cr`, `payload`, `fei_hz`, the RSSI samples) or tables
(`rx_corrupt`, `noise`); the analyses that need them say so in `notes`. A v2 or v3 database
comes from a pre-release MeshMap build and is refused. One with every v1 column and table,
from the builds that numbered `fei_hz` v2 and the RSSI samples v3, keeps its rows once
`PRAGMA user_version=1` is set on it with meshtasticd stopped; move any other aside and let
meshtasticd collect a fresh one. Until meshtasticd writes its
first `session` row, our own node, our own echoes and airtime are unknown, every `self` flag
is false, and each result's `notes` says so.

## Permissions on a Pi

The database belongs to the user meshtasticd runs as. A reader needs read access to
`meshmap.db`, its `-wal` and `-shm` files and their directory. Either add your user to the
group that owns them (`ls -l` shows it; the error message names it):

```bash
sudo usermod -aG meshtasticd $USER   # then log in again
```

or copy the database with `sudo sqlite3 /var/lib/meshtasticd/meshmap.db '.backup /tmp/meshmap.db'`
and pass the copy as `db`. Reads go through a read-only connection with `query_only` set and an
authorizer that allows only SELECT; a live database in WAL mode reads while meshtasticd writes.

## Tools

| Tool | CLI | Result |
| --- | --- | --- |
| `meshmap_summary` | `meshmap summary` | Schema version, sessions (our node, firmware, region, modem settings), time span, row count per table, frames by decode state, distinct senders, our own echoes. |
| `meshmap_nodes` | `meshmap nodes` | One entry per sender other than us: first and last heard, frames originated, direct receptions with SNR and RSSI, decode failures, packets and undecoded packets with `all_undecoded`, role and hardware model, `hop_start` values (null: a pre-2.3 sender), `neighbour` with the frames it `transmitted` to us by how we know, `relayed_copies`, `origin_hops` and its latest `position`. Relays whose own packets never reach us are listed too. |
| `meshmap_links` | `meshmap links` | Directed links with evidence `direct` (sender heard with no hops taken), `relay` (last relay of a relayed frame, named by its relay byte) or `traceroute` (consecutive route hops), each with sample count and SNR. |
| `meshmap_relays` | `meshmap relays` | One entry per relay byte: candidate nodes and roles, collision evidence, copies split into first (and sole), redundant (and redundant after a strong copy) and self echoes, matched CRC-failed copies (`corrupt_copies`), median delay behind the first copy, SNR, hop limit left, airtime of all and of redundant copies. |
| `meshmap_traceroutes` | `meshmap traceroutes` | Traceroutes grouped by trip (requester and request id): answered or not, copies heard, forward and return routes with the SNR at each hop, unknown hops marked. `per_copy` (`--per-copy`) adds every copy. |
| `meshmap_topology` | `meshmap topology` | A graph: `nodes` (kind `self`, `neighbour`, `ambiguous_neighbour`, `origin`, `mqtt_only`, `route_only`, with role, hardware and names) and `links` (`neighbour` → self with inbound SNR, outbound SNR, frame counts, self echoes and collision evidence; `path` origin → neighbour with count and hops used; `observed` hop → hop between two other nodes, from traceroutes we overheard, with SNR), each node's latest `position` and each link's `distance_m` where both ends are placed. |
| `meshmap_link_quality` | `meshmap link-quality` | One entry per neighbour heard transmitting, best first: SNR and RSSI statistics, saturation, margin over the decode floor, copies below the nominal floor, direct delivery, outbound SNR and asymmetry, distance from us and free-space path loss beside the median RSSI. |
| `meshmap_noise_floor` | `meshmap noise-floor` | RSSI − SNR over weak copies, overall and per time bucket. `snr_below` (default −3 dB, CLI `--snr-below`) and `bucket_s` (default 3600, 60-604800, CLI `--bucket-s`). |
| `meshmap_mobility` | `meshmap mobility` | Per neighbour heard transmitting, a verdict `stationary`, `signal varying`, `drifting`, `mobile` or `unknown` with its evidence, caveat and the window it covers: bucket median SNR (RSSI when saturated), spread, trend and drift, the verdict's confidence, the hops and relays its own packets took, and its role. `bucket_s` (default 3600, CLI `--bucket-s`). `known_fixed` (CLI `--known-fixed`) and `meshmap-known.json` declare nodes fixed. See Mobility. |
| `meshmap_mqtt` | `meshmap mqtt` | Via-MQTT traffic on our LoRa channel: each packet's entry copy, the gateway entry points ranked by packets with confidence and evidence, re-injections, the origins behind each (`mqtt_only` or `also_rf`), each relay's share of copies and airtime on via-MQTT traffic, and copies and packets per `bucket_s` (default 3600, 60-604800, CLI `--bucket-s`) by origin and gateway. See Via-MQTT gateway. |
| `meshmap_reach` | `meshmap reach` | By local hour (0-23) and distance band from us: in `origin` mode (default), the packets that reached us via the mesh, by their origin's distance, with distinct origins and the fewest and median hops; in `direct` mode (CLI `--direct`), the frames heard straight from their sender. Unplaced senders apart; each sender's distance and band, furthest first, with no coordinates. `units` km or mi (CLI `--units mi`), `bands` in those units (default 10, 40 km or 6, 25 mi; CLI `--bands 10,40`; `bands_km` / `--bands-km` in km) and `tz_offset_min` (default this machine's local time; CLI `--tz-offset-min`). See Reach. |
| `meshmap_packet` | `meshmap packet SENDER ID` | Every copy of one packet: time, delay behind the first, direct or the resolved relay, hops used, SNR, RSSI, MQTT, decode state, self echo. |
| `meshmap_redundancy` | `meshmap redundancy` | Copies per packet over LoRa: extra copies of all frames from other nodes, echoes of our own apart, a copies histogram, busiest packets first. |
| `meshmap_corrupt` | `meshmap corrupt` | CRC-failed frames: each matched to its packet where a good copy confirms it, with its error bits, the LoRa blocks and times they fell in, burst / scattered / mixed, and the copies heard that may have collided; the rest unverified with plausibility checks. Totals by tier and pattern, near misses per relay byte, corrupt-to-good ratio per `bucket_s`. Relay SNR baselines read `baseline_hours` (default 48; 0 the whole database) ending at the window's end. See CRC-failed frames. |
| `meshmap_fei` | `meshmap fei` | The radio's frequency error estimate (`fei_hz`, SX126x) per transmitter: the sender for copies heard direct, the relay byte for relayed copies. Median, mean, spread and range of good copies, split by coding rate, and of CRC-failed frames a good copy confirms. Each transmitter's offset from the median of all their medians, which cancels this radio's own crystal error. `min_frames` (default 5) leaves out sparse transmitters. See Frequency error. |
| `meshmap_frame_rssi` | `meshmap frame-rssi` | RSSI sampled during each frame's airtime (`MeshMap.RssiSampleMs` set): `rise` (highest sample minus the frame's RSSI) and `span` (highest minus lowest), CRC-failed frames against good copies, overall and per transmitter as in `meshmap_fei`. `min_frames` (default 5). See RSSI samples. |
| `meshmap_sampled_noise` | `meshmap sampled-noise` | The `noise` table per `bucket_s` (default 60, a multiple of 10): samples, min, n-weighted mean and max, with the LoRa copies and CRC-failed frames received in each bucket, oldest first, the newest `limit`. `by_noise_max`: sampled buckets in quartiles by their loudest sample, with the corrupt share of each. See RSSI samples. |
| `meshmap_query` | `meshmap query SQL` | One SELECT or WITH ... SELECT, at most 1000 rows and 10 s. BLOBs come back as hex. |
| `meshmap_snapshot` | `meshmap snapshot` | A consistent single-file copy via the SQLite backup API, by default under `<MCP data dir>/meshmap/`. Never overwrites. |

`nodes`, `links`, `relays`, `traceroutes`, `topology`, `link_quality`, `noise_floor`,
`mobility`, `mqtt`, `redundancy` and `corrupt` take a window:

- `since` / `until` (CLI `--since` / `--until`), inclusive, each one of:
  - relative, `-2h`, `-30m`, `-1d`, `-45s` (the minus is optional; on the CLI write
    `--since=-2h` or `--since 2h`), counted back from the newest frame in the database, not
    from now, so a copied database still has a window;
  - ISO 8601, with or without a zone (no zone is read as UTC);
  - epoch milliseconds.
- Results echo `window_start_ms`, `window_end_ms` and their ISO forms, and `notes` says how a
  relative or zoneless time was read.

The list tools also take `limit` (1-1000; results report `total` and `truncated`).
`meshmap_packet` takes `sender` (`!89abcdef`, `0x89abcdef` or a number) and `packet_id` (a
number or `0x...`). Every CLI subcommand takes `--db` and `--json`.

## Definitions

- **Direct reception**: `hop_start` = `hop_limit`, heard over LoRa, not via MQTT.
- **Via-MQTT copy**: a LoRa frame with `via_mqtt` set: a gateway took the packet from MQTT
  and put it on air, and our radio heard it (or a relay's copy of it). Its relay byte and
  SNR are a real RF last hop, so relay attribution, neighbours, links, link quality, noise
  floor, mobility, relays (airtime, first, sole and redundant counts) and CRC-failed frame
  matching all count it; results that do say how many in `via_mqtt_copies`, and `notes`
  reads "includes N via-MQTT copies". Its hop fields add the origin's path to its uplink
  gateway to the downlink path, so origin-side results leave it out: origin hops and
  `hops_used`, direct reception and `direct_delivery`, `frames_originated` and paths from an
  origin to its first relay. A downlink gateway rebroadcasts one hop down like any relay, so a
  via-MQTT copy with `hop_start` = `hop_limit` comes from no standard gateway: it attributes
  nothing and is flagged `nonstandard_hops` (on its `meshmap_packet` copy and its entry point).
  `meshmap_nodes` counts a node's via-MQTT frames in
  `via_mqtt_frames`. `mqtt_only` is true for a node heard via MQTT that sent no LoRa frame of
  its own without `via_mqtt` in the window, transmitted nothing to us (no neighbour) and has no
  nodedb row with `heard_rf` 1; `mqtt_gateways` lists the entry points (see Via-MQTT gateway)
  its via-MQTT packets came through, most packets first, then the busier entry point.
- **Via-MQTT gateway**: a gateway that downlinks a packet from MQTT keeps the `hop_start` and
  `hop_limit` of the envelope, which the uplink gateway published after the origin -> uplink
  path, and rebroadcasts it one hop down under its own relay byte; each relay after it lowers
  `hop_limit` again. A packet's entry copy is its earliest via-MQTT copy with the most hops
  left; its relay byte, attributed as links do, is the packet's entry point (`id` the node, or
  `relay:0xNN` unresolved). The entry copy's `hops_used` (`hop_start` − `hop_limit`) says:

  | `hops_used` | `note` |
  | --- | --- |
  | 1 | "the gateway": the origin uplinked its own packet, and this node downlinked it |
  | 2 or more | "the gateway, or upstream of it": the gateway with the origin further from its uplink, or a relay upstream of the gateway |
  | 0 | `nonstandard_hops`: a gateway that doesn't decrement, or non-standard firmware |

  `uplink_hops_min` (`hops_used` − 1) is the fewest hops the uplink gateway can have been from
  the origin. Packets with no hop fields or relay byte 0 have no entry point
  (`unknown_entry_packets`). `meshmap_mqtt` aggregates entry points over packets: `packets`,
  `share` of the packets with an entry point, distinct `origins`, `gateway_packets` (entered
  with one hop used), `hops_used` and `uplink_hops_min` seen, `nonstandard_hops`, and
  `confidence`:

  | Confidence | When |
  | --- | --- |
  | `high` | at least `high_gateway_packets` (2) gateway packets, via a byte that resolves to a node |
  | `medium` | one such packet, or packets from at least `min_origins` (2) origins |
  | `low` | otherwise: one origin's packets could be its own route |

  `evidence` says which. `reinjections` counts packets in which one relay byte carried two or
  more copies at one hop limit, none naming a next hop: MQTT delivered the packet twice, or the
  gateway retransmitted its own copy (e.g. after a missed implicit ACK); never proof of a
  relay-byte collision. Each entry point lists its origins as `mqtt_only` (as above)
  or `also_rf` with `rf`: `rf_frames` (its own LoRa frames without `via_mqtt`), `neighbour` or
  `nodedb_heard_rf`. `airtime` gives each relay byte with via-MQTT copies its `copy_share` and
  `airtime_share` of those copies; a node with `lora.ignore_mqtt` drops via-MQTT packets, so a
  neighbour that never relays MQTT traffic may simply have that set. Buckets count each copy at
  its time and each packet at its entry copy's. Notes on relay-byte splits cover only bytes that
  carried a via-MQTT copy.
- **Relay byte**: the low byte of the last relay's node number. Byte 0 means unknown and is
  counted as `unknown_relay_copies`. Candidates are the known nodes with that low byte (the
  `node` and `nodedb` tables and traceroute hops, never our own node, even though nodedb has a
  row for it), ranked by evidence
  drawn from the whole database. `method` says how `resolved` was chosen, first match wins:
  1. `traceroute`: exactly one candidate was the last hop of a traceroute copy we heard via
     this byte (relays add themselves before rebroadcasting).
  2. `direct_sender`: exactly one candidate was heard with no hops used.
  3. `nodedb_direct`: exactly one candidate has a nodedb row with `hops_away` 0 and
     `heard_rf` 1.
  4. `sole_candidate`: exactly one candidate.
  5. `snr_anchor` or `snr_split_by_elimination`: see below.
  6. `ambiguous` (several, none settled) or `no_candidate`: `resolved` is null.

  `possible_collision` is true when the byte's SNRs split into two clusters at a gap of at
  least 10 dB (`snr_clusters` gives count, mean, min and max of each), when two candidates
  each have traceroute or direct evidence (probably two nodes share the byte), or when the
  byte repeats in one packet (certainly two; see Repeat in packet). `our_byte` is true when
  the byte equals our own node's low byte; our radio does not hear itself, so that is another
  node.

  A candidate's own SNR comes only from frames proven to be its own: the mean SNR of the
  traceroute copies it sent us (`traceroute_copy`, see Traceroute copy below), then the mean
  of its direct frames (`direct_snr`). NodeDB's `snr` and `hops_away` are the last packet's
  and change with routing (a neighbour reads 1 hop away, at its relay's SNR, once a NodeInfo
  reaches us through another node), so they never attribute a copy: a 0-hop NodeDB `snr`
  only breaks a tie between two candidates equally close to a cluster, and a further one is
  never used. The main cluster is the larger one (every copy when the SNRs form one cluster).
  Each copy via the byte is attributed by the first rule that names a node:
  1. **Traceroute copy**: the node its own route names (below).
  2. **Elimination** (`snr_split_by_elimination`): when the collision is proven (see Repeat
     in packet), the byte has exactly two candidates and only one of them has its own SNR
     within 3 dB of a cluster's mean (of one cluster only), that cluster goes to it and the
     other cluster to the other candidate (evidence `elimination`, `evidence_snr` null). A
     third transmitter missing from NodeDB cannot be ruled out, and `notes` says so.
  3. **Anchor** (`snr_anchor`): the candidate whose own SNR is within 3 dB of the main
     cluster's mean (the nearest, if several) sent the whole main cluster, with or without
     proof of a collision and whatever the other candidates' evidence. `anchor` names it with
     its evidence.
  4. **Nearest own SNR** (`snr_nearest`): when at least two candidates have their own SNR and
     every two lie at least 10 dB apart (`nearest_evidence` lists them; otherwise null), a
     copy goes to the candidate whose own SNR is nearest its SNR, if within 3 dB.
  5. Otherwise the copy goes to `resolved`; outside the main cluster it is an outlier.

  When the anchor and the nearest-own-SNR rule (or elimination) give the two clusters to two
  nodes, the byte is split: `split` names the evidence used (`traceroute_copy`, `direct_snr`,
  `elimination`, joined by `+`), and `split_nodes` gives each node's cluster and copies.
  `resolved` is the main cluster's node, and `method` becomes `snr_anchor` or
  `snr_split_by_elimination` when that changes it. `outlier_copies` (relays) and
  `outlier_frames` (topology links) count the copies outside the main cluster of an unsplit
  byte, and the link's `snr` leaves them out. A link part whose every copy was named by
  rules 1 or 4 carries method `traceroute_copy` (rule 1 only) or `snr_nearest`.
- **Traceroute copy**: a relay appends itself to the route it extends before rebroadcasting:
  `route` on a request, `route_back` on a reply. MeshMap records a copy's routes as received,
  before our own node adds to them, and pads a relay that did not add itself with an unknown
  hop. So when the last entry of that route ends in the copy's relay byte, that node sent us
  this copy, whatever the byte's resolution. Links, topology, link quality and
  `meshmap_packet` attribute such a copy to that node; a packet copy's `relay` carries
  method `traceroute_copy`, and its other copies follow the rules above, over every copy of
  the byte in the database.
- **Self**: frames, routes and hops of our own node (from the session table) carry
  `self`, `src_self` / `dst_self`, `sender_self` / `destination_self`, `origin_self` or
  `self_echo`, and our node is kind `self` in the topology, named from its nodedb row.
  Without a session row the flags are false.
- **Frame counts**: a node's `frames_originated` counts frames it sent; a topology neighbour
  link's `frames` counts every frame heard from that neighbour, its own direct frames plus the
  copies it relayed. `nodedb_last_heard_ms` is NodeDB's own last-heard time; null when there is
  no nodedb row or NodeDB never stamped the node (`last_heard` NULL or 0).
- **Neighbour**: a node we decoded a frame from that it transmitted: one of its own heard
  with no hops used, or a relayed copy attributed to it (by its traceroute copy, the byte's
  resolution, anchor, nearest own SNR or elimination; outliers do not count). It need not
  have sent us a packet of its own directly: a relay whose own packets reach us through
  another node is still a neighbour. `meshmap_nodes` gives `neighbour`, `transmitted`
  (those frames by how we know: `direct` or the relay-byte method), `relayed_copies` and,
  apart, `origin_hops`: the hop counts its own packets took to reach us over LoRa (0 is
  direct). Topology nodes and link quality entries carry `origin_hops` too.
- **Topology**: a neighbour (above) is kind `neighbour`; an unresolved byte is an
  `ambiguous_neighbour` with id `relay:0xNN`. An `mqtt_only` node is kind `mqtt_only`, with an
  `mqtt` link (`count` packets; `gateway` and `note` as the entry point's) to each entry point it came
  through; every node carries `mqtt_gateways`. An origin is a node heard only through relays
  that never relayed a copy attributed to it. A neighbour link's `outbound_snr` is the SNR a traceroute hop recorded
  at that neighbour right after our node: how it heard us. Without a session row our node is
  the placeholder `self`. Neighbour and ambiguous neighbour nodes, and every link quality
  entry, carry `neighbour_evidence` says why it is a neighbour, as counts: `own_packets` (its own
  packets heard over LoRa in the window, not via MQTT) and `own_packets_direct` (of those,
  heard with no hops used and its own relay byte), `relayed_copies` (copies it relayed to us),
  `traceroute_copies` (traceroute copies in the window whose route ends with it: it sent them
  to us), `relay_byte` and `shares_relay_byte_with` (the other known nodes with that low
  byte; an ambiguous neighbour's candidates). How the byte's copies were named is a detail:
  `relay_byte_method`, `relay_byte_resolved_id` and `relay_byte_split`. The CLI prints it
  under each neighbour: "evidence: heard directly 14 of its 14 own packets / relayed 315
  copies / in 3 traceroutes / shares relay byte 0xf0 with !e66788f0 (relay byte 0xf0:
  direct_sender -> !0e807cf0)".
  An `observed` link runs from one route hop to the next in a traceroute we overheard (another
  node's): `target` heard `source` at the SNR the route records, so it is a link between two
  other nodes we never measured ourselves. Both ends are full node numbers from the route
  (the origin, or a hop); a hop with our node at either end is left out (our own links are
  measured directly), and an unknown (NULL) hop links to nothing on either side. Each (trip,
  direction, previous hop, node) counts once, however many copies repeat it. `count` gives
  those measurements, `snr` their statistics (null when every SNR was unknown),
  `first_seen_ms` and `last_seen_ms`. Each direction is its own link; `reverse_snr` is the
  opposite direction's `snr`, for asymmetry. A node known only from such routes is kind
  `route_only`. CLI: `source .> target  observed N  snr ...  reverse ...`.
- **Trip**: one traceroute request (its requester and packet id) and the replies to it, which
  carry that id as `request_id`. `answered` is true when we heard a reply copy. `forward` is
  the fullest route seen from the requester to the destination: a reply's, which carries the
  forward route complete, over a request copy's, then the most hops, then the most known hops.
  `back` is the fullest return route from the replies. Each hop's `snr_db` is what that hop's
  node measured from the one before; null for an unknown hop. Every hop has `source`
  `route`, except one: when we are the requester and heard a reply, `back` ends with our node,
  `source` `rx_frame`, its `snr_db` the SNR of that reply copy in `rx_frame` (the route never
  records its last leg). `partial` is true when `forward` came from a request copy only: it
  ends at the last relay we overheard, not at the destination. `unknown_only` keeps trips
  with an unknown hop on either route. With `per_copy`, a reply copy addressed to us gets the
  same last hop in its `back`.
- **Extra copies**: per (sender, packet id), every LoRa copy after the first; every copy of
  our own packet is an echo and counts apart. Via-MQTT copies count, but never as direct;
  `mqtt_frames_excluded` counts frames not heard over LoRa.
- **First / redundant copy**: per (sender, packet id), the earliest LoRa copy we heard is the
  first; every later one is redundant. Copies of our own packets are `self_echoes` instead.
  `sole_copies` counts first copies that were the packet's only one; `redundant_after_strong`
  counts redundant copies heard after an earlier copy of the packet at 0 dB SNR or better.
- **Repeat in packet**: one node relays a packet once, so a relay byte carrying two copies of
  one packet proves two nodes share the byte. `collision_proven` is then true and
  `repeat_in_packet` gives `packets` and up to three examples (`snr` and `hop_limit` per copy,
  `dt_ms` from first to last). A next-hop relay retransmits its own copy unchanged, so copies
  with one hop limit count only when none names a next hop. Via-MQTT copies never count:
  MQTT can deliver one packet twice, or a gateway retransmit its own copy, and a relay
  rebroadcasts each. The proof outranks an SNR split
  as evidence that a collision exists, but does not say which nodes.
- **Airtime**: `rx_frame.airtime_ms` when meshtasticd wrote it, else Semtech's LoRa formula
  with the session's spreading factor, bandwidth and preamble and the copy's own coding rate
  (`rx_frame.cr`, 4/5 to 4/8 from its LoRa header) when recorded, else the session's; payload
  = `size` + 16 header bytes, explicit header, CRC on, low data rate optimization when a symbol
  exceeds 16 ms. Frames older than the first session use its settings. A database without the
  `cr` column reads it as unknown. Link quality lists the coding rates each neighbour's frames
  carried as `coding_rates` (`[{cr, frames}]`, outliers left out; CLI "cr 4/8 x12"): the
  transmitter sets it, so a relay's copies show the relay's.
- **SNR saturation**: on strong links SNR stops tracking signal strength (on the Pi capture,
  +5.5 to +7.75 dB at −26 to −47 dBm), so SNR ranks only weak links and RSSI ranks strong ones.
- **NodeDB SNR**: for a node more than 0 hops away, nodedb's `snr` is the last relay's copy,
  not that node's own link.
- **Link quality**: per neighbour, over every copy it transmitted (its own direct frames and
  its relays; a split byte's copies go to their cluster's node, outliers are left out).
  - `snr` (with `snr_stddev`, population) and `rssi`: statistics at our radio.
  - `saturated`: median SNR above `saturation_db` (+5 dB); `rank_by` is then `rssi`. Links
    are listed saturated first by RSSI, then by median SNR.
  - `floor_db` / `floor_source`: the lowest SNR of any copy in the window (`observed`; every
    `rx_frame` row passed the radio's CRC) when that is below the nominal floor for the session's
    spreading factor, else the nominal one (`nominal`: SF7 −7.5, SF8 −10, SF9 −12.5, SF10 −15,
    SF11 −17.5, SF12 −20 dB). `margin_db` is the median SNR minus `floor_db`, a lower bound
    when saturated. `below_nominal_floor` counts copies under the nominal floor.
  - `direct_delivery`: of the packets the neighbour originated and we heard by any path
    (`origin_packets`), how many we heard directly from it (`direct_packets`: `hop_start` =
    `hop_limit` and relay byte = its low byte), and `ratio`, `direct_packets` /
    `origin_packets`. A lower bound on the
    link's delivery: managed flooding cancels rebroadcasts, so missing relay copies are not
    losses.
  - `outbound_snr`: traceroute hops right after our node (the first hop of our own request):
    how the neighbour heard us. `asymmetry_db` = median inbound SNR (`snr`) − median outbound
    SNR (`outbound_snr`): positive means we hear the neighbour better than it hears us;
    sample counts are each statistic's `n`. A hop repeated in later copies of the request or
    its reply is one measurement and counts once.
  - `outbound_only`: the node heard us in a traceroute but sent nothing we heard in the
    window. It still gets an entry, with `frames` 0 and every inbound field (`snr`,
    `snr_stddev`, `rssi`, `margin_db`, `below_nominal_floor`, `asymmetry_db`) null; `notes`
    counts them.
- **Noise floor**: RSSI − SNR is the noise floor only on weak copies (SNR below `snr_below`);
  on strong ones SNR is saturated and the difference means nothing. Buckets start on
  multiples of `bucket_s` since the epoch.
- **Mobility**: from the frames a neighbour transmitted (as for Neighbour, outliers left
  out), the median SNR per `bucket_s` bucket; when its median SNR is above `saturation_db`
  (5 dB) and RSSI was recorded, the median RSSI instead (`metric`). `drift_db` is the larger
  of `spread_db` (max − min of the counted bucket medians) and `trend_change_db` (the
  least-squares slope's magnitude times the hours from the first counted bucket to the last),
  so a steady trend counts against `stationary` even when the spread is small. Thresholds, all
  in `thresholds`:

  | Setting | Value | Meaning |
  | --- | --- | --- |
  | `min_frames_per_bucket` | 3 | a bucket with fewer frames is not counted (`counted` false) |
  | `min_buckets` | 2 | fewer counted buckets: `unknown` |
  | `stationary_spread_db` | 3.0 | `drift_db` at or below: `stationary` |
  | `mobile_spread_db` | 10.0 | `drift_db` above: `mobile`; between the two: `drifting` |
  | `uncertain_band_db` | [2.5, 4.0] | `drift_db` above 2.5, up to 4.0: `signal_confidence` `medium` |
  | `thin_below_buckets` | 4 | fewer counted buckets: `signal_confidence` `low` |
  | `trend_min_buckets` | 5 | counted buckets a consistent trend needs |
  | `trend_min_db` | 2.0 | `trend_change_db` a consistent trend needs |
  | `trend_min_r2` | 0.6 | `trend_r2` (R² of the linear fit to the bucket medians) a consistent trend needs |
  | `propagation_min_r` | 0.7 | Pearson r of a node's bucket medians with a declared-fixed node's that cites it in `moves_with` |
  | `propagation_min_shared_buckets` | 4 | counted buckets the two must share for that |
  | `silent_after_s` | 7200 | not heard this long before the window's last frame: said in `evidence` |
  | `fixed_roles` | ROUTER, ROUTER_LATE, CLIENT_BASE | reported as `role_hint` `fixed` |
  | `position_slack_m` | 30.0 | added to two fixes' `uncertainty_m` before they count as movement |
  | `flat_min_buckets` | 4 | counted buckets a flat signal needs |
  | `flat_max_r2` | 0.3 | `trend_r2` below: flat (with the other two) |
  | `flat_max_db` | 2.0 | `drift_db` at or below: flat (with the other two) |
  | `speed_min_fixes` | 3 | fixes reporting a `ground_speed` that a sustained speed needs |
  | `speed_sustained_m_s` | 1.0 | median `ground_speed` above, over those fixes: sustained |
  | `coarse_precision_bits` | 16 | `precision_bits` at or below: a cell of hundreds of metres or more |

  A node `stationary` by drift with a consistent trend (all three `trend_min_*` met) is
  `drifting`: a steady rise or fall outweighs scatter of the same size. A node
  `stationary` by drift whose fewest hops changed between buckets holding at least
  `min_frames_per_bucket` of its own packets (`hops_used.fewest_per_bucket`) is `drifting`.
  `signal_confidence` qualifies `signal_verdict`: `low` from fewer than `thin_below_buckets`
  counted buckets; else `medium` with `drift_db` inside `uncertain_band_db`, or when a change
  of hops alone made it `drifting`; else `high`; null when `unknown`.
  A `drifting` signal always has a `caveat`: a change of a few dB over hours fits slow
  movement and a fixed node under changing propagation alike, and a path changes as relays
  come and go. The role never changes the verdict. `relays` (how its own packets' copies reached us) is reported, not scored:
  flooding varies it for a fixed node too. `trend_db_per_h` is the least-squares slope of the
  counted bucket medians. `heard_us_after` is the latest traceroute hop at which the node
  heard us, when that came after its last frame: still in range of us, though we no longer
  hear it.

  `signal_flat` is true with at least `flat_min_buckets` counted buckets, `trend_r2` under
  `flat_max_r2` and `drift_db` at most `flat_max_db`.

  Positions in the window then overrule that `signal_verdict`, the first rule that applies
  deciding (`basis`):

  | Rule | `verdict` | `confidence` |
  | --- | --- | --- |
  | two fixes further apart than their `uncertainty_m` plus `position_slack_m` (a still receiver's GPS wander) | `mobile` | `high` |
  | a sustained ground speed (median above `speed_sustained_m_s` over at least `speed_min_fixes` fixes reporting one) and `signal_flat` false | `drifting`; `mobile` stays `mobile` by signal | `medium`; `low` on a `low` or unknown signal |
  | two or more fixes finer than `coarse_precision_bits` that agree | `stationary` to their precision | `high`; `medium` when the signal says `drifting` or `mobile` |
  | latest position (fix, else NodeDB's) with `location_source` LOC_MANUAL | `stationary`, unless the signal says `mobile` | `medium`; `low` on a `low` signal |
  | none of these (`basis` `signal`, speeds set aside included) | `signal_verdict`, with `drifting` and `mobile` read as `signal varying` | `signal_confidence`, at most `medium` |

  `verdict` reserves `drifting` and `mobile` for position or hop-pattern evidence: a fix that
  moved, a sustained ground speed, or a change in the fewest hops per bucket. A drifting or
  mobile signal with none of these is `signal varying`, whatever the role: a signal alone
  cannot tell a moved node from changing propagation. Every verdict the signal decides alone
  is at most `medium`. A mobile signal adds the caveat "its signal alone says mobile; with no
  position, hop change or sustained ground speed behind it, that is signal variation, not
  movement"; a `role_hint` `fixed` adds "fixed role: likely propagation (e.g. diurnal)". A
  mobile signal backed by a sustained speed stays `mobile` (`basis` `signal+speed`) at most
  `medium`; a drifting or mobile signal backed by a hop change keeps its verdict and
  `signal_confidence` (`basis` `signal+hops`, or `signal+speed+hops`). `drifting` or `mobile`
  with a fixed role adds "its role (X) suggests a fixed node". `basis` is one of `position`,
  `speed`, `location_source`, `signal`, `signal+speed`, `signal+hops`, `signal+speed+hops`.

  A ground speed never makes a node `mobile` on its own. One that is not sustained is
  ignored, and `evidence` says so; the `basis` stays `signal`. With `signal_flat` true, reported speeds are GPS jitter:
  `evidence` says "GPS speed reports inconsistent with a flat signal (likely jitter)" with
  the maximum and median. At `coarse_precision_bits` or coarser, position is never the basis:
  fixes that agree add "its N fixes agree within ±X m (precision B bits)" to `evidence`, and
  the caveat says the position cannot show movement within its cell, so below that a ground
  speed is the only position input. A speed `drifting` carries a caveat that a still GPS can
  report a speed. `position` gives the
  fix count, the latest position, `moved_m` against `allowed_m` for the pair furthest beyond,
  `max_ground_speed`, `median_ground_speed` and `speed_fixes` (fixes that report one). The
  CLI prints `confidence` after the basis.

  Nodes the operator knows are fixed are declared with `known_fixed` (CLI `--known-fixed
  !0e807cf0,!e66788f0`, repeatable) and in `meshmap-known.json` beside the database, a JSON
  object of node id to a free-text note:

  ```json
  {"!0e807cf0": "permanent install", "!e66788f0": "on the water tower"}
  ```

  The two are merged. A missing file is ignored; malformed JSON, anything but an object of
  strings, or a key that is not a node id is refused with the file's path. The file is only
  read. A declared node's `verdict` is `fixed (declared)`, `basis` `declared`, `confidence`
  `high`, and `declared_fixed` is `{note, source}` (`file`, `parameter` or `file+parameter`);
  its caveat reports any signal change as propagation variation ("declared fixed (permanent
  install); RSSI varied 7 dB over 12 h: propagation variation"), never drift or movement. Its
  evidence and signal fields stay. The result lists `known_fixed` (`{id, note, source,
  heard}`), `known_file` and `known_file_found`; the CLI prints "declared fixed: ..." first.

  Declared nodes are reference links. An undeclared node that is `signal varying`, `drifting`
  or `mobile` on anything but its position, and whose counted bucket medians rise and fall
  with a declared node's (Pearson r of at least `propagation_min_r`, 0.7, over at least
  `propagation_min_shared_buckets`, 4, buckets both counted), lists it in `moves_with`
  (`{id, r, shared_buckets}`, strongest first) and its caveat ends "likely propagation: moves
  with !0e807cf0 (declared fixed), r=0.8". A `drifting` or `mobile` verdict then drops one
  confidence step; the verdict itself and `signal varying`'s confidence stay. It never raises
  confidence.
- **Reach**: `mode` says what counts (`mode_label` says it in words, and so does the CLI's
  first line):

  | `mode` | Counts | Placed by |
  | --- | --- | --- |
  | `origin` (default): "reached us via the mesh" | each packet (sender, packet id) with a copy heard over LoRa, any hops, not via MQTT, once, at its first such copy's hour | its origin (sender) |
  | `direct` | each packet heard directly (no hops used, not via MQTT), at its first direct copy's hour: the sender transmitted it to us | its sender |

  Per hour and band (`{senders, packets, frames, hops_min, hops_median}`): `senders` distinct
  senders (origins in origin mode) within the hour, `packets` distinct packets, `frames` the
  copies of them counted, and `hops_min` / `hops_median` over each packet's fewest hops used
  (0 in direct mode). Each sender has the same totals. A sender's distance runs from our
  NodeDB position to its latest position (as in Position below). `units` is `km` or `mi`
  (1 mi = 1609.344 m); `bands` are 1-7 increasing positive edges in those units (default 10
  and 40 km, or 6 and 25 mi; `bands_km` gives them in km, with units km only): `label`
  "<10 km", "10-40 km", ">=40 km" with `min` inclusive and `max` exclusive, and `min_km` /
  `max_km` the same in km. A sender carries `distance_m` / `distance_uncertainty_m` in metres
  and `distance` / `distance_uncertainty` in `units`, rounded to 0.5 `units` unless
  `precise_distances` (Distance privacy below); the CLI prints it in `units`, rounded to its
  uncertainty as in topology. `band_uncertain` is true when `distance` ±
  `distance_uncertainty` crosses an edge. A
  sender with no position, or every sender when our node has none, is `unplaced`. `hours`
  holds all 24 local hours, each per band and unplaced. Hours are this machine's local time (DST included), or UTC plus
  `tz_offset_min` (-720 to 840). No coordinates are returned or printed.

  Reach reads several databases of our node together: `db` a list (CLI `--db a.db --db
  b.db`), or a directory meaning every `meshmap*.db` in it (sorted; a path given twice counts
  once). They are merged in memory: each packet (sender, packet id) keeps only the copies of
  the database that heard it first, NodeDB and `node` rows the newest (`updated_at`,
  `last_heard`), so our position is the newest NodeDB row's, and positions and sessions every
  distinct one. A database lacking columns another has reads them as NULL. `dbs` lists each
  database read (`{db, frames, first_ms, last_ms, first_iso, last_iso}`, one entry for one
  database), `db` names them joined by " + ", and the CLI prints a "db ...: N frames, first
  to last" line for each when there are several. Only reach reads several.
- **Position**: a node's latest position is its newest `position` row in the window, else
  NodeDB's stored one (`source` `position` or `nodedb`); ours is always our NodeDB row.
  `nodes` and `topology` nodes carry it as `position`: degrees, `altitude`, `precision_bits`,
  `uncertainty_m`, `location_source_name`, `ground_speed`, `rx_time_ms`, `fix_time_ms` and
  `age_s` (before the window's end, else the newest frame; from `rx_time_ms`, and for NodeDB's
  from `fix_time_ms`). `clock_ahead` is true when `fix_time_ms` is more than 10 minutes after
  `rx_time_ms`, or for NodeDB's after the snapshot's `updated_at`: the sender's clock is wrong,
  so NodeDB's age counts from `updated_at` instead (CLI: "clock ahead"). Fixes are ordered by
  `rx_time_ms`, never by fix time. Older v1 files whose `position`
  table has no `packet_id`, or whose `nodedb` has no position columns, read as no positions.
- **Precision**: the firmware truncates a position to `precision_bits` p
  (PositionPrecision.cpp `truncateCoordinate`): it keeps the top p bits of `latitude_i` and
  `longitude_i` and moves the point to the middle of that cell, 2^(32 − p) × 1e-7 degree on a
  side (about 360° / 2^p). `uncertainty_m` is half the cell's diagonal at that latitude, the
  furthest the true position can be. Null, 0 and 32 are full precision: 0 m.
- **Distance**: great-circle (haversine, Earth radius 6 371 008.8 m) between two positions;
  `distance_uncertainty_m` is the two `uncertainty_m` added. When it is at least `distance_m`,
  `distance_note` reads "same or adjacent precision cell": the two are only known to be within
  the uncertainty of each other (at 13 bits, four nodes can share one cell's centre). The CLI
  then prints "within ~4 km", and otherwise rounds the distance to the uncertainty's first
  significant figure ("1.1 km ±0.5"). `link_quality` measures from our position to each
  neighbour's, `topology` along each link with both ends placed; `position_source` names each
  end's source.
- **Distance privacy**: several precise distances from us to placed nodes locate our node, so
  `link_quality`, `topology` and `reach` round every distance by default: `distance_m` to
  0.5 km (0.5 mi in reach's miles), `distance_uncertainty_m` up to a multiple of that and at
  least it ("2.0 km ±0.5"). Path loss is computed from the rounded figures. `distance_note`
  still says what the precise figures do, and reach places bands from them.
  `precise_distances: true` (CLI `--precise`) gives the full figures; each result's
  `precise_distances` says which it holds. `mobility`'s `moved_m` and `allowed_m` are between
  one node's own fixes, not from us, and stay precise. Node `position` fields (topology and
  nodes, ours included) are not rounded.
- **Path loss**: `fspl_db` = 20 log10(4π d f / c), the free-space loss over `distance_m` at the
  session's `frequency_mhz`, given only when `distance_uncertainty_m` is under half of
  `distance_m`. From half the distance up to (not including) the distance, `fspl_db` is null
  and `fspl_db_range` is [loss at max(d − u, 1 m), loss at d + u] (CLI "86.5-96.0 dB"). Once
  the uncertainty reaches the distance there is no path loss: both are null and `fspl_note`
  reads "distance within its uncertainty" (CLI "fspl -"). All three are null without a
  distance or when both positions are one exact point. It assumes no transmit power or antenna gain: transmit power
  + gains − `rssi_median` is the real path loss, and the difference from `fspl_db` is the
  excess over free space.
- **Undecoded**: `undecoded_packets` counts a sender's packets of which no copy decoded
  (`decoded` 0 or 2); `all_undecoded` is true when that is all of them. Frames that fail CRC go
  to `rx_corrupt`, never `rx_frame`, so this is a channel or key we do not share (or PKI
  direct messages), not a weak link.
- **Traceroute origin**: a request's forward route starts at its sender; a reply's forward
  route at the reply's destination and its return route at the reply's sender. Each hop's
  SNR was measured by that hop's node. A null node is a relay that did not add itself and
  never forms a link. A hop seen in both a request copy and its reply counts once.

## CRC-failed frames

meshtasticd writes a frame that fails the LoRa CRC to `rx_corrupt`, never to `rx_frame`.
Nothing in a corrupt frame is trusted unless a good copy of its packet confirms it, and
`meshmap_corrupt` is the only analysis that reads `rx_corrupt`: no links, relays, topology or
other counts include corrupt frames, apart from `meshmap_summary`'s row count and
`meshmap_relays`' `corrupt_copies` (matched frames only).

Copies of one packet carry the same encrypted payload byte for byte, since relays rebroadcast
it unchanged, and under AES-CTR a bit error in the ciphertext stays one bit. Between copies
only hop_limit (the low 3 flag bits), next_hop and relay_node change. A good `rx_frame` copy,
rebuilt as its header columns plus `payload`, therefore predicts every other bit of a corrupt
copy, and the bits that differ are exactly the errors.

Parameters: `match_window_s` (default 60, CLI `--match-window-s`), `max_error_fraction`
(default 0.125, `--max-error-fraction`), `bucket_s` (default 3600, `--bucket-s`), `limit`.

- **Tiers**:
  - `matched`: the frame's bits are compared with every good copy with a `payload` of the same
    total length within `match_window_s`, leaving out hop_limit, next_hop and relay_node (and
    the channel hash when the copy has none). The corrupt header chooses no candidates.
    Copies of one packet count as one candidate, at their closest. The closest packet matches
    when it differs in at most `max_error_fraction` of the compared bits and every other
    packet's closest copy is at least twice as far (or there is none).
  - `unverified`: no match. `reason` is `no_candidate`, `too_far` or `ambiguous`, with the
    closest two candidates (`best`, `runner_up`). `best_error_fraction` is the best
    candidate's error bits over its compared bits against `max_error_fraction` (`too_far`
    when above it); `runner_up_ratio` is the runner-up's error bits over the best's against `runner_up_factor` (2; `ambiguous` when under it). The header as read is under `maybe` (null under 16 bytes).
    `checks`: `from_in_nodedb` (the from field is in the `nodedb` table), `hops`
    (hop_limit ≤ hop_start ≤ 7; the 3-bit field cannot exceed 7), `channel_hash_seen` (in a
    good `rx_frame` row), `size` (at least the 16-byte header); `plausible` when all pass.
    `header_valid` true (CLI: "PHY header ok") means only that the LoRa PHY header passed
    its CRC, so the frame length is right. The 16-byte mesh header is payload to the PHY: it
    can be garbage (a from of 0x94677e02, a to of 0xf3f3ffff) with `header_valid` true.
  - `header_error`: `header_valid` 0; no bytes, only counted. `no_bytes`: a row whose header
    was valid or unknown but whose `raw` is NULL or empty (the radio read failed before
    filling the buffer, e.g. an SPI error); never matched, only counted.
- **Errors** (matched): `error_bits`, `error_bit_offsets` (byte × 8 + bit, bit 0 least
  significant, from the start of the frame), `error_byte_offsets`, split into
  `header_error_bits` (bytes 0-15) and `payload_error_bits`. `relay_byte` and `hop_limit` are
  as read. `relay_byte_suspect` / `hop_limit_suspect`: an error fell in the same LoRa block,
  so they may be wrong (without a session row: any header error). `relay_byte_seen`: a good
  copy of the packet carried that relay byte. `near_miss`: it did not, and the byte is not
  suspect: a relay's copy no good frame shows, which we would otherwise have missed.
- **Relay SNR** (matched, and unverified with a header as read): `relay_resolved_id` is the
  node the relay byte as read resolves to, as in `meshmap_relays`; `relay_own_snr_db` the
  median SNR of the good frames that node transmitted over the baseline (null when it sent
  none we heard). The baseline, and the split and attribution evidence behind it, is
  `baseline_hours` (default 48, CLI `--baseline-hours`) ending at the window's end, or the
  whole database when that is shorter or `baseline_hours` is 0, whatever `since` and `until`
  are: a one-minute window keeps every node's baseline. The result gives the span read as
  `baseline_start_ms` / `baseline_end_ms` (with ISO forms) and `baseline_span_h`; the CLI
  prints "relay SNR baselines: <start> to <end> (<h> h)", with ", whole database" for 0. `relay_candidate_snrs` lists every node on the byte with such an own SNR, that
  node first; on a split byte each node's frames are its own cluster's. `relay_snr_implausible`
  is true when the frame's SNR lies at least 10 dB from every one of them: the byte is
  misread, or a stronger signal overlapped. Null without the frame's SNR or any candidate's.
  When the resolved node does not fit but another does, the frame is not flagged and
  `relay_snr_note` says "fits <id>, the other node on 0x<byte>" (CLI: "relay SNR fits ...").
  A hint only; the relay attribution is left as read.
- **Blocks**: from the session's spreading factor (SF), bandwidth, coding rate (CR) and
  preamble, in LoRa explicit-header framing. A symbol lasts Ts = 2^SF / BW; low data rate
  optimisation (DE) is on when Ts > 16 ms. The preamble lasts (preamble + 4.25) Ts. Block 0
  is 8 symbols at CR 4/8 and carries SF−2 nibbles: the 5 LoRa header nibbles, then the first
  SF−7 frame nibbles. Each later block is 4+CR symbols and carries SF−2·DE nibbles. Each byte
  is sent low nibble first. The interleaver spreads a block over all its symbols, so a block
  (5 symbols, 41 ms, at SF11 / 250 kHz / 4/5) is the resolution. `blocks` lists each errored
  block with its start and end in ms from the start of the preamble. The frame started at
  `rx_time_ms` minus its airtime (`rx_corrupt.airtime_ms` when written, else computed);
  `first_error_ms` is the epoch ms of the first errored block. `rx_time_ms` is when
  meshtasticd logged the frame, so every derived time carries its handling delay.
- **Pattern**: `burst` when the errored blocks form one run of consecutive blocks at least 2
  long, or a single block with at least 3 error bits; `scattered` when every errored block
  has one error bit and no two are adjacent; `mixed` otherwise; `clean` when no compared bit
  differs (the errors fell in hop_limit, next_hop, relay_node or the CRC itself). A burst
  suggests a collision; scattered errors suggest a frame near the noise floor.
- **Colliders**: for `burst` and `mixed` frames only, every `rx_frame` LoRa copy or other `rx_corrupt` row whose start (its
  `rx_time_ms` minus its airtime) is within one block of `first_error_ms`, or which was on air
  during the errored blocks (`overlaps`). A good copy's airtime is as in Airtime above
  (`airtime_ms`, else computed at its `cr`). Its `rx_time_ms` is stamped where the
  router takes the packet, slightly after an `rx_corrupt` row's, which is stamped in the
  radio's error path: a good copy's start reads late by the queue delay (a few ms on native),
  one reason the tolerance is a whole block. `offset_ms` is its start minus the first error. A
  corrupt candidate carries its matched identity (`verified`), else its header as read.
  `collider`: `same_packet` when a verified candidate is a copy of the frame's own packet
  (another relay rebroadcasting it: a relay storm), `other`, or `unheard`; `n/a` for a
  `scattered` frame, whose lone bit errors look like noise rather than an overlap (no
  `colliders` are listed); null without errors or timing.
- **Summary**: `tiers`, `patterns` (matched frames), `near_misses_by_relay_byte`,
  `same_packet_colliders`, and per bucket the `rx_corrupt` rows (every tier), the `rx_frame`
  rows heard over LoRa (`good`) and `corrupt_ratio` = corrupt / (corrupt + good).
- **Relays**: `meshmap_relays` counts `corrupt_copies` per relay byte, because a relay byte is
  all a corrupt copy names its relay by and the relays view is keyed by it; `link_quality`
  ranks resolved neighbours by SNR statistics of good copies, which corrupt copies would skew.
  Only matched, relayed copies (the good copy's hop_start above the hop_limit read) whose
  relay byte and hop_limit are not suspect count, with the default match settings.
  `corrupt_copies_unlisted` counts those via a byte with no good relayed copy in the window.

## Frequency error

`fei_hz` is the SX126x estimate of how far a frame's carrier sat from our tuned frequency,
in Hz. It mixes the transmitter's crystal error with ours. `meshmap_fei` takes the median
of each transmitter's medians as `common_offset_hz` (our own error, plus the mesh's average)
and reports each transmitter's `offset_from_common_hz`; only transmitters with `min_frames`
good copies count toward it.

- **Transmitter**: the sender when the copy was heard direct (hop_start = hop_limit), the
  relay byte otherwise, resolved to a node where possible. A relay's copies of many senders
  pool under its byte.
- **by_cr**: good copies per coding rate, to compare short and long frames from one radio.
- **CRC-failed frames** count toward a transmitter only when a good copy matches them and
  neither the hop_limit nor the relay byte is suspect; the rest are `corrupt_unattributed`.
  `corrupt_minus_good_median_hz` is the difference of the two medians.
- Notes say why there is no data: a file from an older build has no `fei_hz` column; one whose
  LoRa copies all have none came from a radio that does not report it, or from receive reports.

## RSSI samples

With `MeshMap.RssiSampleMs` set, meshtasticd reads the radio's instantaneous RSSI (dBm at the
antenna) at that interval. Samples taken during a frame's airtime go into its row as
`rssi_n`, `rssi_min`, `rssi_max` and `rssi_mean`, all NULL when none fell in it. Every
sample, frames included, goes into `noise`, one row per 10 s.

- **rise** = `rssi_max - rssi`: how far the loudest sample rose above the frame's own RSSI.
- **span** = `rssi_max - rssi_min`: how much the level moved during the frame.
- Interference that corrupts a frame raises its rise and span: compare `corrupt_frames` with
  `good` in `meshmap_frame_rssi`, and the corrupt share of the top quartile of
  `meshmap_sampled_noise`'s `by_noise_max` with the bottom one.
- `corrupt_in_unsampled_buckets` counts failures in buckets with no samples (sampling off).
- Notes say why a result is empty: a file from an older build without the columns, or one
  recorded with sampling off or from receive reports.

## Tables

| Table | Rows |
| --- | --- |
| `rx_frame` | One per copy heard: `rx_time_ms`, sender, destination, packet id, channel hash, `hop_start`, `hop_limit`, `relay_byte`, `next_hop_byte` (null for pre-2.3 senders), transport, `snr`, `rssi` (LoRa only), `size` (bytes after the 16-byte header), `airtime_ms` (as the radio timed it; null when unknown or not LoRa), `cr` (the x of coding rate 4/x from its LoRa header, 5-8; null when unknown or not LoRa; absent from older databases), `portnum`, `decoded` (0 no channel, 1 decoded, 2 decode failed), `payload` (the encrypted bytes after the header, as received; null on older rows), `fei_hz` (the radio's frequency error estimate for the frame in Hz, SX126x only; null when unknown and in recorded databases), `rssi_n`, `rssi_min`, `rssi_max`, `rssi_mean` (count and dBm statistics of the RSSI samples taken during the frame's airtime; null when none). `our_action` is not written yet. |
| `rx_corrupt` | One per frame that failed the LoRa CRC: `rx_time_ms`, `size` (the whole frame, header included), `snr`, `rssi`, `airtime_ms`, `error` (RadioLib state), `header_valid` (1: the LoRa PHY header's CRC passed, so the length is right; it says nothing about the 16-byte mesh header, which is payload to the PHY. 0: PHY header error. Null unknown), `raw` (the whole frame as read; null when `header_valid` is 0), `fei_hz`, `rssi_n`, `rssi_min`, `rssi_max`, `rssi_mean`, as in `rx_frame`. Absent from databases written before MeshMap kept CRC-failed frames. |
| `noise` | Every RSSI sample, one row per 10 s bucket: `t_ms` (bucket start), `n`, `min`, `mean`, `max` (dBm at the antenna). Empty while `MeshMap.RssiSampleMs` is unset. |
| `node` | One per sender: first and last heard (epoch s), role and hardware model from NODEINFO. |
| `position` | One per decoded POSITION_APP packet (not per copy), keyed by (`nodenum`, `packet_id`), from the first copy heard: `rx_time_ms`, `pos_time` (the sender's fix time, s), `latitude_i` / `longitude_i` (1e-7 degree), `altitude` (m MSL), `precision_bits`, `location_source` (LocSource), `ground_speed` (m/s); null when the sender left them unset. Packets with no coordinates are not stored. |
| `remote_report` | TRACEROUTE, NEIGHBORINFO, TELEMETRY and ROUTING payloads, once per copy, with `request_id`. |
| `route_hop` | Traceroute routes: `direction` (0 towards, 1 back), `idx`, `nodenum` (null unknown), `snr_q4` (SNR x 4, null unknown). |
| `session` | One per daemon start or radio change: `our_nodenum`, firmware, region, modem preset (null custom), frequency, bandwidth, spreading factor, coding rate (x in 4/x), preamble. |
| `nodedb` | meshtasticd's NodeDB, upserted every few minutes: `updated_at` (epoch ms), `last_heard`, `long_name`, `short_name`, `hw_model`, `role`, `hops_away`, `next_hop` (low byte), `snr`, `via_mqtt`, `heard_rf`, and NodeDB's stored position: `latitude_i`, `longitude_i`, `altitude` (reads 1 where the sender sent 0; `position` keeps the 0), `position_time` (s), `location_source`, `precision_bits` (null when unset), all null when it has none. Names, role and hardware are taken from here ahead of `node`. Includes our own node, whose position is our only location. `last_heard` is NULL when NodeDB never stamped the node. |

`*_ms` columns and `nodedb.updated_at` are epoch milliseconds; other times are epoch
seconds. Node numbers are
unsigned 32-bit values.
