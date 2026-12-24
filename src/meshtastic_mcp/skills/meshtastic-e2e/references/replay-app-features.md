# Simulated-radio app testing (features, load, discovery, traceroute, reactions)

For app behavior that reacts to mesh-delivered packets (a waypoint geofence raising a notification, a node appearing, a traceroute log filling in, a message list under conference-scale chatter), a `sim` session is the device plane: no radios, no native mesh, and exact control over the packets, the pacing and how the radio advertises itself. Every `sim` and `inject` parameter is in docs/replay.md; this page is the recipes.

One session model: `sim(action="start")` returns a session id; drive it with `inject`, read it with `sim_status(session_id=<id>)`, end it with `sim(action="stop", session_id=<id>)`. `stop` without an id ends every session. Sessions live in the server process, so drive them from the MCP server across calls. `meshtastic-mcp replay <source> ...` serves the same engine in the foreground for a human or a shell-scripted soak; Ctrl-C stops it.

Connect the app with `app(platform="android", action="launch", address="t10.0.2.2:<port>")` (iOS: `app(platform="ios", action="open_url", port=<port>)`).

## A. Feature injection: geofence, waypoints, alerts

```text
sid = sim(action="start", source="meshcon", port=4403)["id"]
app(platform="android", action="launch", address="t10.0.2.2:4403")
app(platform="android", action="clear_logcat")
inject(session_id=sid, kind="waypoint", lat=37.0, lon=-122.0, name="Test",
       geofence_radius=500, notify_on_enter=True, notify_on_exit=True)
inject(session_id=sid, kind="position", args={"lat": 38.0, "lon": -122.0}, from_node=<tracker>)  # outside
inject(session_id=sid, kind="position", args={"lat": 37.0, "lon": -122.0}, from_node=<tracker>)  # inside
inject(session_id=sid, kind="position", args={"lat": 38.0, "lon": -122.0}, from_node=<tracker>)  # outside again
```

Assert the enter and exit notifications (see Oracles). `fuzz=True` on an inject runs the packet through the session's fuzz mutator first, to send a deliberately malformed trigger to the decoder. The packet builders set proto fields the installed `meshtastic` Python package may predate, so a feature whose proto is newer still works. For a fully scripted run, start the session from a recorder `*.jsonl` or SQLite capture instead.

## B. Sustained load

