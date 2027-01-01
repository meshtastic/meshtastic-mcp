# ATAK-CIV CoT emission reference

What ATAK-CIV puts on a streaming TCP output, derived from the `deptofdefense/AndroidTacticalAssaultKit-CIV` source. It tells a capture scenario what it can expect from the relay and what it must inject itself. The tools that capture are in [`atak-cot.md`](./atak-cot.md).

## CoT types ATAK emits

| Thing | Type |
| --- | --- |
| Self / friendly ground unit (default) | `a-f-G-U-C` |
| Quick-drop hostile / friendly / neutral / unknown | `a-h-G` / `a-f-G` / `a-n-G` / `a-u-G` |
| Spot marker | `b-m-p-s-m` |
| CASEVAC / 9-line | `b-r-f-h-c` |
| HLZ (medline) | `b-m-p-c-z` |
| Route | `b-m-r` (waypoints are `<link type="b-m-p-w">` children, not events) |
| Nav / GOTO waypoint | `b-m-p-w-GOTO` |
| Initial point / contact point | `b-m-p-c-ip` / `b-m-p-c-cp` |
| Sensor point (carries FOV) | `b-m-p-s-p-loc` |
| Observation point | `b-m-p-s-p-op` |
| SPI | `b-m-p-s-p-i` |
| Freeform drawing and polygon | `u-d-f` |
| Multi-polyline group | `u-d-f-m` |
| Rectangle / circle / ellipse | `u-d-r` / `u-d-c-c` / `u-d-c-e` |
| Drawing point | `u-d-p` |
| Vehicle outline / 3D vehicle model | `u-d-v` / `u-d-v-m` |
| Range and bearing line | `u-rb-a` |
| Range ring / bullseye | `u-r-b-c-c` / `u-r-b-bullseye` |
| GeoChat message | `b-t-f` |
| Chat delivery / read receipt | `b-t-f-d` / `b-t-f-r` |
| 911 emergency / cancel | `b-a-o-tbl` / `b-a-o-can` |
| Ring-the-bell / in-contact / custom / geofence breach | `b-a-o-pan` / `b-a-o-opn` / `b-a-o-c` / `b-a-g` |
| Delete | `t-x-d-d` (receive only) |
| Ping / pong | `t-x-c-t` / `t-x-c-t-r` |
| Mission-package transfer request / ack | `b-f-t-r` / `b-f-t-a` |
| Quick-pic image | `b-i-x-i` |
| Track history polyline | `b-m-t-h` |

Notes that change what a scenario expects:

- **Polygon and freeform are the same type.** Both are `u-d-f`. A closed shape repeats the first `<link>` as the last child, and import also accepts `closed="true"` on `<polyline>`. A scenario expecting two types will look broken.
- **K9 is not a type.** It is an ATAK role on the self PLI (`<__group role="K9"/>`, pref `atakRoleType`), and the type stays `a-f-G-U-C`. As a map icon it is `Military/K9.png` on type `a-u-G` with a `<usericon>` detail. The closest 2525 unit type is search and rescue, `a-f-G-U-C-V-S`.
- **Unit and vehicle types come from the 2525 picker, not Java constants.** The picker converts a 2525C code (`s_gpevat`) to a CoT type by stripping `s_`, dropping the third character, uppercasing and dash-joining, then prefixing `a-<affiliation>`. Examples: fixed-wing drone `a-f-A-M-F-Q`, rotary drone `a-f-A-M-H-Q`, civilian vehicle `a-f-G-E-V-C`, tank `a-f-G-E-V-A-T`, medical unit `a-f-G-U-S-M`. Swap `f` for `h`, `n` or `u` for the other affiliations.
- **Sensor FOV is a detail, not a type.** A `<sensor azimuth range fov vfov .../>` detail attaches to any marker. Type `b-m-p-s-p-loc` or an item with the `sensorFOV` meta carries one, and the FOV child item's UID is `<markerUID>-fov`.

## What reaches the wire

Everything external funnels through `CotDispatcher.dispatch()`. Only a few things send without an explicit user action.

**Self PLI is the only continuous automatic emitter.** Pref `dispatchLocationCotExternal` (default true) gates it; false sends nothing. `ReportingRate` ticks at 1 Hz and sends an unreliable (point to point) and a reliable (TAK server) copy per report.

