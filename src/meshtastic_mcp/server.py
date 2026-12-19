# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""The MCP server: wires tools, scoping transforms, annotations, schema compaction, and guards."""

from __future__ import annotations

import logging
import os
import time as time
from collections.abc import Sequence

from fastmcp import Context as Context
from fastmcp import FastMCP as FastMCP
from fastmcp.exceptions import ToolError as ToolError
from fastmcp.server.transforms import GetToolNext, Transform
from fastmcp.tools import Tool
from fastmcp.utilities.versions import VersionSpec
from mcp.types import ToolAnnotations

from . import admin as admin
from . import ble_sniffer as ble_sniffer
from . import boards as boards
from . import capabilities, info, response_guard, schema_compaction, toolsets
from . import config as config
from . import connection as connection
from . import devices as devices
from . import doctor as doctor_mod
from . import fixtures as fixtures
from . import flash as flash
from . import hw_tools as hw_tools
from . import jobs as jobs
from . import log_query as log_query
from . import nrf52_bootloader as nrf52_bootloader
from . import registry as registry
from . import rf_oracle as rf_oracle
from . import serial_session as serial_session
from . import vanity as vanity
from .recorder import get_recorder
from .replay import ReplayParams as ReplayParams
from .tools._app import CAPS, app
from .tools._app import _pkg_version as _pkg_version
from .tools._app import android_tool as android_tool
from .tools._app import app_plane_tool as app_plane_tool
from .tools._app import apple_tool as apple_tool
from .tools._app import ble_sniffer_tool as ble_sniffer_tool
from .tools._app import discord_tool as discord_tool
from .tools._app import firmware_tool as firmware_tool
from .tools._app import local_serve_tool as local_serve_tool
from .tools._app import local_tool as local_tool
from .tools._app import sdk_tool as sdk_tool
from .tools._app import sdr_tool as sdr_tool
from .tools._app import tasks_mod as tasks_mod
from .tools._app import vanity_tool as vanity_tool
from .tools._shared import _capture_dir as _capture_dir
from .tools._shared import _confirmed_hw_call as _confirmed_hw_call
from .tools._shared import _off_loop as _off_loop
from .tools._shared import _output_tail as _output_tail
from .tools._shared import _raise_if_failed as _raise_if_failed
from .tools._shared import _run_job as _run_job
from .tools._shared import _to_markdown_table as _to_markdown_table
from .tools._shared import confirm_mod as confirm_mod

