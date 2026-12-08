# Emulator lab: hardware-free closed loop (Android)

The Android app runs in an emulator (AVD) and the mesh is `meshtasticd` native nodes on the host. No radios and no phone. For a mesh with no firmware at all, use a `sim` session instead (`replay-app-features.md`, docs/e2e.md).

```
host
  meshtasticd #1 (DUT)    --+
  meshtasticd #2 (tester)   +-- UDP multicast mesh (224.0.0.69:4403)
       |                         |
  TCP :4403                 TCP :4404
       |                         |
  Android emulator          MCP tools (tcp://127.0.0.1:4404)
  app -> 10.0.2.2:4403
```

BLE cannot be emulated; this path is TCP only.

## Device plane

`meshtastic_mcp.emulator.native_node` builds and runs the nodes (no tool covers this). `build_lab(binary, workdir, count)` makes nodes on ports 4403 (DUT), 4404 (tester) and up; per node `start()`, then `configure()` once it has booted, which sets the region and enables UDP through the admin API. Build the binary with `scripts/build_meshtasticd.sh --env native` (Linux). `topology.md` covers wiring.

```python
from pathlib import Path
import time
from meshtastic_mcp.emulator import native_node

nodes = native_node.build_lab(Path(".pio/build/native/meshtasticd"), Path("/tmp/lab"), count=2)
for n in nodes:
    n.start()
time.sleep(10)
for n in nodes:
    n.configure()
```

Run the lab in one long-lived process; shell-backgrounded children are reaped between commands.

## App plane

```text
app(platform="android", action="boot")                              # starts an AVD
app(platform="android", action="install", apk="<path>.apk")         # grants every runtime permission
app(platform="android", action="launch", address="t10.0.2.2:4403")  # connects, no onboarding or trust dialog
app_view(platform="android", action="screen")                       # confirm the route
```

Then run a loop: `loop-inbound.md` with the tester at `node="tcp://127.0.0.1:4404"`, or any other loop. App addresses and deep links are in the `meshtastic-e2e` skill's bring-up section.

## Broadcast shows an error icon (not a delivery failure)

A broadcast the app sends in this lab shows an error icon although it was delivered. The sender counts a broadcast as confirmed when it hears a neighbor rebroadcast it. In a flat multicast mesh every node hears every other directly, so the flooding router suppresses the rebroadcast, no implicit ACK arrives, and the sender gives up with `err=5` (MAX_RETRANSMIT) and a NAK. More nodes in the same multicast domain do not change this, and `CLIENT_MUTE` nodes never rebroadcast at all. The DUT log shows:

```
[Router] Reliable send failed, returning a nak ... id=0x...
[Router] Alloc an err=5,to=0x...
[Router] Received a NAK ... stopping retransmissions
```

Handle it this way:
- Assert the outbound loop on wire truth: `wait_for(stream="packets", node="tcp://127.0.0.1:4404", where="portnum = 'TEXT_MESSAGE_APP' AND text LIKE '%TOKEN%'")`. The bubble's delivery state depends on topology.
- For app-visible delivery, send a directed message. The destination returns a routing ACK, which works in any topology. Warm up NodeInfo first (`harness.md` section 3), or the reply is `PKI_UNKNOWN_PUBKEY`; with keys exchanged it is `errorReason=NONE`.

## Pinning versions

- Firmware: `scripts/build_meshtasticd.sh --env native --ref <sha|tag|branch>` prints `meshtasticd-sha=<sha>`.
- Android app from source: `scripts/build_android_apk.sh --ref <sha|tag|branch>` builds a debug APK and prints `android-sha=<sha>`.

## Physical Android phone

Same device plane; the app plane targets the phone's adb serial. Enable USB debugging and trust the host (`adb devices` shows `device`, not `unauthorized`), then forward the port so the phone reaches the host node:

```bash
adb -s <serial> reverse tcp:4403 tcp:4403
```

```text
app(platform="android", action="install", apk="app.apk", serial=<serial>)
app(platform="android", action="launch", address="t127.0.0.1:4403", serial=<serial>)
app_view(platform="android", action="poll_for_text", token="Disconnect", serial=<serial>, timeout=30)
```

Every `app` and `app_view` Android action takes `serial`.

## CI

Run the mesh on a Linux runner, where multicast loopback works; macOS needs the native-macos build and framework-portduino multicast support. The `ci.yml` jobs `meshtasticd-native`, `device-mesh-e2e` (`scripts/ci_device_mesh_e2e.py`), `android-e2e` (`scripts/ci_android_app_loop.py`) and `apple-e2e` (`scripts/ci_apple_app_loop.py`, manual) take `firmware_ref`, `android_ref`, `android_apk_ref` and `apple_ref` inputs, and the resolved shas go to the job summary. Each prints `LOOP <name> <PASS|FAIL> token=... latency=<ms>`, the same verdict as the hardware loops.
