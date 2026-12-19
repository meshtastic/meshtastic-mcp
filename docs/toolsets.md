# Trimming the tool list

Every tool a client loads costs context. Environment variables, scoped HTTP bearer tokens, and optional HTTP query parameters shrink what the server advertises; a hidden tool is not listed and cannot be called. Server `instructions` are generated dynamically so they only mention visible tools.

| Control | Effect |
| --- | --- |
| `MESHTASTIC_MCP_TOOLSETS` | Comma-separated groups to expose. Unset or `all` (default) exposes every capability-active group for backwards compatibility. Set `core` for the compact 18-tool set. |
| `MESHTASTIC_MCP_READ_ONLY` | `1` hides every tool that is not read-only. |
| `MESHTASTIC_MCP_TOKENS` / `MESHTASTIC_MCP_TOKENS_FILE` | Per-token HTTP scopes (`read_only`, `toolset:<name>`, `toolset:all`) enforced on `tools/list`, `tools/call`, and `instructions`; see [serve.md](serve.md). |
| `?toolsets=...` / `?read_only=true` | Per-session HTTP query narrowing (can narrow within an explicit `MESHTASTIC_MCP_TOOLSETS` subset and token scope ceiling, never widen past them or disable `read_only`). |
| `MESHTASTIC_MCP_MAX_RESPONSE_BYTES` | Payload cap in UTF-8 bytes for non-self-limiting tools (default `24000`, `0` disables). Exempts `list_nodes`, `list_sdk_nodes`, `query_logs`, `query_packets`, `query_events`, `query_telemetry`, and `capture_screen_camera`. |

| Group | Tools |
| --- | --- |
| `core` | The compact 18-tool portable device set: `check_environment`, `list_devices`, `get_device_info`, `list_nodes`, `get_config`, `set_config`, `save_config_snapshot`, `diff_config`, `send_text`, `control_device_power`, `query_logs`, `query_packets`, `query_events`, `query_telemetry`, `get_recorder_status`, `mark_recorder_event`, `manage_recorder`, `export_recorder`. |
| `display` | On-device screen mirror and InputBroker driving: `capture_device_display`, `start_display_drive`, `poll_display_drive`, `send_input_event`. |
| `firmware` | Build, flash, boards, userPrefs, and NodeDB fixtures (`list_boards`, `get_board`, `build_firmware`, `flash_firmware`, `poll_firmware_job`, `clean_firmware`, `get_userprefs`, `set_userprefs`, `reset_userprefs`, `apply_testing_userprefs`, `push_fake_nodedb`). Registered only with `MESHTASTIC_FIRMWARE_ROOT`. |
| `hardware` | USB power (`list_usb_hubs`, `control_usb_power`), chip/bootloader inspection and flashing (`inspect_chip`, `trigger_bootloader`, `backup_nrf52_firmware`, `flash_hardware_image`, `erase_hardware_flash`, `run_vendor_tool`), serial monitor sessions (`open_serial_session`, `read_serial_session`, `close_serial_session`), frame injection (`inject_radio_frame`), and webcam capture (`capture_screen_camera`). |
| `android` | Android emulator/device driving (`dump_android_ui`, `capture_android_screenshot`, `interact_android_ui`, `find_android_text`, `read_android_logcat`, `clear_android_logcat`, `search_android_docs`, `fetch_android_doc`, `render_compose_preview`, `lookup_android_version`) and ATAK fleet (`start_atak_fleet`, `get_atak_fleet_status`, `stop_atak_fleet`, `drive_atak_route` with `stop=True` to halt, `share_atak_item`). |
| `apple` | iOS Simulator driving (`list_ios_simulators`, `boot_ios_simulator`, `capture_ios_screenshot`, `open_ios_url`, `dump_ios_ui`, `interact_ios_ui`) and cross-platform `start_screenshot_set` / `poll_screenshot_set`. |
| `discord` | Read-only community Discord (`list_discord_channels`, `search_discord_messages`, `read_discord_messages` with `mode="channel"|"thread"|"pins"|"context"`, `list_discord_forum_posts`, `find_discord_members`). |
| `replay` | Simulated TCP Meshtastic radio (`start_replay`, `get_replay_status`, `inject_replay_packet`, `stop_replay`) and CoT relay (`start_cot_relay`, `get_cot_relay_status`, `stop_cot_relay`). |
| `rf` | RTL-SDR oracle (`scan_rf_spectrum`, `confirm_rf_tx`), RF power meter (`get_power_meter_status`, `measure_tx_power`, `run_pa_sweep`), BLE sniffer (`get_ble_sniffer_status`, `start_ble_sniff`, `stop_ble_sniff`), and vanity keys (`preview_vanity_identity`, `start_vanity_grind`, `stop_vanity_grind`, `apply_vanity_identity`). |
| `local-model` | Local-model offload and backend control (`get_local_model_status`, `manage_local_model`, `summarize_recorder_window`, `triage_recorder_window`, `inspect_image_locally`). |
| `sdk` | Experimental Kotlin SDK CLI bridge (`get_sdk_status`, `get_sdk_device_info`, `list_sdk_nodes`, `send_sdk_text`). |