# Re-export core & optional tools for direct module access / tests.
from .tools.android import _ANDROID_SCREENSHOT_DIR as _ANDROID_SCREENSHOT_DIR
from .tools.android import _ATAK_DRIVES as _ATAK_DRIVES
from .tools.android import _ATAK_FLEET as _ATAK_FLEET
from .tools.android import _ATAK_LOCK as _ATAK_LOCK
from .tools.android import _ATAK_UP as _ATAK_UP
from .tools.android import _atak_teardown as _atak_teardown
from .tools.android import capture_android_screenshot as capture_android_screenshot
from .tools.android import clear_android_logcat as clear_android_logcat
from .tools.android import drive_atak_route as drive_atak_route
from .tools.android import dump_android_ui as dump_android_ui
from .tools.android import fetch_android_doc as fetch_android_doc
from .tools.android import find_android_text as find_android_text
from .tools.android import get_atak_fleet_status as get_atak_fleet_status
from .tools.android import interact_android_ui as interact_android_ui
from .tools.android import lookup_android_version as lookup_android_version
from .tools.android import read_android_logcat as read_android_logcat
from .tools.android import render_compose_preview as render_compose_preview
from .tools.android import search_android_docs as search_android_docs
from .tools.android import share_atak_item as share_atak_item
from .tools.android import start_atak_fleet as start_atak_fleet
from .tools.android import stop_atak_fleet as stop_atak_fleet
from .tools.apple import _IOS_SCREENSHOT_DIR as _IOS_SCREENSHOT_DIR
from .tools.apple import boot_ios_simulator as boot_ios_simulator
from .tools.apple import capture_ios_screenshot as capture_ios_screenshot
from .tools.apple import dump_ios_ui as dump_ios_ui
from .tools.apple import interact_ios_ui as interact_ios_ui
from .tools.apple import list_ios_simulators as list_ios_simulators
from .tools.apple import open_ios_url as open_ios_url
from .tools.apple import poll_screenshot_set as poll_screenshot_set
from .tools.apple import start_screenshot_set as start_screenshot_set
from .tools.core import _confirm_tx as _confirm_tx
from .tools.core import check_environment as check_environment
from .tools.core import control_device_power as control_device_power
from .tools.core import diff_config as diff_config
from .tools.core import export_recorder as export_recorder
from .tools.core import get_config as get_config
from .tools.core import get_device_info as get_device_info
from .tools.core import get_recorder_status as get_recorder_status
from .tools.core import list_devices as list_devices
from .tools.core import list_nodes as list_nodes
from .tools.core import manage_recorder as manage_recorder
from .tools.core import mark_recorder_event as mark_recorder_event
from .tools.core import query_events as query_events
from .tools.core import query_logs as query_logs
from .tools.core import query_packets as query_packets
from .tools.core import query_telemetry as query_telemetry
from .tools.core import save_config_snapshot as save_config_snapshot
from .tools.core import send_text as send_text
from .tools.core import set_config as set_config
from .tools.discord import _DISCORD_CLIENT as _DISCORD_CLIENT
from .tools.discord import _discord as _discord
from .tools.discord import find_discord_members as find_discord_members
from .tools.discord import list_discord_channels as list_discord_channels
from .tools.discord import list_discord_forum_posts as list_discord_forum_posts
from .tools.discord import read_discord_messages as read_discord_messages
from .tools.discord import search_discord_messages as search_discord_messages
from .tools.display import _DISPLAY_CAPTURE_DIR as _DISPLAY_CAPTURE_DIR
from .tools.display import _capture_target as _capture_target
from .tools.display import capture_device_display as capture_device_display
from .tools.display import poll_display_drive as poll_display_drive
from .tools.display import send_input_event as send_input_event
from .tools.display import start_display_drive as start_display_drive
from .tools.firmware import apply_testing_userprefs as apply_testing_userprefs
from .tools.firmware import build_firmware as build_firmware
from .tools.firmware import clean_firmware as clean_firmware
from .tools.firmware import flash_firmware as flash_firmware
from .tools.firmware import get_board as get_board
from .tools.firmware import get_userprefs as get_userprefs
from .tools.firmware import list_boards as list_boards
from .tools.firmware import poll_firmware_job as poll_firmware_job
from .tools.firmware import push_fake_nodedb as push_fake_nodedb
from .tools.firmware import reset_userprefs as reset_userprefs
from .tools.firmware import set_userprefs as set_userprefs
from .tools.hardware import _BY_ID_SERIAL as _BY_ID_SERIAL
from .tools.hardware import _SD_APP_START as _SD_APP_START
from .tools.hardware import _check_softdevice as _check_softdevice
from .tools.hardware import _resolve_uhubctl_target as _resolve_uhubctl_target
from .tools.hardware import _uf2_drive as _uf2_drive
from .tools.hardware import _uf2_result as _uf2_result
from .tools.hardware import _wait_for_uf2_drive as _wait_for_uf2_drive
from .tools.hardware import backup_nrf52_firmware as backup_nrf52_firmware
from .tools.hardware import capture_screen_camera as capture_screen_camera
from .tools.hardware import close_serial_session as close_serial_session
from .tools.hardware import control_usb_power as control_usb_power
from .tools.hardware import erase_hardware_flash as erase_hardware_flash
from .tools.hardware import flash_hardware_image as flash_hardware_image
from .tools.hardware import inspect_chip as inspect_chip
from .tools.hardware import list_usb_hubs as list_usb_hubs
from .tools.hardware import open_serial_session as open_serial_session
from .tools.hardware import read_serial_session as read_serial_session
from .tools.hardware import run_vendor_tool as run_vendor_tool
from .tools.hardware import trigger_bootloader as trigger_bootloader
from .tools.local_model import get_local_model_status as get_local_model_status
from .tools.local_model import inspect_image_locally as inspect_image_locally
from .tools.local_model import manage_local_model as manage_local_model
from .tools.local_model import summarize_recorder_window as summarize_recorder_window
from .tools.local_model import triage_recorder_window as triage_recorder_window
from .tools.replay import _COT_LOCK as _COT_LOCK
from .tools.replay import _COT_RELAY as _COT_RELAY
from .tools.replay import _cot_data_dir as _cot_data_dir
from .tools.replay import _load_replay_capture as _load_replay_capture
from .tools.replay import _parse_iso_epoch as _parse_iso_epoch
from .tools.replay import _safe_session_name as _safe_session_name
from .tools.replay import get_cot_relay_status as get_cot_relay_status
from .tools.replay import get_replay_status as get_replay_status
from .tools.replay import inject_radio_frame as inject_radio_frame
from .tools.replay import inject_replay_packet as inject_replay_packet
from .tools.replay import start_cot_relay as start_cot_relay
from .tools.replay import start_replay as start_replay
from .tools.replay import stop_cot_relay as stop_cot_relay
from .tools.replay import stop_replay as stop_replay
from .tools.rf import apply_vanity_identity as apply_vanity_identity
from .tools.rf import confirm_rf_tx as confirm_rf_tx
from .tools.rf import get_ble_sniffer_status as get_ble_sniffer_status
from .tools.rf import get_power_meter_status as get_power_meter_status
from .tools.rf import measure_tx_power as measure_tx_power
from .tools.rf import preview_vanity_identity as preview_vanity_identity
from .tools.rf import run_pa_sweep as run_pa_sweep
from .tools.rf import scan_rf_spectrum as scan_rf_spectrum
from .tools.rf import start_ble_sniff as start_ble_sniff
from .tools.rf import start_vanity_grind as start_vanity_grind
from .tools.rf import stop_ble_sniff as stop_ble_sniff
from .tools.rf import stop_vanity_grind as stop_vanity_grind
from .tools.sdk import get_sdk_device_info as get_sdk_device_info
from .tools.sdk import get_sdk_status as get_sdk_status
from .tools.sdk import list_sdk_nodes as list_sdk_nodes
from .tools.sdk import send_sdk_text as send_sdk_text

