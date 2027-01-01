# Replay: a simulated Meshtastic device

`sim(action="start")` serves a capture or a generated mesh as a radio over TCP (or a serial line, below), the inverse of the recorder. An app, an Android emulator at `10.0.2.2:<port>`, or the meshtastic Python library connects to `host:port`, does the want-config handshake, and receives a paced packet stream restamped to "now", as from a real radio. Each session runs in a background thread. `sim_status` polls it, `inject` pushes packets into it, and `sim(action="stop")` tears it down. `meshtastic-mcp replay` serves the same from a shell.

## Needs

Nothing beyond the server: the `replay` toolset is on by default and generated meshes need no file. A `tak` squad with `wire="v2"` needs the tak capability (see [toolsets.md](toolsets.md)).

```python
s = sim(
    action="start", source="meshcon", sim_nodes=60, duration=150
)  # {"id", "connect", "connect_ws", ...}
sim_status(session_id=s["id"])  # packets_sent, connected, transport
inject(s["id"], "text", args={"body": "hello"})
sim(action="stop", session_id=s["id"])
```

`start` takes every parameter below; `stop` takes only `session_id`, and a start parameter passed to `stop` is an error.

## WebSocket

The same port also serves firmware's WebSocket phone API, as ESP32 firmware and meshtasticd do: connect to `ws://host:port/api/v1/ws` (`connect_ws` in the status) and exchange one `ToRadio` or `FromRadio` protobuf per binary message, with no `0x94 0xc3` header. The session tells the two apart by the client's first bytes, and `sim_status` reports the connected client's `transport`. As in firmware, text and empty messages are dropped, a message over 512 bytes closes with 1009, and a newer client of either kind replaces the attached one, which a WebSocket client sees as close code 4001. Stopping the session closes with 1001. There is no TLS, so `wss://` needs a proxy in front. `corrupt_frame` fuzzing flips bits in the message; the length-prefix fault has no WebSocket form. Outgoing messages are not capped, so a fuzzed or injected packet over 512 bytes, which firmware never sends, reaches the client, and the SDK closes on it with 1009.

## Sources

| `source` | What it serves | `kind` |
| --- | --- | --- |
| `meshcon` or `sim` | A generated synthetic MeshCon mesh, no file. | `sim` |
| `burningman`, `defcon` | A generated, calibrated event scenario: playa or convention geography, channels, the RF observer model, an encrypted and MQTT mix, and scripted traffic spikes. | `sim` |
| `conference-stress` | The dense-convention stress scenario. | `sim` |
| `*.db`, `*.db.gz` | A SQLite capture in the Burning Man / DEF CON / MeshCon schema, full-fidelity payloads. | `sqlite` |
| `*.jsonl` | A recorder `packets.jsonl`, best effort, payloads truncated. | `jsonl` |
| `*.mtcap` | A client-side log of the `FromRadio` frames a radio sent, full fidelity: the node DB from `node_info`, channels from `channel`, packets from `packet`. | `mtcap` |

`kind="auto"` (the default) infers the kind from the source string.

An `.mtcap` file is a 16-byte header (`MTCAP`, version byte 1, two zero bytes, the start as little-endian `u32` epoch seconds or 0 when the client had no clock, four reserved bytes), then records of `u32` milliseconds since the start, `u16` length and that many bytes of `FromRadio`, all little-endian. A client with no database or protobuf encoder can write one, so a walk through a mesh becomes a capture. A record cut short at the end is ignored.

## Serial line

`serial` serves the session on a serial line instead of TCP, as a radio with `serial.mode PROTO` does on its UART, for clients that talk to a radio over a UART rather than the network. `host`, `port` and `mdns` are then unused, there is no WebSocket form (`connect_ws` is empty), and `transport` in the status is `serial`.

- `serial="pty"` creates a pseudo-terminal. Its path is `serial.path` in the status (also `connect[0]`), and a client opens it like a USB serial radio: `meshtastic --port <path> --info`.
- Any other value is the path of an existing tty to attach to as the radio: an emulator's UART pty, or a USB-UART adapter wired to a device.

