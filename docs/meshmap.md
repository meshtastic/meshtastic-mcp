# MeshMap analysis

meshtasticd's MeshMap module records every copy of every frame its radio hears into a SQLite
database. The `meshmap_*` tools and the `meshtastic-mcp meshmap` CLI read that database and
derive who hears whom, through which relays, how well, and at what airtime cost. They never
write to it.

## Enabling the recorder

MeshMap runs only in meshtasticd builds linked with libsqlite3. In meshtasticd's `config.yaml`:

```yaml
MeshMap:
  Enabled: true
  DBPath: /var/lib/meshtasticd/  # directory holding meshmap.db
  RetentionDays: 30              # 0 keeps everything
```

## Finding the database

Every tool and subcommand takes a `db` path (a file, or a directory holding `meshmap.db`).
Without one they use `$MESHTASTIC_MCP_MESHMAP_DB`, then `/var/lib/meshtasticd/meshmap.db`.
`doctor` reports whether that database is readable and its schema version.

Supported schema versions are 1 and 2. A newer version is refused by number; upgrade
meshtastic-mcp. Version 1 has no `session` table, so our own node, our own echoes and
airtime are unknown, and each result's `notes` says so.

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
| `meshmap_nodes` | `meshmap nodes` | One entry per sender other than us: first and last heard, frames, direct receptions with SNR and RSSI, decode failures, role and hardware model, `hop_start` values (null: a pre-2.3 sender). |
| `meshmap_links` | `meshmap links` | Directed links with evidence `direct` (sender heard with no hops taken), `relay` (last relay of a relayed frame, named by its relay byte) or `traceroute` (consecutive route hops), each with sample count and SNR. |
| `meshmap_relays` | `meshmap relays` | One entry per relay byte: candidate nodes and roles, copies split into first, redundant and self echoes, median delay behind the first copy, SNR, hop limit left, airtime of all and of redundant copies. |
| `meshmap_traceroutes` | `meshmap traceroutes` | Each traceroute copy with its forward and return routes from their origin, unknown hops marked, per-hop SNR. |
| `meshmap_query` | `meshmap query SQL` | One SELECT or WITH ... SELECT, at most 1000 rows and 10 s. BLOBs come back as hex. |
| `meshmap_snapshot` | `meshmap snapshot` | A consistent single-file copy via the SQLite backup API, by default under `<MCP data dir>/meshmap/`. Never overwrites. |

`nodes`, `links`, `relays` and `traceroutes` take `since_hours` (counted back from the newest
frame, so a copied database works) and `limit` (1-1000; results report `total` and
`truncated`). Every CLI subcommand takes `--db` and `--json`.

## Definitions

- **Direct reception**: `hop_start` = `hop_limit`, heard over LoRa, not via MQTT.
- **Relay byte**: the low byte of the last relay's node number. It is resolved to the known
  nodes (senders and traceroute hops) with that low byte; `ambiguous` is true unless exactly
  one matches. Byte 0 means unknown and is counted as `unknown_relay_copies`.
- **First / redundant copy**: per (sender, packet id), the earliest LoRa copy we heard is the
  first; every later one is redundant. Copies of our own packets are `self_echoes` instead.
- **Airtime**: Semtech's LoRa formula with the session's spreading factor, bandwidth, coding
  rate and preamble, payload = `size` + 16 header bytes, explicit header, CRC on, low data
  rate optimization when a symbol exceeds 16 ms. Frames older than the first session use its
  settings.
- **Traceroute origin**: a request's forward route starts at its sender; a reply's forward
  route at the reply's destination and its return route at the reply's sender. Each hop's
  SNR was measured by that hop's node. A null node is a relay that did not add itself and
  never forms a link. A hop seen in both a request copy and its reply counts once.

## Tables

| Table | Rows |
| --- | --- |
| `rx_frame` | One per copy heard: `rx_time_ms`, sender, destination, packet id, channel hash, `hop_start`, `hop_limit`, `relay_byte`, `next_hop_byte` (null for pre-2.3 senders), transport, `snr`, `rssi` (LoRa only), `size`, `portnum`, `decoded` (0 no channel, 1 decoded, 2 decode failed). `airtime_ms` and `our_action` are not written yet. |
| `node` | One per sender: first and last heard (epoch s), role and hardware model from NODEINFO. |
| `remote_report` | TRACEROUTE, NEIGHBORINFO, TELEMETRY and ROUTING payloads, once per copy, with `request_id`. |
| `route_hop` | Traceroute routes: `direction` (0 towards, 1 back), `idx`, `nodenum` (null unknown), `snr_q4` (SNR x 4, null unknown). |
| `session` (v2) | One per daemon start or radio change: `our_nodenum`, firmware, region, modem preset (null custom), frequency, bandwidth, spreading factor, coding rate (x in 4/x), preamble. |
| `link`, `position` | Not written yet. |

`*_ms` columns are epoch milliseconds; other times are epoch seconds. Node numbers are
unsigned 32-bit values.