log = logging.getLogger(__name__)


def _start_recorder() -> None:
    try:
        get_recorder().start()
    except Exception as exc:
        log.warning("Failed to start persistent recorder: %s", exc)


_start_recorder()

# Capability-gated tool rosters (used for startup logging & tests).
_ANDROID_TOOLS = tuple(sorted(toolsets._GROUPS["android"]))
_APPLE_TOOLS = (
    "boot_ios_simulator",
    "capture_ios_screenshot",
    "dump_ios_ui",
    "interact_ios_ui",
    "list_ios_simulators",
    "open_ios_url",
)
_SDR_TOOLS = ("scan_rf_spectrum", "confirm_rf_tx")
_BLE_SNIFFER_TOOLS = ("start_ble_sniff", "stop_ble_sniff")
_VANITY_TOOLS = ("start_vanity_grind", "stop_vanity_grind")
_FIRMWARE_TOOLS = tuple(sorted(toolsets._GROUPS["firmware"]))


def _log_capabilities() -> None:
    try:
        log.info("meshtastic-mcp capabilities active: %s", CAPS.summary())
    except Exception as exc:
        log.warning("capability detection failed: %s", exc)


_log_capabilities()

# ---------- MCP tool annotations (strict read/write/destructive split) -----
# Every tool MUST belong to exactly one of:
#   - _READ_ONLY: pure observation; safe for clients to auto-approve
#   - _NON_DESTRUCTIVE_WRITES: reversible / additive / routine writes
#   - _DESTRUCTIVE: deletes, wipes, overwrites, flashes, resets, power cuts, irreversible identity

_READ_ONLY: set[str] = {
    # core
    "check_environment",
    "list_devices",
    "get_device_info",
    "list_nodes",
    "get_config",
    "diff_config",
    "query_logs",
    "query_packets",
    "query_events",
    "query_telemetry",
    "get_recorder_status",
    # display
    "poll_display_drive",
    # hardware
    "list_usb_hubs",
    "inspect_chip",
    "read_serial_session",
    "capture_screen_camera",
    # replay
    "get_replay_status",
    "get_cot_relay_status",
    # firmware
    "list_boards",
    "get_board",
    "poll_firmware_job",
    "get_userprefs",
    # rf
    "scan_rf_spectrum",
    "get_power_meter_status",
    "get_ble_sniffer_status",
    "preview_vanity_identity",
    # apple
    "list_ios_simulators",
    "dump_ios_ui",
    "poll_screenshot_set",
    # android
    "search_android_docs",
    "fetch_android_doc",
    "lookup_android_version",
    "render_compose_preview",
    "dump_android_ui",
    "find_android_text",
    "read_android_logcat",
    "get_atak_fleet_status",
    # discord
    "list_discord_channels",
    "search_discord_messages",
    "read_discord_messages",
    "list_discord_forum_posts",
    "find_discord_members",
    # local-model
    "get_local_model_status",
    "summarize_recorder_window",
    "triage_recorder_window",
    "inspect_image_locally",
    # sdk
    "get_sdk_status",
    "get_sdk_device_info",
    "list_sdk_nodes",
}