`serial_baud` (default 38400, the firmware serial module's default) is the line speed set on a device and the pace writes to a pty are spaced at; 0 is unpaced. A serial line has no connect or disconnect: the session counts as `connected` while the line is open, whether or not anything is listening on the far end, and a client that restarts just sends `want_config_id` again on the same line. `synced` in the status (and in each inject reply) is the signal that a client is there: it turns true when a handshake that includes the node DB completes, and false again when a new one starts or the line closes. Wait for it before injecting a stimulus a test depends on; a packet injected before then may be written to a line nobody reads. With `loop`, a device that goes away (an emulator that exits, an unplugged adapter) is reopened when it is back. From a shell: `meshtastic-mcp replay meshcon --serial pty`.

Serial mode needs a POSIX system (Linux, macOS); elsewhere it refuses to start, and TCP replay is unaffected. An existing tty is held by one session at a time: it is opened exclusively, and a second session asking for the same path is refused until the first is stopped.

## Pacing and window

Highest priority first:

1. `duration` compresses the whole windowed capture into that many wall-clock seconds, a steady `packets / duration`, so `duration=150` replays all of a capture in 2.5 minutes whatever its size.
2. `rate` sends a steady number of packets per second and ignores the capture's timing.
3. `speed` multiplies the original cadence, with idle gaps capped at `max_gap` seconds.

Pacing is deadline-anchored, so drift does not accumulate and a requested rate is delivered. `sim_status` reports `target_rate` against the live `achieved_rate`, so a stress run checks itself.

`start` and `end` (ISO-8601, UTC when no zone is given) window the capture. `loop` restarts at the end. `limit_nodes` caps the node DB of a file source (SQLite and `.mtcap`, keeping the most recently heard).

## Synthetic mesh

`sim_nodes`, `sim_days` and `sim_seed` size and seed the generator. Without `start`, a synthetic capture ends now, so a fresh app sees recent data.

`sim_profile` tunes a sim or preset source further: a dict, or a JSON-object string, of overrides deep-merged over the preset that `source` names. It is never a file path. An invalid profile (bad JSON, not an object, an unknown `beacon_presets` name) fails the call with the cause. It turns on and shapes features the presets leave off, for example:

| Override | Effect |
| --- | --- |
| `{"tak": {"team_nodes": 6, "wire": "v2"}}` | An ATAK squad; `wire="v2"` needs the tak capability. |
| `{"spikes": [{"start_h": 20, "hours": 2, "text_x": 8}]}` | A scripted traffic spike. |
| `{"observer": {"enabled": true, "loss_floor": 0.5, "mqtt_fraction": 0.3}}` | The RF gateway observer model. |
| `{"bots": {"count": 17, "storms_per_day": 200, "tapback_storm": 150}}` | A BBS and bot plane: auto-reply bots (ping-to-pong pile-ons, menu commands) egged on by attendees, tapback (emoji reaction) storms including one legendary message with 100+ reactions, bot beacons, and attendee-to-bot traceroute pairs. |

Alerts are on by default, for a client's alarm and External Notification paths. Two nodes act as detection sensors, as the firmware's Detection Sensor module sends: `<name> detected` on `DETECTION_SENSOR_APP` when triggered, with a trailing BEL (0x07) from the sensors that ring, and `<name> state: 0|1` on their state broadcast. Some nodes send the phone apps' alert bell, a text message with a BEL in it (`🔔 Alert Bell Character! \a`). Alerts are added after the observer stage, so none is thinned out, and drawn from a random stream of their own, so turning them off leaves a seeded capture's other packets as they were.

| Override | Effect |
| --- | --- |
| `{"detection_sensors": 0, "alert_bells_per_day": 0}` | No alerts. |
| `{"detection_events_per_hour": 2}` | Busier sensors (per sensor at peak activity; default 0.2). |
| `{"detection_bell_fraction": 1.0}` | Every sensor rings (default 0.5). |
| `{"detection_state_interval": 0}` | No state broadcasts (default every 12 hours). |
| `{"alert_bells_per_day": 24}` | More alert bells (default 4). |

The RF gateway observer set by `sim_profile["observer"]` is not the connected node; `observer_lat`/`observer_lon` below place that.

## Channels

`channels` (SQLite sources) is a caller-supplied channel list. It routes packets by their OTA channel hash and advertises the real PSKs, so the app live-decrypts encrypted packets. Each entry is `{"name": str, "psk": "<base64>", "primary": bool, "ota_hashes": [int, ...], "catch_all": bool}`. `psk`, `ota_hashes` and `catch_all` are optional: a channel's hash is derived from its name and PSK when not given, and a `catch_all` channel receives packets that match no hash. Without `channels`, the capture's name column becomes the channels, with placeholder keys.

## The connected node

| Parameter | Effect |
| --- | --- |
| `announce_interval` | Above 0, adds a "Replay Clock" node that posts a kickoff and a periodic "ETA - done/total" progress message to the busiest channel, so the app shows it is a replay. |
| `stats_interval` | How often the connected node publishes LocalStats while replay packets flow. 0 stops the periodic updates but keeps the initial snapshot before the node DB and, for a replay that does not loop, the final one. |
| `dupe_every` | Simulates a duplicate radio receive every Nth replay packet and counts it in LocalStats. 0 disables it. |
| `local_metrics_interval` | Emits a `DEVICE_METRICS` telemetry packet from the connected node every N seconds (default 300, 0 = off), as firmware reports its own battery, voltage, channel utilization, air utilization and uptime, so the app's Device Metrics view fills in. Channel utilization tracks the live replay load. |
| `modem_preset` | The advertised LoRa preset, such as `LONG_FAST` or `SHORT_TURBO`. |
| `firmware_edition` | The app's event banner: `VANILLA`, `DEFCON`, `BURNING_MAN`, `HAMVENTION`, and others. |
| `firmware_version` | Overrides the reported build. Unset, an event edition reports that event's real build, so the app's event-info build comparison behaves as with a live event node; an edition with no published build (see `EVENT_FIRMWARE_VERSIONS` in `replay/engine.py`) reports the historical placeholder. |
| `observer_lat`, `observer_lon` | Place the connected node, the app's "you are here", in 1e-7 degrees. The default is the capture's median position, so the map and node distances look right. |
| `observer_num` | This session's node number: identity, device id and mDNS TXT record. Unset, it is the process-wide default (`MESHTASTIC_REPLAY_OBSERVER_NUM`). Pass a distinct value per call to run concurrent sessions that do not present the same identity. |

## One mesh in several apps

- `clock_anchor` (epoch seconds) stamps the window's last packet at that instant and keeps the capture's own spacing, instead of stamping each packet "now" as it is sent. Sessions given the same anchor show their apps the same last-heard and message times.
- `hold` plays the window once per connection, then stays connected and quiet, and takes a client back after it hangs up, as a radio does.
- `beacon_listen` advertises the mesh beacon module as listening, so the app keeps the `MESH_BEACON_APP` packets it would otherwise drop.

`screenshot_set_start` uses all three to show the Android and iOS apps one mesh; see [screenshot-set.md](screenshot-set.md).

## Client sends

The session answers a connected client's packets as firmware does. Every packet gets a `QueueStatus` carrying its id. A `want_ack` packet is then resolved with a Routing packet whose `request_id` is that id: a broadcast gets the implicit ack from the observer to itself, a unicast to a node in the capture gets that node's ACK, and a unicast to any other node gets `MAX_RETRANSMIT` from the observer. The Routing packet arrives 0.5 to 1.5 seconds after the send. A packet without `want_ack` gets only the `QueueStatus`. Admin and traceroute requests get their own responses.

Admin requests a client sends while setting a radio up are answered or kept as a radio would, and nothing is transmitted:

- `get_canned_message_module_messages_request` gets `canned_messages` (`|`-separated; default the firmware's `Hi|Bye|Yes|No|Ok`), and `set_canned_message_module_messages` replaces that list.
- `get_ringtone_request` gets the firmware's default RTTTL.
- `set_channel`, a LoRa `set_config` and an External Notification `set_module_config` are kept and served on the next sync.
- `set_time_only`, `set_fixed_position` and `add_contact` (a `SharedContact` from a contact link) are taken without an answer, as firmware does, and logged as `time_set`, `fixed_position_set` and `contact_added` events.
- `begin_edit_settings` and `commit_edit_settings` are accepted.

What a client sets stays for the life of the session: a client that reconnects, or the next one to connect, is served the changed channels (keys included) and LoRa settings. Any client that can reach the session can make these changes; nothing checks who it is. Keep a session to one trust group, and start a fresh one to hand a clean radio to someone else. A channel set with a role the firmware does not know is refused (`channel_set_refused`). The capture's traffic follows the slot, not the channel's name or key: a slot the client disabled gets no traffic, and one it renamed or re-keyed keeps getting that slot's packets.

## Discovery

`mdns` advertises the session over mDNS/Bonjour as `_meshtastic._tcp` with the `shortname` and `id` TXT records real firmware publishes, so apps list it in network discovery (as `RPLY_4331`) with no manual IP entry. The default `None` is on unless the session binds loopback only. It is best effort: it prefers the `zeroconf` package, falls back to `dns-sd` or `avahi-publish-service`, and otherwise reports a hint under `mdns` in `sim_status`.

## Fuzzing

`fuzz` turns the stream hostile with fault injection and bad actors. It takes a preset name or a dict of overrides, optionally with a `preset` base, such as `{"preset": "adversary", "flooder_rate": 20}`.

| Preset | Faults |
| --- | --- |
| `light` | Rare corruption and loss. |
| `parser` | Malformed bodies and bad values that exercise the decoder. |
| `adversary` | Spoofing, flooding, forged ACKs, rogue ADMIN, evil-twin impersonation. |
| `chaos` | Everything, frame corruption included. |

`fuzz_seed` seeds it so a crash reproduces. `sim_status` reports fuzz activity (counts and recent events) under `fuzz`. `sim_status(fuzz_presets=True)` lists the presets with the fault categories each enables.

## Injecting packets into a running session

`inject` emits packets on a live session's connection, through the same send path as the stream, to drive app features on demand. It is the targeted counterpart to the fuzzer's random campaigns. Unless `from_node` is given, the sender is a synthetic injector node.

`inject(session_id, kind, ...)` sends one thing per call, chosen by `kind`. Each kind takes only its own parameters and refuses another kind's. The `text`, `position`, `nodeinfo` and `raw` kinds take `args`, `from_node`, `to_node`, `channel`, `count` and `fuzz`:

| `kind` | `args` |
| --- | --- |
| `position` | `lat`, `lon`, `altitude` |
| `text` | `body`, and `reply_id` with `emoji` for a tapback |
| `nodeinfo` | `id`, `long_name`, `short_name`, `hw_model`, `role` |
| `raw` | `portnum`, `payload_hex` |

`packet` takes the same parameters plus `packet_kind`, the builder's name for any other packet, such as `traceroute` with `route`, `snr_towards`, `route_back`, `snr_back` and a `request_id` in `args`. The remaining kinds (`waypoint`, `beacon`, `client_notification`, `fileinfo`, `traceroute`) take typed parameters, described below.

`fuzz=True` runs each packet through the session's active fuzz mutator first, to inject a deliberately malformed packet. `count` repeats the inject.

A geofence test: start a session, then

```python
inject(
    sid,
    "waypoint",
    lat=37.0,
    lon=-122.0,
    geofence_radius=500,
    notify_on_enter=True,
    notify_on_exit=True,
    name="Test",
)
inject(sid, "position", args={"lat": 37.0, "lon": -122.0}, from_node=tracker)
```

The typed kinds build one packet type each; every parameter is in [tools.md](tools.md).

- `waypoint` sends `WAYPOINT_APP` with geofence support: `geofence_radius` (meters), `bbox` (`[south, west, north, east]`), either or both, plus `notify_on_enter`, `notify_on_exit` and `notify_favorites_only`. Follow it with a `position` inject from a tracker node to cross the boundary.
- `beacon` sends `MESH_BEACON_APP` for Local Mesh Discovery. `message` is at most 100 bytes; `offer_channel_name`, `offer_channel_psk_hex`, `offer_region` and `offer_preset` advertise a mesh the app can offer to switch to.
- `traceroute` sends an unsolicited `TRACEROUTE_APP` RouteDiscovery reply, which an app records as an observed traceroute, since it shows a response only for a request it sent. To test the request UI, send a traceroute from the app and the engine answers with the matching `request_id`. `destination_node` is the node the reply comes from; without `route` a synthetic path is used, and without `snr_towards` and `snr_back` the reply carries no SNR.
- `fileinfo` sends a raw `FileInfo` FromRadio message, which firmware sends only during the handshake. Use `count` (each entry gets a distinct `file_name` suffix) or a huge `file_name` or negative `size_bytes` to probe a client's manifest handling.
- `client_notification` sends a top-level `ClientNotification`. `variant` is `low_entropy_key` (default), `duplicated_public_key`, `key_verification_number_request`, `key_verification_number_inform`, `key_verification_final` or `text`; `level` is `DEBUG` to `CRITICAL`.

## Hardware-free e2e

For e2e runs against a simulated radio, see [e2e.md](e2e.md).

## Failure modes

| Symptom | Cause and fix |
| --- | --- |
| `inject` returns `{error}` | Unknown `session_id`, or the session ended. Check `sim_status`. |
| `inject` is refused for a parameter | It belongs to another `kind`. Each kind takes only its own. |
| `connected` stays false | The client cannot reach `host:port`; use `0.0.0.0` and `10.0.2.2:<port>` from an emulator. |
| `invalid profile` on start | `sim_profile` was bad JSON, not an object, or named an unknown `beacon_presets` entry. |
| Two sessions look like one node | Give each a distinct `observer_num`. |