Conference-scale traffic shakes out ANRs, message-list jank, node-DB churn and dropped-packet handling. The `conference-stress` preset is the ready scenario: DEF CON geometry, channels and RF model at gateway-observed density (about a real capture's 18 to 20 thousand packets for 1600 nodes), with the bot plane on (recipe E).

```text
sim(action="start", source="conference-stress", sim_nodes=1600, rate=140, loop=True)
```

```bash
meshtastic-mcp replay conference-stress --nodes 1600 --rate 140 --loop
```

Pacing precedence is `duration`, then `rate`, then `speed`. Self-verify with `sim_status`: `abs(achieved_rate - target_rate) / target_rate` should stay under 0.05. `achieved_rate` is re-anchored per connection, so an idle gap between app reconnects does not dilute it.

Assert on the app side that it stays responsive: `app_view(action="poll_for_text")` still answers, no ANR dialog appears, the node list reaches the expected count, the message list scrolls.

With `loop=True` a closed or backgrounded app (or a `Connection reset by peer`) severs only that connection; the session keeps listening and the next reconnect streams a fresh pass. A soak can bounce the app against one long-lived session while `packets_sent` keeps climbing.

Local device metrics and stats: the connected node reports two separately paced `TELEMETRY_APP` variants.
- `DEVICE_METRICS` fills the Device Metrics view (battery, voltage, uptime, channel utilization tracking the live rate). `local_metrics_interval` paces it (default 300 s, 0 off).
- `LOCAL_STATS` fills the Local Stats view (packets rx/tx, rx-dupe, online and total nodes, noise floor, uptime). `stats_interval` paces it (default 5 s, 0 keeps only the initial snapshot and, for a non-looping run, the final one). `dupe_every=N` simulates a duplicate radio receive every Nth packet and counts it there, to exercise the duplicate-health UI.

Assert with `poll_for_text` on an uptime, battery or online-nodes value. The app logs a node's own telemetry to these views only when `packet.from` is the connected node. `sim_status` reports `local_metrics` and `stats_sent`/`duplicates_seen`.

Client notifications: `inject(session_id=sid, kind="client_notification", variant=...)` pushes the device-to-client notifications real firmware raises, which a healthy device cannot produce on demand. Variants: `low_entropy_key`, `duplicated_public_key`, the three key-verification steps (`key_verification_number_request`, `_number_inform`, `_final`, with `nonce`, `remote_longname`, `security_number`, `verification_characters`, `is_sender`) and `text` (`message` and `level`). Assert on the rendered banner or dialog.

## C. mDNS discovery

A session advertises `_meshtastic._tcp` on `local.` with the `shortname` and `id` TXT records firmware publishes, so the app lists it in network discovery with no IP entry. It is on for non-loopback binds; `mdns=False` opts out.

```text
st = sim(action="start", source="conference-stress", sim_nodes=1600, rate=140)
st["mdns"]    # {"advertised": true, "backend": "dns-sd", "display_name": "RPLY_4331", ...}
```

Assert in the app: open Add device or the network picker and `poll_for_text(token="RPLY_")`; the row is `RPLY_<last 4 of id>`, and tapping it connects. From the shell:

```bash
dns-sd -B _meshtastic._tcp local.                       # macOS browse
dns-sd -L "Meshtastic Replay <label>" _meshtastic._tcp  # resolves host:port and TXT
avahi-browse -rt _meshtastic._tcp                       # Linux
```

Backends, in order: the `zeroconf` package, `dns-sd` (macOS), `avahi-publish-service` (Linux). With none, `mdns.advertised` is `false` with an `error` hint and the session still runs; connect by IP. A real WiFi node on the LAN also shows up in the picker; match on `RPLY_` or set `mdns=False` and connect by IP.

## D. Traceroute log

Apps keep only traceroute responses (nonzero `request_id`) in their log; in-flight requests (`request_id == 0`) are ignored. The sim emits request and response pairs with firmware `RouteDiscovery` semantics (relays-only route, endpoints implied by from and to, `len(route)+1` SNR entries, `hop_start > 0`), so the log fills on its own during a `conference-stress` or `defcon` run.

- Passive: stream `conference-stress` and assert the log grows: `poll_for_text` a known hop-list row, or open the traceroute log (Settings on Apple) and read the entry count off `ui_dump`.
- App-initiated: trigger a traceroute from the app toward a synthetic node; the engine answers with a `RouteDiscovery` that echoes your `request_id`, so the hop list, SNR and return route resolve in the UI.
- By hand: `inject(session_id=sid, kind="packet", packet_kind="traceroute", args={"route": [...], "snr_towards": [...], "route_back": [...], "snr_back": [...], "request_id": <target>}, from_node=<dest>, to_node=<requester>)`. A zero `request_id` makes the app drop it as a request. `kind="traceroute"` instead sends an unsolicited reply, which the app records as an observed traceroute.

## E. Reactions and the bot plane

Tapbacks are `TEXT_MESSAGE_APP` packets with `emoji=1` and `reply_id` set to the reacted message's packet id. The bot plane (`sim_profile={"bots": {"count": N, ...}}`, on in `conference-stress`) generates 17 meshing-around-style bots (ping-to-pong pile-ons, `cmd`, `motd`, `wx`, `joke` menus) egged on by attendees, and tapback storms threaded on real packet ids: a power-law tail and one broadcast collecting a large storm (`tapback_storm`, 147 by default in `conference-stress`). That message's body contains the word `tapback`.

```text
sim(action="start", source="conference-stress", sim_nodes=1600, rate=140, loop=True)
# in the app: search messages for "tapback", open the result
app_view(platform="android", action="poll_for_text", token="147")   # reaction count
```

Assert that the reaction count or badge renders, or that the message list stays smooth while thousands of reactions arrive. Tune volume with `sim_profile={"bots": {"count": 17, "tapback_storm": 150, "storms_per_day": 200}}`.

One reaction by hand: `inject(session_id=sid, kind="text", args={"body": "👍", "reply_id": <target id>, "emoji": True}, from_node=...)`. `reply_id` must be a packet id the app has received, and `inject` does not return the ids it mints, so a deterministic target needs a scripted capture or the bot plane.

## Oracles

- Visible UI text: `app_view(action="poll_for_text", token=...)` for device rows, hop lists, reaction counts, node counts. When the tree is empty (map overlays, Canvas), take `app_view(action="screenshot")` and read it.
- App log: `app(platform="android", action="clear_logcat")` before the stimulus so a prior run cannot match, then `app_view(platform="android", action="read_logcat", tags=[...], grep=<regex>)` for dispatch, workers and lifecycle events.
- System notifications (geofence enter and exit, message alerts, ANRs): `adb shell dumpsys notification --noredact`, matching the title or text line.

## Gotchas

- A leftover session on the port hijacks the app: it connects to that server and shows the wrong nodes. `sim(action="start")` fails with a port-in-use error; pass `port=0` to auto-pick, read the real address from `sim_status(...)["connect"]`, and `sim(action="stop")` ends all sessions.
- Concurrent sessions need distinct `observer_num`s.
- An `achieved_rate` below `target_rate` at a modest rate means the reader is the bottleneck, not the pacer: a backgrounded app stops draining its socket and back-pressures the send, which shows as a disconnect.
- Map overlays need the foss (MapLibre) flavor. Google Maps tiles do not render in an emulator without a key, so circle and box overlays and traceroute flyovers are invisible; build `--flavor foss`, the default, for them. The alert and traceroute logic is flavor-independent (assert via notifications or the log list).
- On an x86_64 emulator use a `google_apis` or `google_apis_playstore` image: the app ships ARM libraries only (since 2.8.6), and the plain image cannot run them. For an older build use its `universal` APK.
- Clear app state for a clean run (`adb shell pm clear <pkg>`): the app keeps its node DB across sessions, so stale nodes linger. Re-grant runtime permissions after, or reinstall through `app(platform="android", action="install")`.
- Driving Settings with a `sim` attached: the default sim injects traceroute responses that open a modal over the screen under test. Start it with `sim_profile={"traceroute_pairs_per_hour": 0}`.