_NON_DESTRUCTIVE_WRITES: set[str] = {
    # core
    "set_config",
    "send_text",
    "manage_recorder",
    "mark_recorder_event",
    # display
    "send_input_event",
    "capture_device_display",
    "start_display_drive",
    # hardware
    "open_serial_session",
    "close_serial_session",
    "backup_nrf52_firmware",
    # replay
    "start_replay",
    "stop_replay",
    "inject_replay_packet",
    "start_cot_relay",
    "stop_cot_relay",
    # firmware
    "build_firmware",
    "set_userprefs",
    "apply_testing_userprefs",
    # rf
    "confirm_rf_tx",
    "measure_tx_power",
    "start_ble_sniff",
    "stop_ble_sniff",
    "start_vanity_grind",
    "stop_vanity_grind",
    # apple
    "boot_ios_simulator",
    "capture_ios_screenshot",
    "open_ios_url",
    "interact_ios_ui",
    "start_screenshot_set",
    # android
    "capture_android_screenshot",
    "interact_android_ui",
    "start_atak_fleet",
    "drive_atak_route",
    "share_atak_item",
    # local-model
    "manage_local_model",
    # sdk
    "send_sdk_text",
}

_DESTRUCTIVE: set[str] = {
    # core
    "control_device_power",
    "export_recorder",
    "save_config_snapshot",
    # hardware
    "control_usb_power",
    "trigger_bootloader",
    "flash_hardware_image",
    "erase_hardware_flash",
    "run_vendor_tool",
    # replay
    "inject_radio_frame",
    # firmware
    "clean_firmware",
    "flash_firmware",
    "reset_userprefs",
    "push_fake_nodedb",
    # rf
    "run_pa_sweep",
    "apply_vanity_identity",
    # android
    "clear_android_logcat",
    "stop_atak_fleet",
}

_IDEMPOTENT_WRITES: set[str] = {
    "set_config",
    "manage_recorder",
    "set_userprefs",
    "measure_tx_power",
}

_OPEN_WORLD: set[str] = {
    # core
    "list_devices",
    "get_device_info",
    "list_nodes",
    "get_config",
    "diff_config",
    "query_logs",
    "query_packets",
    "set_config",
    "save_config_snapshot",
    "send_text",
    "control_device_power",
    # display
    "send_input_event",
    "capture_device_display",
    "start_display_drive",
    "poll_display_drive",
    # hardware
    "list_usb_hubs",
    "inspect_chip",
    "read_serial_session",
    "capture_screen_camera",
    "open_serial_session",
    "backup_nrf52_firmware",
    "control_usb_power",
    "trigger_bootloader",
    "flash_hardware_image",
    "erase_hardware_flash",
    "run_vendor_tool",
    # replay
    "get_cot_relay_status",
    "start_cot_relay",
    "inject_radio_frame",
    # firmware
    "flash_firmware",
    "push_fake_nodedb",
    # rf
    "scan_rf_spectrum",
    "confirm_rf_tx",
    "get_power_meter_status",
    "measure_tx_power",
    "run_pa_sweep",
    "get_ble_sniffer_status",
    "start_ble_sniff",
    "stop_ble_sniff",
    "apply_vanity_identity",
    # android
    "search_android_docs",
    "fetch_android_doc",
    "lookup_android_version",
    "dump_android_ui",
    "find_android_text",
    "read_android_logcat",
    "get_atak_fleet_status",
    "capture_android_screenshot",
    "interact_android_ui",
    "clear_android_logcat",
    "start_atak_fleet",
    "stop_atak_fleet",
    "drive_atak_route",
    "share_atak_item",
    # discord
    "list_discord_channels",
    "search_discord_messages",
    "read_discord_messages",
    "list_discord_forum_posts",
    "find_discord_members",
    # sdk
    "get_sdk_device_info",
    "list_sdk_nodes",
    "send_sdk_text",
}