| Strategy (`locationReportingStrategy`) | Rates |
| --- | --- |
| `dynamic` (default) | Stationary: unreliable 30 s, reliable 180 s. Moving: 20 s down to 2 s, scaled by speed. |
| `Constant` | Unreliable 3 s, reliable 15 s. |

Immediate sends fire on an altitude change over 50 m, a speed change over 3.13 m/s, a change to `locationUnitType`, `locationCallsign`, `locationTeam`, `atakRoleType` or `locationUseWRCallsign`, a `REPORT_LOCATION` broadcast, and connecting the stream. Flipping `atakRoleType` to `K9` therefore fires an instant PLI with the K9 role.

**Markers do not send on placement or edit.** Placement persists with `internal=true` by default, so nothing leaves. Only four paths set `internal=false`: picking contacts in the Send list, the details pane Send, the auto-broadcaster for markers toggled "broadcast" (repeats every `hostileUpdateDelay`, default 60 s, 0 disables), and the SPI tool (repeats every `spiUpdateDelay`, default 5 s). SPI and broadcast-toggled markers are the only self-sustaining marker emitters.

**Shapes, routes and R&B send only on an explicit share.** Plain creation emits nothing. A share is the details pane Send, or `atak_share_item`.

**Routes fork on size.** A route at most 64000 bytes with no attachments sends raw `b-m-r`. A larger route, or any shape with a photo attachment, goes out as a mission package: `b-f-t-r` on the wire plus an HTTP transfer, and no `b-m-r`.

**GeoChat.** "All Chat Rooms" broadcasts, an individual contact is point to point. The event is `b-t-f`, how `h-g-i-g-o`, stale one day, UID `GeoChat.<senderUid>.<conversationId>.<messageId>`, with `<__chat>`, `<remarks>` and `<link>` details. Receipts are automatic: a 1:1 chat gets `b-t-f-d` back at once and `b-t-f-r` when the line is displayed, with the original message id as UID. Self-chat and group rooms send none.

**911.** The toggle sends one event, `b-a-o-tbl`, stale after 10 s, with `<emergency type="911 Alert">`. Toggling off sends `b-a-o-can`. There is no repeat timer in CIV, so it is one shot per toggle.

**Delete is receive only.** CIV never emits `t-x-d-d`. Inject it from the harness: `type='t-x-d-d'`, a `<link uid=... relation="none" type="none"/>` and an optional `<__forcedelete/>`.

**Ping is native and automatic.** `t-x-c-t` (how `m-g`, zero point, UID `<selfUID>-ping`) comes from commoncommo after 15 s with no received data, repeats every 4.5 s, and the connection resets at 25 s. Idle a streaming connection for 15 s or more to capture pings. It is not in the TAKPacket-SDK fixture corpus.

**Never emitted.** Items with the `nevercot` meta. Inbound, the generic importer drops `y*`, most `t-*` (except `t-k-d`, `t-x-a-m-Geofence`, `t-x-d-d`, `t-s-v-e`), `b-t-f*` and `b-f-t-r`.

## Default network endpoints

Added on first start and persisted under `cot_inputs`, `cot_outputs` and `cot_streams`.

| Connect string | Direction | Name |
| --- | --- | --- |
| `0.0.0.0:4242:udp` / `0.0.0.0:4242:tcp` | input | Default / Default TCP |
| `239.2.3.1:6969:udp` | input and output | SA Multicast |
| `239.5.5.55:7171:udp` | input, disabled | SA Multicast: Sensor Data |
| `0.0.0.0:10011:udp` | input | PRC-152 |
| `0.0.0.0:8087:tcp` | input, internal | `request.notify` |

No streaming TCP output exists by default; a capture needs a `cot_streams` entry, which provisioning stages for the relay. The TAK server UI defaults to port 8089.

## Capturing every kind on one stream

Add a `cot_streams` entry. Set `dispatchLocationCotExternal=true` and `locationReportingStrategy=Constant` for dense PLI. Set `atakRoleType=K9` for an immediate K9 PLI. Drop an SPI for a free 5 s `b-m-p-s-p-i` repeat. Toggle "broadcast" on a `b-r-f-h-c` and lower `hostileUpdateDelay`. Send each marker, shape, R&B and route explicitly. Keep routes under 64 KB and attachment-free to get `b-m-r` rather than `b-f-t-r`. Send a 1:1 GeoChat from a peer to harvest `b-t-f-d` and `b-t-f-r`. Toggle 911 on, then off. Idle the link 15 s for `t-x-c-t`. Inject `t-x-d-d`.
