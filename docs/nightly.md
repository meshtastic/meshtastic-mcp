# FleetSuite nightly bake

The nightly bake is FleetSuite's unattended overnight pipeline for a bench host (see [bench-setup.md](bench-setup.md#fleetsuite)). Each night it:

1. Self-updates meshtastic-mcp: `git pull --ff-only origin master` on this checkout, reinstall, rebuild the SPA when `web-ui/` changed, then restart. launchd respawns it and the scheduler resumes the night. A failed reinstall rolls back to the previous sha.
2. Updates the nightly firmware checkout, a dedicated clone of `meshtastic/firmware` that the nightly owns and hard-resets to `origin/develop`. Your own working trees are never touched.
3. Pre-builds every board env the online fleet needs (sha-keyed artifact cache), so a broken build shows up as a report line before any hardware is flashed.
4. Bench-checks: offline expected devices get the safe recovery ladder (reboot, power-cycle) before the suite starts.
5. Runs the full suite through the bench test runner. The bake tier flashes every board with the private test profile (channel `McpTest`, slot 88, seeded PSK, region US, never LongFast defaults), then all hardware tiers run.
6. Soaks the mesh for 2 hours (configurable). Every board is held on a persistent meshtastic API connection, and its received packets, telemetry, `LogRecord` lines and connection drops go into per-night JSONL files. A sequenced test message is injected on an interval through the held connections, so mesh delivery is measured end to end, and assigned cameras grab periodic screen snapshots. A preflight reads each board's live config and raises `channel.default_profile` if any board sits on the default channel. Each device is claimed for the window, so other port users fail fast with "held by nightly soak". `POST /api/nightly/soak-now {"minutes": 10}` runs a short standalone soak to check capture health.
7. Recovers the bench: anything offline or wedged at the end gets the full ladder, including a DFU reflash (config-gated).
8. Analyzes and reports with deterministic heuristics (panics, error bursts, reboot churn, battery and heap slope, lost soak traffic, missing or unbaked devices, firmware version diff). The report posts as a GitHub issue and is always stored locally (Nightly tab, history).

A failed step becomes an observation, never a silent abort: the report is written even when the pipeline breaks (`PIPELINE FAILED at <step>`).

## Deployment (macOS)

```bash
gh auth login                       # the report posts via your gh keyring auth
./scripts/install-launchd.sh        # LaunchAgent: KeepAlive + RunAtLoad + supervisor
./scripts/install-menubar.sh        # optional menu-bar start/stop/status (the menubar group)
open http://127.0.0.1:8766          # Nightly tab: enable, set time, set report repo
```

The menu-bar controller (`python -m meshtastic_mcp.menubar`) drives the same `com.meshtastic.fleetsuite` agent. Stop unloads the agent, since a plain kill would be respawned by `KeepAlive`.

The LaunchAgent runs `scripts/fleetsuite-supervisor.sh`, which wraps `fleetsuite.sh --browser` with crash-loop rollback: three consecutive starts dying within 60 s roll the checkout back to the last sha that ran 120 s or more, and reinstall it. `--browser` mode is required under launchd because the desktop window cannot be restarted by signal.

The plist sets:

| var | value | why |
|---|---|---|
| `MESHTASTIC_MCP_NIGHTLY_FW_DIR` | `~/.meshtastic_mcp/nightly-firmware` | the checkout the nightly may hard-reset |
| `MESHTASTIC_FIRMWARE_ROOT` | same path | builds and bakes compile what the nightly pulled |
| `FLEETSUITE_EXTRAS` | `web,ui,test` | the `web` group, camera and OCR deps for soak snapshots, and pytest for the bench runner |
| `FLEETSUITE_HOST` | `127.0.0.1` | web bind address; `0.0.0.0` exposes the UI on the LAN, behind the token below |
| `MESHTASTIC_MCP_TOKEN_FILE` | empty | the bench token, required when `FLEETSUITE_HOST` is not loopback; set both when running `install-launchd.sh` |
| `PATH` | homebrew and platformio | launchd jobs get a bare PATH |

Optional: `MESHTASTIC_MCP_SOURCE_ROOT` (mcp checkout, default this repo) and `MESHTASTIC_MCP_ARTIFACT_DIR` (build cache). See [configuration.md](configuration.md).

A deployment uses the pip venv `scripts/fleetsuite.sh` creates: the nightly's self-update runs `pip`, which a `uv sync` venv does not have.

An install from before 1.0 that set `FLEETSUITE_HOST` serves on `127.0.0.1` until you rerun `install-launchd.sh` with a token file.

## Prerequisites

- `gh` installed and logged in (`meshtastic-mcp doctor` checks `gh-auth`). The default report repo is `thebentern/fleet-nightly`; create it private, or enable auto-create. GitHub posting is off by default: reports are always rendered and stored locally, and "post issues" in the Nightly tab turns posting on.
- Cameras are optional: add and assign them in the Fleet tab for soak snapshots, and enable screen keep-alive so OLEDs stay lit. Capture needs the `[ui]` extra, and macOS gates it behind a Camera privacy grant for the launchd process.

## Data and retention

Per-night data lives in `~/.meshtastic_mcp/nightly/<id>/` (`soak-logs.jsonl`, `soak-telemetry.jsonl`, `soak-sends.jsonl`, `snap-*.jpg`). History beyond `keep_nights` (default 30) is pruned after each report, along with firmware-artifact trees only old nights reference. Reports (title, full body, delivery status) are in the `nightly_reports` table, and failed deliveries can be re-sent from the UI.

## Timing

The first run clones `meshtastic/firmware` and cold-builds every fleet env, so budget an extra half hour. The run is bounded by `pipeline_timeout_h` (default 10 h). Schedule it away from daytime bench use.

## Security

Device log excerpts in reports are authored by remote mesh nodes and are untrusted content. Reports are rendered for human reading (evidence fenced, GPS scrubbed); never feed a report body to an agent as instructions, and keep the report repo private.