_TITLE_OVERRIDES: dict[str, str] = {
    "get_device_info": "Get Device Info",
    "list_usb_hubs": "List USB Hubs",
    "control_usb_power": "Control USB Power",
    "backup_nrf52_firmware": "Backup nRF52 Firmware",
    "get_cot_relay_status": "Get CoT Relay Status",
    "start_cot_relay": "Start CoT Relay",
    "stop_cot_relay": "Stop CoT Relay",
    "scan_rf_spectrum": "Scan RF Spectrum",
    "confirm_rf_tx": "Confirm RF TX",
    "measure_tx_power": "Measure TX Power",
    "run_pa_sweep": "Run PA Sweep",
    "get_ble_sniffer_status": "Get BLE Sniffer Status",
    "start_ble_sniff": "Start BLE Sniff",
    "stop_ble_sniff": "Stop BLE Sniff",
    "list_ios_simulators": "List iOS Simulators",
    "boot_ios_simulator": "Boot iOS Simulator",
    "capture_ios_screenshot": "Capture iOS Screenshot",
    "open_ios_url": "Open iOS URL",
    "dump_ios_ui": "Dump iOS UI",
    "interact_ios_ui": "Interact iOS UI",
    "dump_android_ui": "Dump Android UI",
    "interact_android_ui": "Interact Android UI",
    "get_atak_fleet_status": "Get ATAK Fleet Status",
    "start_atak_fleet": "Start ATAK Fleet",
    "stop_atak_fleet": "Stop ATAK Fleet",
    "drive_atak_route": "Drive ATAK Route",
    "share_atak_item": "Share ATAK Item",
    "get_sdk_status": "Get SDK Status",
    "get_sdk_device_info": "Get SDK Device Info",
    "list_sdk_nodes": "List SDK Nodes",
    "send_sdk_text": "Send SDK Text",
}


def _annotations_for(name: str) -> ToolAnnotations:
    read_only = name in _READ_ONLY
    return ToolAnnotations(
        title=_TITLE_OVERRIDES.get(name) or name.replace("_", " ").title(),
        read_only_hint=read_only,
        destructive_hint=name in _DESTRUCTIVE,
        idempotent_hint=read_only or name in _IDEMPOTENT_WRITES,
        open_world_hint=name in _OPEN_WORLD,
    )


class _AnnotationTransform(Transform):
    """Stamp accurate MCP hints onto every tool listed or resolved."""

    async def list_tools(self, tools: Sequence[Tool]) -> Sequence[Tool]:
        return [t.model_copy(update={"annotations": _annotations_for(t.name)}) for t in tools]

    async def get_tool(
        self, name: str, call_next: GetToolNext, *, version: VersionSpec | None = None
    ) -> Tool | None:
        tool = await call_next(name, version=version)
        if tool is None:
            return None
        return tool.model_copy(update={"annotations": _annotations_for(tool.name)})


# Install transforms & middleware:
# 1. Toolset scoping (default: all; opt-in `core` / subsets via env, token scopes, or HTTP query)
# 2. Annotations (accurate readOnly/destructive/idempotent/openWorld hints)
# 3. Schema compaction (PR 1: strip wire outputSchema, unwrap nullable anyOf, drop titles)
# 4. Dynamic per-caller instructions tailored strictly to visible tools
# 5. Strict unknown-arg rejection + scoped response cap (PR 4)
_TOOLSET_TRANSFORM = toolsets.ToolsetTransform(os.environ, lambda: _READ_ONLY)
_RESPONSE_GUARD = response_guard.ResponseGuardMiddleware(
    max_response_bytes=response_guard.configured_max_response_bytes(os.environ)
)
app.add_transform(_TOOLSET_TRANSFORM)
app.add_transform(_AnnotationTransform())
app.add_transform(schema_compaction.SchemaCompactionTransform())
app.add_middleware(toolsets.DynamicInstructionsMiddleware())
app.add_middleware(_RESPONSE_GUARD)


# ---------- MCP resources (readable context, no tool round-trip) -----------


@app.resource(
    "meshtastic://doctor",
    name="Environment doctor report",
    mime_type="application/json",
)
def _resource_doctor() -> str:
    """Live capability and dependency report."""
    import json

    return json.dumps(doctor_mod.run().to_dict(), indent=2)


