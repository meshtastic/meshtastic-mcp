# Tests

The suite is organized around operator concerns, not unit versus hardware. `unit/` needs nothing; every other tier drives real radios and skips itself when its hardware or prerequisite is missing.

## Tiers

| Dir | Needs | Question it answers |
| --- | --- | --- |
| `unit/` | nothing | Do the parsing, filtering and tool primitives work? |
| `provisioning/` | 1 device, per-test bake | Did the pre-bake recipe stick, and does it survive a factory reset? |
| `admin/` | 1 device, shared bake | Do owner, channel URL and config writes round-trip? |
| `mesh/` | 2 devices, shared bake | Do the devices form a mesh, send, receive and ACK? |
| `telemetry/` | 2 devices, shared bake | Is telemetry reporting, and is the position broadcast correct? |
| `monitor/` | 1 device, shared bake | Is the boot log clean of panics? |
| `fleet/` | varies | Are CI runs isolated from each other, and are reflashes idempotent? |
| `recovery/` | a device on a PPPS hub with `uhubctl` | Does power-cycle recovery work? |
| `ui/` | a screen-bearing node, camera and the `[ui]` extra | Does the on-device UI respond to input and render the expected screens? |
| `atak/` | an Android emulator and `MESHTASTIC_MCP_ATAK_APK` | Does a provisioned ATAK node reach the CoT relay? |

Tests marked `firmware` need `MESHTASTIC_FIRMWARE_ROOT`, and `meshtasticd` tests need `MESHTASTIC_MESHTASTICD_BIN`. Both auto-skip without it. `timing` tests assert on wall-clock rates; deselect them on a loaded runner with `-m 'not timing'`.

## Running

```bash
uv sync --extra test --extra dev

uv run --extra test python -m pytest tests/unit -v      # no hardware
uv run --extra test python -m pytest tests/ --html=report.html   # hub attached: bakes on first run
uv run --extra test python -m pytest tests/ --assume-baked       # dev loop, skip the bake
uv run --extra test python -m pytest tests/ --force-bake         # new firmware or seed
```

`./run-tests.sh` detects the attached radios, exports the matching `MESHTASTIC_MCP_ENV_*` variables and runs pytest; extra arguments pass through. With no supported device it runs the unit tier only. `pytest --junitxml=junit.xml` writes CI XML.

## Flags

- `--force-bake`: reflash both roles at session start even if the current state matches the session profile.
- `--assume-baked`: skip `test_00_bake.py`. Use when the devices are already baked.
- `--hub-profile=<yaml>`: a bench configuration for non-default hardware; see [docs/bench-setup.md](../docs/bench-setup.md) and [`example.yaml`](../example.yaml). A profile is a complete bench configuration on its own; every variable below is an optional override.
- `--no-teardown-rebake`: skip the session-end rebake that `provisioning/` and `fleet/` perform.

## Environment variables

Everything here except `MESHTASTIC_FIRMWARE_ROOT` and `MESHTASTIC_MCP_SEED` has a YAML equivalent in the hub profile. When a key is set in both places, the environment variable wins.

- `MESHTASTIC_FIRMWARE_ROOT`: the firmware checkout. Required for the bake and the `firmware` tests.
- `MESHTASTIC_MCP_ENV_<ROLE>`: the PlatformIO env for a bench role (`T_ECHO`, `HELTEC_T114`, `ESP32S3`, `RAK4631`). Defaults come from `BENCH_ROLES` in `tests/_bench.py`. YAML: `env:` under the role.
- `MESHTASTIC_MCP_SEED`: the session PSK seed (default `pytest-<unix-ts>`). Set it to reproduce a failing run.
- `MESHTASTIC_MCP_REGION`, `MESHTASTIC_MCP_CHANNEL_NAME`, `MESHTASTIC_MCP_CHANNEL_NUM`, `MESHTASTIC_MCP_MODEM_PRESET`: the session profile's region (default `US`), primary channel name (`McpTest`), slot (`88`) and modem preset (`LONG_FAST`). `baked_mesh` only verifies a device against this profile and never reflashes on its own, so pointing these at a device's real values lets it pass without touching the device. YAML: the `session:` block; see [docs/bench-setup.md](../docs/bench-setup.md#already-configured-device-skip-the-reflash-entirely).
- `MESHTASTIC_MCP_NO_BENCH_WAKE`: skip the `uhubctl` wake of empty pinned hub slots at session start.
- `MESHTASTIC_MCP_ATAK_APK`: the ATAK APK for the `atak` tier.

## Fixtures

All defined in `conftest.py`:

- `hub_devices`: `{role: port}` for the bench roles present. Skips the test when a required role is absent.
- `test_profile`: the session's USERPREFS dict. `no_region_profile` is the variant without `USERPREFS_CONFIG_LORA_REGION`.
- `baked_mesh`: verifies both devices carry the session profile. It does not reflash; `test_00_bake.py` does.
- `baked_single`: one verified device; parametrize `request.param` to pick the role.
- `serial_capture`: `cap = serial_capture("esp32s3")` captures the serial log into a per-test buffer and attaches it to the HTML report on failure.
- `wait_until`: exponential-backoff polling; `wait_until(lambda: predicate(), timeout=60)` replaces `time.sleep()`.

## Reports

`--html=report.html` writes a self-contained report with per-test results and timings, plus on failure the serial capture and the `device_info` and lora config of every role on the hub. It also records the session seed and start time. At session end the run writes `tests/tool_coverage.json`, which shows which of the server's tools the run exercised.

## Adding a test

1. Pick the tier by operator concern, not technical surface: "does the owner name persist" is `admin/`, not `unit/`.
2. Depend on `baked_mesh` for two devices or `baked_single` for one. A test that mutates hardware state goes in `provisioning/` or `fleet/` and re-bakes the session profile in a `try/finally`.
3. Use `wait_until` for anything on LoRa timing, and `serial_capture` to observe firmware logs.
4. Add `@pytest.mark.timeout(N)`: mesh tests hit LoRa-airtime waits, and the default has no timeout.

## Troubleshooting

- **All hardware tests skip:** the hub was not detected. Check `meshtastic-mcp devices` and `pytest tests/ --collect-only`.
- **`baked_mesh` fails with "devices not baked":** run `pytest tests/test_00_bake.py`, or pass `--force-bake`.
- **Mesh formation times out:** the devices are on different session profiles; `--force-bake` puts both on the current seed.
- **A provisioning test left a device in a bad state:** run `pytest tests/test_00_bake.py --force-bake`.
