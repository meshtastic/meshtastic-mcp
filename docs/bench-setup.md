# Setting up a hardware test bench

The hardware test tiers and FleetSuite drive real boards on a USB hub. This page takes you from boards in a drawer to a green bench run on your own hardware; the reference bench's exact boards are not required. How sessions share a running bench is in [bench.md](bench.md).

## What you need

- 1 to 4 Meshtastic dev boards, any mix; two minimum for the mesh tiers.
- A USB hub with per-port power switching (PPPS) for power-cycle recovery and the `recovery/` tier; `uhubctl` shows whether yours has it. Without one, everything else still runs.
- A firmware checkout for the bake and flash tiers, with `MESHTASTIC_FIRMWARE_ROOT` pointing at it.
- This repo cloned, since the suite lives in `tests/` and not in the wheel: `uv sync --extra test --group web`, then `source .venv/bin/activate`.

## 1. See what is connected

```bash
meshtastic-mcp devices          # ports, VIDs, likely_meshtastic
uhubctl                         # hub topology and PPPS support
```

FleetSuite (below) goes further: it enriches each board with its exact `hw_model`, firmware and PlatformIO env, and shows the hub slot it hangs off. Those are the values the profile needs.

## 2. Write a hub profile

A hub profile maps bench roles to physical boards. Tests parametrize over roles, and a role missing from your profile skips its tests.

```yaml
# my-bench.yaml
rak4631:
  vid: 0x239a            # USB VID (fallback matcher)
  location: "1-2.3.1"    # sysfs USB location, pins the exact hub slot
  env: rak4631           # PlatformIO env to bake and flash for this board
esp32s3:
  vid: 0x10c4
  alt_vids: [0x303a]     # accept native-USB S3s too
  location: "1-2.3.3"
  env: heltec-v3
```

- `location` disambiguates same-VID boards (three nRF52 boards all enumerate as `0x239a`) and makes recovery power-cycle the right slot. Get it from FleetSuite's device card or `ls /sys/bus/usb/devices/`.
- `env` must match the board's real hardware, because the bake flashes it. Take it from FleetSuite's enriched `env`, which is resolved from the board's own `hw_model`.
- Role names are free-form. Reusing the reference names (`rak4631`, `esp32s3`, `t_echo`, `heltec_t114`) keeps you aligned with the reference parametrization.

### Already-configured device? Skip the reflash entirely

`baked_mesh`, the fixture behind every hardware test, only verifies a device's live region and channel against the test-mesh profile (`US`, channel `McpTest`, slot 88). It never reflashes on its own. To test a board configured some other way without reflashing it, describe what is on it in a top-level `session:` block:

```yaml
session:
  region: EU_868        # inspect(node=<port>, what=["config"]) shows the region
  channel_name: FAB26   # inspect(node=<port>, what=["channels"])
  channel_num: 0

esp32s3:
  vid: 0x303a
```

Then `pytest tests/ --hub-profile=my-bench.yaml --assume-baked` runs against the device as it is. Each `session:` key can also be set by an env var such as `MESHTASTIC_MCP_REGION`, which wins when both are set. `example.yaml` at the repo root documents every option.

## 3. Run it

```bash
export MESHTASTIC_FIRMWARE_ROOT=~/meshtastic/firmware

pytest tests/ --hub-profile=my-bench.yaml --html=report.html   # first run bakes (flashes); slow
pytest tests/ --hub-profile=my-bench.yaml --assume-baked       # skip the bake once provisioned

./scripts/fleetsuite.sh --browser   # FleetSuite, Tests tab
uv run --extra test python -m meshtastic_mcp.cli.test_tui
```

`run-tests.sh` needs no profile. It handshakes each board to resolve its `hw_model` and env, which is safe on any bench, but only a profile's hub-slot pinning enables per-slot power-cycle recovery.

## Safety

- The bake reflashes your boards with the session's test firmware and wipes their config. Do not point the harness at a radio you care about.
- Anything that flashes resolves the env from the board's actual `hw_model` when it can. If the harness reports a role as `[unverified]`, confirm the board before trusting a flash.
- The mesh tiers transmit on air with region `US` by default. Set your own region in the profile if you are elsewhere.

## Troubleshooting

- **Role not detected**: check `meshtastic-mcp devices` shows the port. A same-VID board may have been taken by an earlier role, so pin `location`.
- **Port stuck or EIO**: FleetSuite's per-device Unwedge frees it, waiting out holders and power-cycling the slot if the hub supports PPPS. Without FleetSuite, `uhubctl_cycle` on the hub port, or replug.
- **Missing dependency**: `meshtastic-mcp doctor` lists each one with its install command.

## FleetSuite

FleetSuite is a local web UI for a multi-board bench: a live device registry (discovery plus firmware, hardware model and region enrichment), a build queue with flashing, an escalating recovery ladder (reboot, USB power-cycle, bootloader, reflash), per-device camera streams for screen assertions, the tiered test runner, serial monitors and optional Datadog log and metric shipping. Its unattended overnight pipeline is in [nightly.md](nightly.md).

```bash
./scripts/fleetsuite.sh              # desktop window at http://127.0.0.1:8766
./scripts/fleetsuite.sh --browser    # serve only, headless or to open yourself
```

It runs from a checkout and is not in the published package; the script bootstraps the venv, the npm packages and the SPA build. It binds to `127.0.0.1` by default, where any user of the host can drive it, and its destructive actions (reflash, factory reset) ask for confirmation. `FLEETSUITE_HOST=0.0.0.0` with `MESHTASTIC_MCP_TOKEN_FILE` set opens it to the LAN: a browser asks for a password, which is the bench token, and any user name works. Without a token it refuses to start there. The token crosses the network unencrypted, as it does with `serve`. A page from another site can never drive it. While it runs, FleetSuite owns the bench's serial ports through its monitors and enrichment; pause it or use its own controls rather than pointing a second tool at the same ports. Its test runner suspends the monitors for the length of a run. `./scripts/web-dev.sh` runs the backend with the Vite dev server. Set `MESHTASTIC_FIRMWARE_ROOT` to enable builds, reflash recovery and exact env resolution; without it FleetSuite still discovers, enriches and drives devices.

## The hardware test suite

`tests/` is a tiered pytest suite (`unit`, `mesh`, `telemetry`, `monitor`, `recovery`, `ui`, `fleet`, `admin`, `provisioning`). `unit` runs with no hardware. The hardware tiers target a USB hub with per-board roles keyed by hub slot; see `tests/_bench.py` and [tests/README.md](../tests/README.md).