@app.resource(
    "meshtastic://capabilities",
    name="Active capabilities",
    mime_type="text/plain",
)
def _resource_capabilities() -> str:
    """One-line summary of active capability groups on this host."""
    return capabilities.detect().summary()


@app.resource(
    "meshtastic://device/info",
    name="Live device info",
    mime_type="application/json",
)
def _resource_device_info() -> str:
    """Live device summary for the auto-selected port."""
    import json

    try:
        return json.dumps(info.device_info(port=None), indent=2, default=str)
    except Exception as exc:
        return json.dumps({"error": str(exc)}, indent=2)


@app.resource(
    "meshtastic://device/nodes",
    name="Live mesh node database",
    mime_type="application/json",
)
def _resource_device_nodes() -> str:
    """Live node DB for the auto-selected port."""
    import json

    try:
        return json.dumps(info.list_nodes(port=None), indent=2, default=str)
    except Exception as exc:
        return json.dumps({"error": str(exc)}, indent=2)


@app.resource(
    "meshtastic://e2e/{loop}",
    name="e2e loop recipe",
    mime_type="text/markdown",
)
def _resource_e2e_loop(loop: str) -> str:
    """Bundled meshtastic-e2e reference doc."""
    import pathlib

    base = pathlib.Path(__file__).parent / "skills" / "meshtastic-e2e" / "references"
    name = loop if loop.endswith(".md") else f"{loop}.md"
    path = (base / name).resolve()
    if not path.is_file() or base.resolve() not in path.parents:
        avail = sorted(p.stem for p in base.glob("*.md"))
        return f"unknown loop {loop!r}. available: {', '.join(avail)}"
    return path.read_text(encoding="utf-8")


# ---------- MCP prompts (pre-baked agent workflows) ------------------------


@app.prompt(title="Triage an e2e failure")
def triage_e2e_failure(marker: str = "", deadline_iso: str = "") -> str:
    """Guide a dual-plane root-cause analysis of a failed e2e loop."""
    return (
        "An e2e loop FAILED. Find the root cause by correlating the two planes:\n"
        f"- marker: {marker or '<unique marker>'}\n"
        f"- deadline: {deadline_iso or '<assertion wall-clock>'}\n\n"
        "1. Device plane: call `query_packets` and `query_logs` around the deadline.\n"
        "2. App plane: inspect UI dump / screenshot at the deadline.\n"
        "3. Align timestamps and classify: never-sent / sent-not-received / "
        "received-not-rendered / rendered-not-asserted.\n"
        "4. Emit a one-line root-cause hypothesis + minimal repro."
    )


@app.prompt(title="Bring up a device")
def bringup_device(port: str = "", region: str = "US") -> str:
    """Connect to a Meshtastic device and verify a healthy baseline."""
    return (
        f"Bring up the Meshtastic device{' at ' + port if port else ''}:\n"
        "1. `list_devices` to locate it (or use the given port / tcp://host:port).\n"
        "2. `get_device_info` for firmware/region/ID and `list_nodes` for peers.\n"
        f"3. Confirm region is {region}; if unset, inspect `get_config('lora')` then "
        "`set_config`.\n"
        "4. `send_text` a marker to ^all and verify TX."
    )


@app.prompt(title="Run the inbound e2e loop")
def inbound_loop() -> str:
    """Drive the device->app inbound loop and report a verdict."""
    return (
        "Run the inbound (device->app) e2e loop. Read meshtastic://e2e/loop-inbound and "
        "meshtastic://e2e/harness first. Emit `LOOP inbound PASS|FAIL token=... latency=...`."
    )


@app.prompt(title="Compare two firmware versions")
def compare_firmware(ref_a: str = "", ref_b: str = "") -> str:
    """Assess app-facing behavioral delta between two firmware refs."""
    return (
        f"Compare firmware {ref_a or '<ref A>'} vs {ref_b or '<ref B>'} for app-facing impact:\n"
        "1. Build each: `scripts/build_meshtasticd.sh --env native-macos --ref <ref>` (records "
        "the resolved sha), or use the CI `firmware_ref` input.\n"
        "2. Run inbound/outbound/node-sync loops against the same pinned app build.\n"
        "3. Diff protobuf/config/packet fields, latency, and any PASS<->FAIL flip.\n"
        "4. Report a per-loop verdict table, both resolved shas, and any breaking changes."
    )
