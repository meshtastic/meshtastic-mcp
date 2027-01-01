# ATAK / CoT capture and emulator fleet

A CoT relay that captures the Cursor-on-Target messages real ATAK emits, and a fleet of ATAK-CIV emulators that generate them. The captures are the ground truth for [`TAKPacket-SDK`](https://github.com/meshtastic/TAKPacket-SDK), which spec-derived fixtures miss: real ATAK attaches detail children the spec omits. What ATAK emits, and when, is in [`atak-cot-emission.md`](./atak-cot-emission.md).

## Needs

- The `tak` toolset, which is opt-in (`MESHTASTIC_MCP_TOOLSETS`, see [toolsets.md](toolsets.md)).
- For the fleet: the `android` capability (`adb`, the emulator and an AVD to clone) and an ATAK-CIV APK. The relay alone needs nothing beyond the server (pure stdlib).
- A physical ATAK phone can join the relay with a streaming input at the host's LAN IP and port (plain TCP, no SSL or auth).

## Tools

| Tool | What it does |
| --- | --- |
| `cot_relay_start` / `cot_relay_status` / `cot_relay_stop` | A plain-TCP CoT endpoint. Every `<event>` is saved to `<data_dir>/cot_captures/<session>/NNNN_<type>.xml` plus `manifest.jsonl`, and rebroadcast to every other client. `session` defaults to a UTC timestamp and must be one path component. One relay at a time. |
| `atak_fleet_up` / `atak_fleet_status` / `atak_fleet_down` | Clone a base AVD into N provisioned ATAK-CIV emulators pointed at the relay (`10.0.2.2:<relay_port>`). `fleet_up` runs in the background, so poll `fleet_status` until `phase=ready`. |
| `atak_drive_route` / `atak_drive_stop` | Feed an emulator a moving GPS track so its self-PLI reports a live course and speed. Runs in the background; progress shows in `fleet_status`. |
| `atak_share_item` | Broadcast an existing map item (marker, shape, route, R&B, bullseye) by its Overlay Manager name, so the relay captures its CoT shape. |

Arguments and return shapes are in [tools.md](tools.md).

```
cot_relay_start(port=8087)
atak_fleet_up(count=2, apk_path="ATAK-CIV.apk", base_avd="medium_phone")
atak_fleet_status()                  # poll until phase=ready
atak_drive_route("emulator-5554", [[41.60,-93.77],[41.61,-93.75]], speed_mps=12)
cot_relay_status()                   # peers, callsigns, per-type event counts
atak_drive_stop("emulator-5554")
cot_relay_stop(); atak_fleet_down()  # delete_clones=True also deletes the clones (confirm-gated)
```

Cold bring-up takes about 15 minutes, a snapshot restore about 60 seconds. After the first run, `atak_fleet_up` restores a snapshot named `provisioned_<apk-sha>`; it is keyed on the APK bytes, so a new ATAK build re-provisions. `atak_fleet_down(delete_clones=True)` discards the clones and their snapshots.

## CLI

`meshtastic-mcp-atak` runs the same library from a shell with no MCP server in the loop. Foreground commands stop on Ctrl-C and failures exit 1.

```bash
meshtastic-mcp-atak relay start --port 8087 --session s1
meshtastic-mcp-atak fleet up --count 2 --apk ATAK-CIV.apk --base-avd medium_phone [--relay-port 8087] [--no-snapshot]
meshtastic-mcp-atak provision emulator-5554 --apk ATAK-CIV.apk [--relay-port 8087]
meshtastic-mcp-atak position emulator-5554 41.60 -93.77 [--speed 3]
meshtastic-mcp-atak drive emulator-5554 --speed 12 --step 2 41.60,-93.77 41.61,-93.75
meshtastic-mcp-atak fleet down [--delete-clones]
```

`fleet down` is stateless: it kills every running emulator whose AVD name starts with `atak-node-`, never a foreign emulator, and with `--delete-clones` removes the stopped clones from disk.

## Watching logs

`manifest.jsonl` in the newest capture directory is one line per relayed event (seq, time, peer, type, callsign, bytes):

```bash
tail -F "$(ls -td "${MESHTASTIC_MCP_DATA_DIR:-$HOME/.local/share/meshtastic-mcp}"/cot_captures/*/ | head -1)manifest.jsonl"
```

Raw `adb logcat` on an emulator drowns in GL errors. Filter to ATAK's comms tag to see streaming connect, retry and receive lines:

```bash
adb -s emulator-5554 logcat -v time CommsMapComponentCommo:V '*:S'
```

## Behaviors the tools account for

- **Emulators are the primary node.** `adb emu geo fix` gives ATAK a genuine GPS fix. A physical device rejects Android's mock-location provider for self-position, so its PLI moves only by hand, and `atak_drive_route` takes emulator serials only.
- **`geo fix` takes longitude first.** The tools take `lat, lon` in map order and swap internally.
- **GeoChat needs two or more relayed clients.** A broadcast to "All Chat Rooms" from a lone client stays local and never reaches the wire. This is why the relay rebroadcasts.
- **Preferences go in `config/prefs/defaults`, no extension.** It is the only file ATAK ingests, once, at `ATAKActivity` start. Provisioning writes the relay stream, `locationCallsign`, `locationTeam`, `atakRoleType` and `locationReportingStrategy=Constant` (capitalized; lowercase is silently ignored). It also sets `atak.hint.*` to false and `plugins.emergency.beacon.enabled` to false, and exempts ATAK from Doze so no dialog interrupts a run.
- **Chat goes through the relay only with `autoDisableMeshSAWhenStreaming=true`.** Emulators on one host share a LAN, so ATAK otherwise learns peers' direct `ip:4242:tcp` endpoints and sends GeoChat point to point, bypassing the relay.
- **Self-PLI speed comes only from the fix.** `atak_drive_route` stamps velocity on each fix; course follows the virtual compass.
- **A lone client reconnects about every 2.5 minutes.** ATAK's link health check drops a silent connection and the client re-sends its self-PLI. With two or more clients relaying it is rarer.
- **Quiesce before snapshotting.** ATAK re-sends a pinned SPI (every 5 s, from the StateSaver DB) and the 911 beacon across its own restarts. Provisioning runs `atak.quiesce(serial)`, which force-stops ATAK, deletes `Databases/statesaver2.sqlite` and re-stages the beacon-off default. Call it yourself after restarting ATAK in place on a live node.
- **Emulator disk.** ATAK-CIV is about 108 MB and the default 6 GB userdata is nearly full, so the fleet boots with `-partition-size 8192`.
- **First run is scripted on emulators, manual on a phone.** Provisioning walks the EULA, permission, all-files-access, device-setup and battery-optimization dialogs. On a phone the install and EULA are manual.

## Failure modes

| Symptom | Cause and fix |
| --- | --- |
| `atak_fleet_up` returns but never reaches `ready` | Read `error` in `atak_fleet_status`. Common causes: no free console port pair from 5554 up, the base AVD is missing, or the APK path is wrong. |
| Emulators connect but the relay shows no chat | Mesh SA is bypassing the relay; see `autoDisableMeshSAWhenStreaming` above. |
| `cot_relay_start` fails to bind | A relay is already running. Call `cot_relay_stop` first. |
| `atak_share_item` fails | The item name is not in Overlay Manager, or the item has no send control. The one pixel tap is the radial menu's "details" slot, which ATAK draws on the GL surface and never exposes to a dump. |
| A physical phone's PLI will not move | Expected; see the mock-location rule above. |

## Bring-up test

`tests/atak/test_single_node_relay.py` boots one clone against a relay on an ephemeral port and requires a peer with a callsign within 3 minutes. It is `atak`-marked and skips unless `MESHTASTIC_MCP_ATAK_APK` points at an APK. `MESHTASTIC_MCP_ATAK_BASE_AVD` names the AVD to clone (default `medium_phone`; a missing AVD skips). It always provisions, so budget about 15 minutes.

```bash
MESHTASTIC_MCP_ATAK_APK=~/ATAK-CIV.apk pytest tests/atak -v
```

## Untrusted output

Captured CoT is remote-authored TAK content. The capture files hold the full events, marker and chat bodies included. `cot_relay_status` returns only per-peer callsigns and counts, and both the callsign and the files are untrusted. Do not combine them with `send` in one agentic task without human review. See `SECURITY.md`.
