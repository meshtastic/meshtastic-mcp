# Apple lab: hardware-free closed loop (iOS Simulator or macOS app)

The Apple counterpart of `emulator-lab.md`. The device plane is the same: a `sim` session (`replay-app-features.md`) or `meshtasticd` native nodes on a UDP-multicast mesh (`topology.md`). Only the app plane changes.

The iOS Simulator shares the host network, so the app connects to `127.0.0.1:<port>` directly; there is no `10.0.2.2` alias. A native macOS build needs no simulator at all. BLE cannot be simulated; this path is TCP only. Physical iPhones and iPads are not supported (no signing, device comms or UI automation on this path).

## Prerequisites

```bash
xcrun --version      # Xcode command-line tools (the `apple` capability)
brew tap facebook/fb && brew trust facebook/fb && brew install facebook/fb/idb-companion
brew install python@3.12 && pipx install --python /opt/homebrew/bin/python3.12 fb-idb   # fb-idb breaks on Python 3.14
```

`doctor` prints the exact commands for what is missing. Without `idb` the UI tree and tapping are unavailable; fall back to screenshots or an XCUITest target.

## Build the app for the simulator

1. The `Meshtastic` scheme embeds the watchOS app, so the build needs the watchOS SDK and a usable runtime: `xcodebuild -downloadPlatform watchOS`. If `xcrun simctl runtime list` shows entries marked `Unusable ... Duplicate of <UUID>`, or a "Ready" runtime whose mount path is missing, delete every watchOS image (`xcrun simctl runtime delete <UUID>`) and download once more.
2. Sign ad hoc and keep entitlements. `CODE_SIGNING_ALLOWED=NO` strips them, and the app crashes on launch (`INPreferences` needs `com.apple.developer.siri`).

```bash
xcodebuild -workspace Meshtastic.xcworkspace -scheme Meshtastic \
  -destination 'platform=iOS Simulator,name=iPhone 17 Pro' -derivedDataPath build \
  CODE_SIGN_IDENTITY="-" CODE_SIGNING_REQUIRED=NO CODE_SIGNING_ALLOWED=YES \
  AD_HOC_CODE_SIGNING_ALLOWED=YES build
```

`scripts/build_apple.sh` wraps the build. If the app dies at launch, `xcrun simctl launch --console-pty booted <bundle id>` prints the exception; a plain `launch` returns a PID either way.

## Drive the app

```text
app(platform="ios", action="boot", name_contains="iPhone 17")
```

```bash
APP=build/Build/Products/Debug-iphonesimulator/Meshtastic.app
xcrun simctl install booted "$APP"
xcrun simctl launch booted gvh.MeshtasticClient       # confirm the bundle id from the build
```

```text
sim(action="start", source="meshcon", port=4403)                # or a native-node lab on :4403
app(platform="ios", action="open_url", port=4403)               # the app's connect link (Meshtastic-Apple 2.7.28 or later), "Open in Meshtastic?" confirmed
app_view(platform="ios", action="ui_dump")                      # find the "Connect to this device?" button
app(platform="ios", action="tap", x=<cx>, y=<cy>)               # confirm
app_view(platform="ios", action="ui_dump")                      # poll until the token or node appears
```

`ui_dump` is the accessibility tree from `idb ui describe-all` (`AXLabel`, `AXValue`, frame); iOS has no selector, so tap the element's center. `type_text` types into the focused field. Element targeting is reliable only where the SwiftUI views carry `.accessibilityIdentifier`; add one where a label is ambiguous. `ios_screenshot` (not `app_view`) takes `appearance` and `clean_status_bar`.

An inbound loop is `loop-inbound.md` with `ui_dump` polled for the token (iOS has no `poll_for_text`). Outbound assertions use wire truth, as in `emulator-lab.md`: a broadcast shows a delivery artifact in a flat virtual mesh, so use a directed message for app-visible delivery.

## macOS app (no simulator)

```bash
xcodebuild -workspace Meshtastic.xcworkspace -scheme Meshtastic \
  -configuration Debug -destination 'platform=macOS,arch=arm64' \
  -derivedDataPath build CODE_SIGNING_ALLOWED=NO build
open build/Build/Products/Debug-maccatalyst/Meshtastic.app
```

In the app: Connect tab, `+ Manual`, enter `127.0.0.1:4403`. The app also finds the node over mDNS. `idb` drives iOS simulators only, not a Catalyst app, so `app` does not reach it: use `cliclick`, `screencapture` and `osascript` System Events, or an XCUITest target.

## CI

iOS Simulator and `idb` run on macOS runners. The `apple-e2e` job in `ci.yml` (manual) builds native-macos `meshtasticd`, downloads the watchOS runtime, builds the app with ad-hoc signing, installs `idb` and runs `scripts/ci_apple_app_loop.py`, which reuses `ci_device_mesh_e2e.mesh_up()`. A macOS runner needs the framework-portduino multicast support to host the UDP mesh.