`core` holds only the 18 portable tools needed for everyday device inspection, configuration, messaging, and recorder queries. A unit test pins `core` to an allowlist, so every new tool must be assigned to a group. `start_screenshot_set` / `poll_screenshot_set` register with either the `android` or `apple` capability and live in `apple`. An unknown group name in `MESHTASTIC_MCP_TOOLSETS` stops the server at startup and lists valid names.

```bash
# Compact 18-tool core set (~2.6k tokens):
claude mcp add meshtastic -e MESHTASTIC_MCP_TOOLSETS=core -- meshtastic-mcp

# Core + firmware + hardware for flashing and recovery:
claude mcp add meshtastic -e MESHTASTIC_MCP_TOOLSETS=core,firmware,hardware -- meshtastic-mcp

# Read-only monitoring session:
claude mcp add meshtastic -e MESHTASTIC_MCP_TOOLSETS=core -e MESHTASTIC_MCP_READ_ONLY=1 -- meshtastic-mcp
```

## Migration from legacy tool names

Tools were consolidated and renamed to plain `verb_noun` names (147 → 102 tools across all capabilities). Common mappings:

| Legacy tool(s) | New tool |
| --- | --- |
| `doctor` | `check_environment` |
| `device_info` | `get_device_info` |
| `set_owner`, `set_channel_url`, `set_debug_log_api` | `set_config` (`owner.long_name`, `owner.short_name`, `channel.url`, `security.debug_log_api_enabled`) |
| `get_channel_url` | `get_config(section="channel_url")` |
| `config_snapshot` | `save_config_snapshot` |
| `config_diff`, `config_snapshots_list` | `diff_config` (omit `name_a` to list snapshots) |
| `reboot`, `shutdown`, `factory_reset` | `control_device_power(action=...)` |
| `logs_window`, `packets_window`, `events_window`, `telemetry_timeline` | `query_logs`, `query_packets`, `query_events`, `query_telemetry` |
| `triage_bundle` | `query_events` / `query_logs` / `query_packets` (or `triage_recorder_window` in `local-model`) |
| `recorder_status`, `mark_event`, `recorder_pause`/`recorder_resume`, `recorder_export` | `get_recorder_status`, `mark_recorder_event`, `manage_recorder`, `export_recorder` |
| `capture_display`, `drive_display_start`, `drive_display_poll` | `capture_device_display`, `start_display_drive`, `poll_display_drive` |
| `inject_frame` | `inject_radio_frame` |
| `build`, `build_start`, `build_poll` | `build_firmware(background=...)`, `poll_firmware_job(kind="build", ...)` |
| `pio_flash`, `erase_and_flash`, `update_flash`, `flash_start`, `flash_poll` | `flash_firmware(mode=..., background=...)`, `poll_firmware_job(kind="flash", ...)` |
| `clean` | `clean_firmware` |
| `userprefs_get`/`userprefs_manifest`, `userprefs_set`, `userprefs_reset`, `userprefs_testing_profile` | `get_userprefs(include_manifest=...)`, `set_userprefs`, `reset_userprefs`, `apply_testing_userprefs` |
| `uhubctl_list`, `uhubctl_power`/`uhubctl_cycle` | `list_usb_hubs`, `control_usb_power(action=...)` |
| `touch_1200bps`, `nrf52_enter_uf2` | `trigger_bootloader(mode=...)` |
| `esptool_chip_info`, `picotool_info`, `nrf52_bootloader_info` | `inspect_chip(backend=...)` |
| `nrf52_backup_firmware` | `backup_nrf52_firmware` |
| `nrf52_flash_uf2`, `nrfutil_dfu`, `picotool_load` | `flash_hardware_image(backend=...)` |
| `esptool_erase_flash`, `nrf52_factory_erase` | `erase_hardware_flash(backend=...)` |
| `esptool_raw`, `nrfutil_raw`, `picotool_raw` | `run_vendor_tool(tool=...)` |
| `serial_open`, `serial_read`/`serial_list`, `serial_close` | `open_serial_session`, `read_serial_session`, `close_serial_session` |
| `capture_screen` | `capture_screen_camera` |
| `replay_start`, `replay_status`/`replay_fuzz_presets`, `replay_inject*`, `replay_stop` | `start_replay`, `get_replay_status`, `inject_replay_packet`, `stop_replay` |
| `cot_relay_start`, `cot_relay_status`, `cot_relay_stop` | `start_cot_relay`, `get_cot_relay_status`, `stop_cot_relay` |
| `rf_scan`, `rf_confirm_tx`, `pa_meter_status`, `pa_measure`, `pa_sweep` | `scan_rf_spectrum`, `confirm_rf_tx`, `get_power_meter_status`, `measure_tx_power`, `run_pa_sweep` |
| `ble_sniff_status`/`ble_sniff_poll`, `ble_sniff_start`, `ble_sniff_stop` | `get_ble_sniffer_status`, `start_ble_sniff`, `stop_ble_sniff` |
| `vanity_preview`/`vanity_grind_poll`, `vanity_grind_start`, `vanity_grind_stop`, `vanity_apply` | `preview_vanity_identity`, `start_vanity_grind`, `stop_vanity_grind`, `apply_vanity_identity` |
| `ios_*`, `screenshot_set_*` | `list_ios_simulators`, `boot_ios_simulator`, `capture_ios_screenshot`, `open_ios_url`, `dump_ios_ui`, `interact_ios_ui`, `start_screenshot_set`, `poll_screenshot_set` |
| `android_*`, `atak_*` | `dump_android_ui`, `capture_android_screenshot`, `interact_android_ui`, `find_android_text`, `read_android_logcat`, `clear_android_logcat`, `search_android_docs`, `fetch_android_doc`, `render_compose_preview`, `lookup_android_version`, `start_atak_fleet`, `get_atak_fleet_status`, `stop_atak_fleet`, `drive_atak_route` (`stop=True` to stop), `share_atak_item` |
| `discord_*` | `list_discord_channels`, `search_discord_messages`, `read_discord_messages` (`mode="channel"|"thread"|"pins"|"context"`), `list_discord_forum_posts`, `find_discord_members` |
| `local_model_*`, `summarize_window`, `triage_window`, `vision_oracle` | `get_local_model_status`, `manage_local_model`, `summarize_recorder_window`, `triage_recorder_window`, `inspect_image_locally` |
| `sdk_*` | `get_sdk_status`, `get_sdk_device_info`, `list_sdk_nodes`, `send_sdk_text` |
