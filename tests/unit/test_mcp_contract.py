# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""End-to-end MCP contract test covering every advertised tool, filter mode, and safety guard.

Dynamically pulls `tools/list`, fails if any advertised tool is uncovered, invokes every tool
end-to-end against mocked backend boundaries, tests every scoping/filter mode (env, HTTP query
params, scoped bearer tokens), checks dynamic `instructions` never mention hidden tools, checks
response null-stripping & payload capping, and verifies unknown keys fail BEFORE hitting any
backend.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastmcp import Client
from fastmcp.server.auth import AccessToken

from meshtastic_mcp import mcp_guards, toolsets

# Secret-like parameter names that must never appear in any tool's inputSchema.
_FORBIDDEN_SECRET_ARGS = {
    "private_key",
    "privkey",
    "password",
    "passwd",
    "api_key",
    "secret",
    "token",
    "offer_channel_psk_hex",
    "psk",
}

_VERBS = {
    "apply",
    "backup",
    "boot",
    "build",
    "capture",
    "check",
    "clean",
    "clear",
    "close",
    "confirm",
    "control",
    "diff",
    "drive",
    "dump",
    "erase",
    "export",
    "fetch",
    "find",
    "flash",
    "get",
    "inject",
    "inspect",
    "interact",
    "list",
    "lookup",
    "manage",
    "mark",
    "measure",
    "open",
    "poll",
    "preview",
    "push",
    "query",
    "read",
    "render",
    "reset",
    "run",
    "save",
    "scan",
    "search",
    "send",
    "set",
    "share",
    "start",
    "stop",
    "summarize",
    "triage",
    "trigger",
}


@pytest.fixture(scope="module")
def server():
    from meshtastic_mcp import server as server_mod

    return server_mod


def _list_wire_tools(app) -> list[dict[str, Any]]:
    async def _go():
        async with Client(app) as client:
            tools = await client.list_tools()
            return [t.model_dump(by_alias=True, exclude_none=True) for t in tools]

    return asyncio.run(_go())


def _call(app, name: str, args: dict[str, Any] | None = None):
    async def _go():
        async with Client(app) as client:
            return await client.call_tool(name, args or {}, raise_on_error=False)

    return asyncio.run(_go())


def _set_scope(server, env: dict[str, str]):
    """Temporarily replace the active ToolsetTransform's env configuration."""
    t = server._TOOLSET_TRANSFORM
    saved = (t._env_explicit, t._env_toolsets, t._env_read_only)
    raw = env.get(toolsets.TOOLSETS_ENV)
    t._env_explicit = bool(raw and raw.strip())
    t._env_toolsets = toolsets.parse_toolsets(raw)
    t._env_read_only = toolsets.read_only_requested(env)
    return saved


def _restore_scope(server, saved) -> None:
    t = server._TOOLSET_TRANSFORM
    t._env_explicit, t._env_toolsets, t._env_read_only = saved


# ---------------------------------------------------------------------------
# 1. Budgets, schemas, naming, annotations, and secret-free args
# ---------------------------------------------------------------------------


def test_default_tools_list_meets_all_budgets(server) -> None:
    saved = _set_scope(server, {})
    try:
        tools = _list_wire_tools(server.app)
    finally:
        _restore_scope(server, saved)

    assert len(tools) < 25, f"default tool count {len(tools)} must stay under 25"
    raw = json.dumps({"tools": tools}, separators=(",", ":"))
    est_tokens = len(raw) / 4
    assert est_tokens < 6000, f"default tools/list ~{est_tokens:.0f} tokens exceeds 6k budget"

    for t in tools:
        name = t["name"]
        desc = t.get("description") or ""
        assert 0 < len(desc) < 250, f"{name}: description length {len(desc)} not in 1..249"
        assert name.split("_")[0] in _VERBS, f"{name}: must use verb_noun naming"
        schema = t["inputSchema"]
        assert schema.get("type") == "object"
        assert schema.get("additionalProperties") is False, f"{name}: must reject unknown keys"
        assert "anyOf" not in schema and "oneOf" not in schema, f"{name}: root anyOf/oneOf"
        props = set((schema.get("properties") or {}).keys())
        assert not (props & _FORBIDDEN_SECRET_ARGS), (
            f"{name}: leaked secret arg {props & _FORBIDDEN_SECRET_ARGS}"
        )
        ann = t.get("annotations")
        assert ann is not None, f"{name}: missing annotations"
        for hint in ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"):
            assert hint in ann, f"{name}: missing {hint}"
        assert "outputSchema" not in t, f"{name}: outputSchema bloats tools/list"


def test_all_advertised_tools_meet_schema_and_naming_rules(server) -> None:
    saved = _set_scope(server, {toolsets.TOOLSETS_ENV: "all"})
    try:
        tools = _list_wire_tools(server.app)
    finally:
        _restore_scope(server, saved)

    assert len(tools) > 18
    for t in tools:
        name = t["name"]
        desc = t.get("description") or ""
        assert 0 < len(desc) < 250, f"{name}: description length {len(desc)} >= 250"
        assert name.split("_")[0] in _VERBS, f"{name}: must use verb_noun naming"
        schema = t["inputSchema"]
        assert schema.get("type") == "object"
        assert schema.get("additionalProperties") is False
        assert "anyOf" not in schema and "oneOf" not in schema
        props = set((schema.get("properties") or {}).keys())
        assert not (props & _FORBIDDEN_SECRET_ARGS), (
            f"{name}: secret arg {props & _FORBIDDEN_SECRET_ARGS}"
        )


# ---------------------------------------------------------------------------
# 2. Dynamic end-to-end invocation of EVERY advertised tool + unknown-arg rejection
# ---------------------------------------------------------------------------


def _build_e2e_cases(server, monkeypatch, tmp_path: Path) -> dict[str, tuple[dict[str, Any], Any]]:
    """Return `{tool_name: (valid_args, backend_sentinel_patch)}` covering every registered tool.

    Every backend is mocked to a fast deterministic fake so the test validates full MCP dispatch
    (schema validation -> ToolsetTransform -> middleware -> handler -> response sanitizer).
    """
    from meshtastic_mcp import (
        admin,
        ble_sniffer,
        boards,
        config_snapshot,
        confirm,
        connection,
        devices,
        doctor,
        fixtures,
        flash,
        hw_tools,
        info,
        inject,
        jobs,
        log_query,
        nrf52_bootloader,
        pa_sweep,
        registry,
        rf_oracle,
        sdk_cli,
        serial_session,
        uhubctl,
        userprefs,
        vanity,
    )
    from meshtastic_mcp.tools import android as android_tools
    from meshtastic_mcp.tools import discord as discord_tools
    from meshtastic_mcp.tools import replay as replay_tools

    monkeypatch.delenv(confirm.POLICY_ENV, raising=False)
    monkeypatch.setenv("MESHTASTIC_MCP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("MESHTASTIC_MCP_CAPTURE_DIR", str(tmp_path))

    # Prepare a valid local vanity key file (0600) so vanity tools work without raw secrets.
    key_file = tmp_path / "vanity.key"
    key_file.write_text("40" + "11" * 30 + "40", encoding="utf-8")
    os.chmod(key_file, 0o600)

    # Mock backends for all registered tools
    monkeypatch.setattr(
        doctor, "run", lambda: SimpleNamespace(to_dict=lambda: {"ok": True, "checks": []})
    )
    monkeypatch.setattr(
        devices,
        "list_devices",
        lambda include_unknown=False: [
            {"port": "/dev/ttyFAKE0", "vid": None, "likely_meshtastic": True}
        ],
    )
    monkeypatch.setattr(
        info,
        "device_info",
        lambda port=None, timeout_s=8.0: {
            "port": port or "/dev/ttyFAKE0",
            "long_name": "TestNode",
            "display": None,
        },
    )
    monkeypatch.setattr(
        info,
        "list_nodes",
        lambda port=None, timeout_s=8.0: [
            {"node_num": 1, "user": {"long_name": "A", "short_name": None}, "snr": None}
        ],
    )
    monkeypatch.setattr(
        admin, "get_config", lambda section=None, port=None: {"config": {"lora": {"region": "US"}}}
    )
    monkeypatch.setattr(
        admin,
        "get_channel_url",
        lambda include_all=False, port=None: {"url": "https://meshtastic.org/e/#test"},
    )
    monkeypatch.setattr(
        admin,
        "set_config",
        lambda path, value, port=None: {"ok": True, "path": path, "new_value": value},
    )
    monkeypatch.setattr(
        admin,
        "set_debug_log_api",
        lambda enabled, port=None: {"ok": True, "debug_log_api_enabled": enabled},
    )
    monkeypatch.setattr(
        admin, "set_channel_url", lambda url, port=None: {"ok": True, "channels_imported": 1}
    )
    monkeypatch.setattr(
        admin,
        "set_owner",
        lambda long_name, short_name=None, port=None: {"ok": True, "long_name": long_name},
    )
    monkeypatch.setattr(
        admin, "send_text", lambda **kw: {"ok": True, "packet_id": 42, "destination": "^all"}
    )
    monkeypatch.setattr(admin, "reboot", lambda **kw: {"ok": True, "rebooting_in_s": 5})
    monkeypatch.setattr(admin, "shutdown", lambda **kw: {"ok": True, "shutting_down_in_s": 5})
    monkeypatch.setattr(admin, "factory_reset", lambda **kw: {"ok": True, "full": False})
    monkeypatch.setattr(
        admin, "send_input_event", lambda **kw: {"ok": True, "event_code": 10, "kb_char": 0}
    )
    monkeypatch.setattr(admin, "enter_uf2_mode", lambda **kw: {"ok": True, "requested": True})
    monkeypatch.setattr(
        config_snapshot, "capture", lambda name, port=None: {"ok": True, "name": name}
    )
    monkeypatch.setattr(config_snapshot, "list_snapshots", lambda: [{"name": "base"}])
    monkeypatch.setattr(
        config_snapshot,
        "diff",
        lambda a, b=None, port=None: {"from": a, "to": b or "live", "identical": True},
    )
    monkeypatch.setattr(
        log_query, "logs_window", lambda **kw: {"lines": [], "total_matched": 0, "dropped": 0}
    )
    monkeypatch.setattr(
        log_query, "packets_window", lambda **kw: {"packets": [], "total_matched": 0, "dropped": 0}
    )
    monkeypatch.setattr(
        log_query, "events_window", lambda **kw: {"events": [], "total_matched": 0, "dropped": 0}
    )
    monkeypatch.setattr(log_query, "telemetry_timeline", lambda **kw: {"points": [], "samples": 0})
    monkeypatch.setattr(log_query, "export", lambda **kw: {"dest_dir": str(tmp_path), "paths": {}})

    # Display
    from meshtastic_mcp import display_mirror

    monkeypatch.setattr(
        display_mirror,
        "capture",
        lambda **kw: {"png": b"\x89PNG\r\n\x1a\n", "width": 128, "height": 64, "blank": False},
    )
    monkeypatch.setattr(
        jobs,
        "start",
        lambda kind, label, body: {
            "job_id": "job-1",
            "status": "running",
            "log_path": str(tmp_path / "j.log"),
        },
    )
    monkeypatch.setattr(
        jobs,
        "poll",
        lambda job_id, tail_lines=50: {"job_id": job_id, "status": "done", "log_tail": []},
    )

    # Hardware
    monkeypatch.setattr(uhubctl, "list_hubs", lambda: [{"location": "1-1", "ports": []}])
    monkeypatch.setattr(uhubctl, "power_on", lambda loc, p: {"ok": True, "action": "on"})
    monkeypatch.setattr(uhubctl, "power_off", lambda loc, p: {"ok": True, "action": "off"})
    monkeypatch.setattr(uhubctl, "cycle", lambda loc, p, delay_s=2: {"ok": True, "action": "cycle"})
    monkeypatch.setattr(hw_tools, "esptool_chip_info", lambda port: {"chip": "ESP32-S3"})
    monkeypatch.setattr(hw_tools, "picotool_info", lambda port=None: {"chip": "RP2040"})
    monkeypatch.setattr(
        hw_tools, "esptool_erase_flash", lambda port, confirm=False: {"exit_code": 0}
    )
    monkeypatch.setattr(
        hw_tools, "esptool_raw", lambda args, port=None, confirm=False: {"exit_code": 0}
    )
    monkeypatch.setattr(hw_tools, "nrfutil_dfu", lambda port, pkg, confirm=False: {"exit_code": 0})
    monkeypatch.setattr(hw_tools, "nrfutil_raw", lambda args, confirm=False: {"exit_code": 0})
    monkeypatch.setattr(hw_tools, "picotool_load", lambda path, confirm=False: {"exit_code": 0})
    monkeypatch.setattr(hw_tools, "picotool_raw", lambda args, confirm=False: {"exit_code": 0})
    monkeypatch.setattr(
        flash, "touch_1200bps", lambda port, settle_ms=250: {"ok": True, "former_port": port}
    )
    monkeypatch.setattr(
        nrf52_bootloader,
        "find_uf2_drives",
        lambda: {
            "ok": True,
            "count": 1,
            "drives": [
                {
                    "label": "UF2",
                    "mount": str(tmp_path),
                    "info": {"softdevice": "S140 6.1.1", "factory_erase": {"supported": True}},
                }
            ],
        },
    )
    monkeypatch.setattr(
        nrf52_bootloader,
        "backup_current_uf2",
        lambda drive, dest: {"ok": True, "path": str(dest / "b.uf2")},
    )
    monkeypatch.setattr(nrf52_bootloader, "uf2_file_info", lambda path: {"target_start": "0x26000"})
    monkeypatch.setattr(
        nrf52_bootloader,
        "flash_uf2",
        lambda drive, path, timeout_s=60: {"ok": True, "outcome": "detached"},
    )
    monkeypatch.setattr(nrf52_bootloader, "factory_erase", lambda drive, path: {"ok": True})
    monkeypatch.setattr(connection, "resolve_port", lambda port: port or "/dev/ttyFAKE0")
    monkeypatch.setattr(
        serial_session,
        "open_session",
        lambda **kw: SimpleNamespace(
            id="ser-1", port=kw["port"], baud=115200, filters=[], env=None
        ),
    )
    monkeypatch.setattr(serial_session, "close_session", lambda s: True)
    monkeypatch.setattr(
        serial_session, "read_session", lambda s, **kw: {"lines": [], "new_cursor": 0, "eof": False}
    )
    from meshtastic_mcp import camera as camera_mod

    monkeypatch.setattr(
        camera_mod,
        "get_camera",
        lambda role=None: SimpleNamespace(
            name="null", capture=lambda: b"\x89PNG", close=lambda: None
        ),
    )

    # Replay
    fake_mgr = SimpleNamespace(
        status=lambda sid=None: {"sessions": []},
        start=lambda cap, params: {"id": "rep-1", "running": True},
        stop=lambda sid=None: {"stopped": []},
        inject=lambda sid, pkts, **kw: {"id": sid, "queued": len(pkts)},
        inject_fromradio=lambda sid, msgs: {"id": sid, "queued": len(msgs)},
    )
    monkeypatch.setattr(replay_tools, "get_replay_manager", lambda: fake_mgr)
    monkeypatch.setattr(replay_tools, "_load_replay_capture", lambda *a, **k: SimpleNamespace())
    monkeypatch.setattr(inject, "inject_frame", lambda **kw: {"ok": True, "injected": 1})
    from meshtastic_mcp.replay import cot_relay as cot_relay_mod

    class _FakeCotRelay:
        def __init__(self, outdir, port):
            self.port = port

        def start(self):
            return self.port

        def status(self):
            return {"running": True, "port": self.port}

        def stop(self):
            return None

    monkeypatch.setattr(cot_relay_mod, "CotRelay", _FakeCotRelay)

    # RF
    monkeypatch.setattr(rf_oracle, "scan", lambda *a, **k: {"center_hz": 906875000})
    monkeypatch.setattr(rf_oracle, "confirm_tx", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(pa_sweep, "status", lambda meter_port=None: {"present": False})
    monkeypatch.setattr(pa_sweep, "measure", lambda *a, **k: {"band": "US", "mean_dbm": -60.0})
    monkeypatch.setattr(pa_sweep, "sweep", lambda *a, **k: {"band": "US", "table": []})
    monkeypatch.setattr(ble_sniffer, "status", lambda: {"ready": False, "sniffers": []})
    monkeypatch.setattr(ble_sniffer, "capture_start", lambda **k: {"job_id": "ble-1"})
    monkeypatch.setattr(
        ble_sniffer, "capture_poll", lambda *a, **k: {"job_id": "ble-1", "status": "done"}
    )
    monkeypatch.setattr(ble_sniffer, "capture_stop", lambda jid: {"job_id": jid, "stopped": True})
    monkeypatch.setattr(vanity, "apply_key", lambda **k: {"ok": True, "node_id": "!12345678"})
    monkeypatch.setattr(vanity, "grind_start", lambda **k: {"job_id": "van-1"})
    monkeypatch.setattr(vanity, "grind_poll", lambda *a, **k: {"job_id": "van-1", "hits": []})
    monkeypatch.setattr(vanity, "grind_stop", lambda jid: {"job_id": jid, "stopped": True})

    # Firmware
    monkeypatch.setattr(boards, "list_boards", lambda **k: [{"env": "tbeam"}])
    monkeypatch.setattr(boards, "get_board", lambda env: {"env": env})
    monkeypatch.setattr(
        flash, "build_start", lambda *a, **k: {"job_id": "b-1", "status": "running"}
    )
    monkeypatch.setattr(flash, "build_poll", lambda *a, **k: {"job_id": "b-1", "status": "done"})
    monkeypatch.setattr(flash, "flash_poll", lambda *a, **k: {"job_id": "f-1", "status": "done"})
    monkeypatch.setattr(
        flash, "flash_start", lambda *a, **k: {"job_id": "f-1", "status": "running"}
    )
    monkeypatch.setattr(flash, "clean", lambda env: {"exit_code": 0})
    monkeypatch.setattr(
        userprefs, "read_state", lambda: {"path": "u", "active": {}, "commented": {}}
    )
    monkeypatch.setattr(userprefs, "build_manifest", lambda: {"keys": []})
    monkeypatch.setattr(userprefs, "merge_active", lambda prefs: {"after_active": prefs})
    monkeypatch.setattr(userprefs, "reset", lambda: {"restored": True})
    monkeypatch.setattr(
        userprefs, "build_testing_profile", lambda **k: {"USERPREFS_CHANNEL_0_NAME": "McpTest"}
    )
    monkeypatch.setattr(fixtures, "push_fake_nodedb", lambda **k: {"ok": True})

    # Apple
    from meshtastic_mcp.emulator import apple_sim

    monkeypatch.setattr(
        apple_sim,
        "list_simulators",
        lambda available_only=True: [{"udid": "u1", "state": "Booted"}],
    )
    monkeypatch.setattr(apple_sim, "ensure_booted", lambda *a, **k: "u1")
    monkeypatch.setattr(apple_sim, "has_idb", lambda: False)
    monkeypatch.setattr(
        apple_sim, "screenshot", lambda p, udid=None: Path(p).write_bytes(b"\x89PNG")
    )
    monkeypatch.setattr(apple_sim, "open_url", lambda url, udid=None: None)
    monkeypatch.setattr(apple_sim, "ui_dump", lambda udid=None: [{"label": "Nodes"}])
    monkeypatch.setattr(apple_sim, "tap", lambda x, y, udid=None: None)
    monkeypatch.setattr(apple_sim, "type_text", lambda text, udid=None: None)
    from meshtastic_mcp import screenshot_set as ss_mod

    monkeypatch.setattr(
        ss_mod, "make_plan", lambda *a, **k: SimpleNamespace(screens=[("nodes", {})])
    )

    # Android
    from meshtastic_mcp.emulator import atak as atak_mod
    from meshtastic_mcp.emulator import avd

    monkeypatch.setattr(avd, "docs_search", lambda q: "kb://doc")
    monkeypatch.setattr(avd, "docs_fetch", lambda u: "doc body")
    monkeypatch.setattr(avd, "version_lookup", lambda q: "1.0.0")
    monkeypatch.setattr(
        avd, "render_compose_preview", lambda f, preview=None: str(tmp_path / "p.png")
    )
    monkeypatch.setattr(avd, "ui_dump", lambda **k: [{"text": "OK"}])
    monkeypatch.setattr(avd, "find_text", lambda text, serial=None: True)
    monkeypatch.setattr(avd, "read_logcat", lambda **k: "log line")
    monkeypatch.setattr(avd, "screenshot", lambda p, **k: Path(p).write_bytes(b"\x89PNG"))
    monkeypatch.setattr(avd, "tap", lambda x, y, serial=None: None)
    monkeypatch.setattr(avd, "clear_logcat", lambda serial=None: None)
    monkeypatch.setattr(atak_mod, "share_item", lambda serial, name: {"shared": True, "name": name})
    monkeypatch.setattr(android_tools, "_ATAK_FLEET", None)

    # Discord
    fake_discord = SimpleNamespace(
        channels=lambda **k: [{"id": "1", "name": "general"}],
        unreadable_count=lambda: 0,
        search=lambda *a, **k: {"matches": []},
        messages=lambda *a, **k: [],
        forum_posts=lambda *a, **k: {"posts": []},
        find_member=lambda *a, **k: [],
    )
    monkeypatch.setattr(discord_tools, "_discord", lambda: fake_discord)

    # SDK
    monkeypatch.setattr(sdk_cli, "status", lambda: {"available": True})
    monkeypatch.setattr(sdk_cli, "device_info", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(sdk_cli, "list_nodes", lambda *a, **k: {"ok": True, "nodes": []})
    monkeypatch.setattr(sdk_cli, "send_text", lambda *a, **k: {"ok": True})

    # Local model
    from meshtastic_mcp import llama_server, local_model

    monkeypatch.setattr(local_model, "backend", lambda: "ollama")
    monkeypatch.setattr(local_model, "host", lambda: "http://127.0.0.1:11434")
    monkeypatch.setattr(local_model, "available", lambda: True)
    monkeypatch.setattr(local_model, "list_models", lambda: ["gemma"])
    monkeypatch.setattr(local_model, "model", lambda lane="default": "gemma")
    monkeypatch.setattr(local_model, "complete", lambda *a, **k: "BUCKET: no_failure\nWHY: ok")
    monkeypatch.setattr(local_model, "vision_assert", lambda *a, **k: {"match": True})
    monkeypatch.setattr(llama_server, "status", lambda: {"running": False})
    monkeypatch.setattr(llama_server, "stop", lambda: {"ok": True, "stopped": False})

    # Clean up any leftover serial session in registry
    for s in list(registry.all_sessions()):
        registry.remove_session(s.id)

    return {
        # core (18)
        "check_environment": ({}, None),
        "list_devices": ({}, None),
        "get_device_info": ({"port": "/dev/ttyFAKE0"}, None),
        "list_nodes": ({"port": "/dev/ttyFAKE0"}, None),
        "get_config": ({"section": "lora"}, None),
        "diff_config": ({}, None),
        "query_logs": ({"start": "-5m"}, None),
        "query_packets": ({"start": "-5m"}, None),
        "query_events": ({"start": "-5m"}, None),
        "query_telemetry": ({"window": "1h"}, None),
        "get_recorder_status": ({}, None),
        "set_config": ({"path": "lora.region", "value": "US"}, None),
        "save_config_snapshot": ({"name": "snap1"}, None),
        "send_text": ({"text": "hello"}, None),
        "control_device_power": ({"action": "reboot", "confirm": True}, None),
        "manage_recorder": ({"action": "resume"}, None),
        "mark_recorder_event": ({"label": "test-mark"}, None),
        "export_recorder": (
            {"start": "-5m", "end": "now", "dest_dir": str(tmp_path / "exp")},
            None,
        ),
        # display (4)
        "send_input_event": ({"event_code": "SELECT"}, None),
        "capture_device_display": ({}, None),
        "start_display_drive": ({"steps": [{"event": "RIGHT"}]}, None),
        "poll_display_drive": ({"job_id": "job-1"}, None),
        # hardware (12)
        "list_usb_hubs": ({}, None),
        "inspect_chip": ({"backend": "esptool", "port": "/dev/ttyFAKE0"}, None),
        "read_serial_session": ({}, None),
        "capture_screen_camera": ({"ocr": False}, None),
        "open_serial_session": ({"port": "/dev/ttySER0"}, None),
        "close_serial_session": ({"session_id": "ser-1"}, None),
        "backup_nrf52_firmware": ({}, None),
        "control_usb_power": ({"action": "on", "location": "1-1", "port": 1}, None),
        "trigger_bootloader": (
            {"mode": "touch_1200bps", "port": "/dev/ttyFAKE0", "confirm": True},
            None,
        ),
        "flash_hardware_image": (
            {"backend": "picotool", "image_path": "fw.uf2", "confirm": True},
            None,
        ),
        "erase_hardware_flash": (
            {"backend": "esptool", "port": "/dev/ttyFAKE0", "confirm": True},
            None,
        ),
        "run_vendor_tool": ({"tool": "esptool", "args": ["chip_id"]}, None),
        # replay (8)
        "get_replay_status": ({"include_fuzz_presets": True}, None),
        "get_cot_relay_status": ({}, None),
        "start_replay": ({"source": "meshcon"}, None),
        "stop_replay": ({}, None),
        "inject_replay_packet": (
            {"session_id": "rep-1", "kind": "text", "payload": {"body": "hi"}},
            None,
        ),
        "inject_radio_frame": ({"mode": "text", "payload": {"body": "hi"}, "confirm": True}, None),
        "start_cot_relay": ({"port": 8089, "session": "s1"}, None),
        "stop_cot_relay": ({}, None),
        # rf (12)
        "scan_rf_spectrum": ({"center_freq_hz": 906875000}, None),
        "confirm_rf_tx": ({"text": "hi"}, None),
        "get_power_meter_status": ({}, None),
        "measure_tx_power": ({"band": "US"}, None),
        "run_pa_sweep": ({"powers": [17], "confirm": True}, None),
        "get_ble_sniffer_status": ({}, None),
        "start_ble_sniff": ({}, None),
        "stop_ble_sniff": ({"job_id": "ble-1"}, None),
        "preview_vanity_identity": ({"key_file": str(key_file)}, None),
        "start_vanity_grind": ({"pattern": "abcd"}, None),
        "stop_vanity_grind": ({"job_id": "van-1"}, None),
        "apply_vanity_identity": ({"key_file": str(key_file), "confirm": True}, None),
        # firmware (11)
        "list_boards": ({}, None),
        "get_board": ({"env": "tbeam"}, None),
        "poll_firmware_job": ({"kind": "build", "job_id": "b-1"}, None),
        "get_userprefs": ({}, None),
        "build_firmware": ({"env": "tbeam", "background": True}, None),
        "clean_firmware": ({"env": "tbeam"}, None),
        "flash_firmware": (
            {"env": "tbeam", "port": "/dev/ttyFAKE0", "background": True, "confirm": True},
            None,
        ),
        "set_userprefs": ({"prefs": {"USERPREFS_CONFIG_LORA_REGION": "US"}}, None),
        "reset_userprefs": ({}, None),
        "apply_testing_userprefs": ({"cluster_name": "ci"}, None),
        "push_fake_nodedb": ({"size": 250, "target": "portduino"}, None),
        # apple (8)
        "list_ios_simulators": ({}, None),
        "dump_ios_ui": ({}, None),
        "poll_screenshot_set": ({"job_id": "job-1"}, None),
        "boot_ios_simulator": ({}, None),
        "capture_ios_screenshot": ({}, None),
        "open_ios_url": ({"url": "meshtastic://connect"}, None),
        "interact_ios_ui": ({"action": "tap", "x": 10, "y": 20}, None),
        "start_screenshot_set": ({"screens": ["nodes"]}, None),
        # android (15)
        "search_android_docs": ({"query": "compose"}, None),
        "fetch_android_doc": ({"url": "kb://doc"}, None),
        "lookup_android_version": ({"query": "agp"}, None),
        "render_compose_preview": ({"file": "App.kt"}, None),
        "dump_android_ui": ({}, None),
        "find_android_text": ({"text": "Nodes"}, None),
        "read_android_logcat": ({}, None),
        "get_atak_fleet_status": ({}, None),
        "capture_android_screenshot": ({}, None),
        "interact_android_ui": ({"action": "tap", "x": 1, "y": 2}, None),
        "clear_android_logcat": ({}, None),
        "start_atak_fleet": ({"count": 1, "apk_path": "a.apk", "base_avd": "avd"}, None),
        "stop_atak_fleet": ({}, None),
        "drive_atak_route": ({"stop": True}, None),
        "share_atak_item": ({"serial": "em-1", "name": "m1"}, None),
        # discord (5)
        "list_discord_channels": ({}, None),
        "search_discord_messages": ({"query": "lora"}, None),
        "read_discord_messages": ({"target": "#general"}, None),
        "list_discord_forum_posts": ({"forum": "#support"}, None),
        "find_discord_members": ({"query": "alice"}, None),
        # local-model (5)
        "get_local_model_status": ({}, None),
        "summarize_recorder_window": ({}, None),
        "triage_recorder_window": ({}, None),
        "inspect_image_locally": ({"image_path": "a.png", "question": "ok?"}, None),
        "manage_local_model": ({"action": "stop"}, None),
        # sdk (4)
        "get_sdk_status": ({}, None),
        "get_sdk_device_info": ({"transport": "tcp:127.0.0.1"}, None),
        "list_sdk_nodes": ({"transport": "tcp:127.0.0.1"}, None),
        "send_sdk_text": ({"transport": "tcp:127.0.0.1", "message": "hi"}, None),
    }


def test_every_advertised_tool_is_covered_and_callable_end_to_end(
    server, monkeypatch, tmp_path
) -> None:
    cases = _build_e2e_cases(server, monkeypatch, tmp_path)
    saved = _set_scope(server, {toolsets.TOOLSETS_ENV: "all"})
    try:
        advertised = _list_wire_tools(server.app)
        advertised_names = [t["name"] for t in advertised]
        uncovered = set(advertised_names) - set(cases)
        assert not uncovered, (
            f"Advertised tools missing from e2e test coverage: {sorted(uncovered)}"
        )

        for name in advertised_names:
            args, _ = cases[name]
            res = _call(server.app, name, args)
            assert res.is_error is False, f"{name} failed with args {args}: {res.content}"
            # Verify null stripping on JSON responses
            if res.content and hasattr(res.content[0], "text"):
                txt = res.content[0].text
                if txt.startswith("{"):
                    parsed = json.loads(txt)
                    assert all(v is not None for v in parsed.values()), (
                        f"{name} leaked top-level nulls: {parsed}"
                    )
    finally:
        _restore_scope(server, saved)


def test_unknown_arguments_fail_before_hitting_backend(server, monkeypatch) -> None:
    """Every advertised tool must reject unknown arguments BEFORE calling its backend."""
    backend_hit: list[str] = []

    def _boom(*_a, **_k):
        backend_hit.append("hit")
        raise AssertionError("backend must never be called when unknown arguments are passed")

    # Wire spies onto representative backends across toolsets
    monkeypatch.setattr(server.devices, "list_devices", _boom)
    monkeypatch.setattr(server.info, "device_info", _boom)
    monkeypatch.setattr(server.info, "list_nodes", _boom)
    monkeypatch.setattr(server.admin, "get_config", _boom)
    monkeypatch.setattr(server.admin, "set_config", _boom)
    monkeypatch.setattr(server.admin, "send_text", _boom)
    monkeypatch.setattr(server.doctor_mod, "run", _boom)

    saved = _set_scope(server, {toolsets.TOOLSETS_ENV: "all"})
    try:
        advertised = _list_wire_tools(server.app)
        for t in advertised:
            res = _call(server.app, t["name"], {"__unexpected_extra_key__": 123})
            assert res.is_error is True, f"{t['name']} accepted unknown argument!"
    finally:
        _restore_scope(server, saved)

    assert not backend_hit, "A backend was invoked despite unknown tool arguments!"


# ---------------------------------------------------------------------------
# 3. Filter modes, per-caller HTTP query scoping, scoped tokens, dynamic instructions
# ---------------------------------------------------------------------------


def test_filter_modes_and_scoped_tokens(server, monkeypatch) -> None:
    # Mode A: default -> core only
    saved = _set_scope(server, {})
    try:
        core_names = {t["name"] for t in _list_wire_tools(server.app)}
        assert {toolsets.toolset_of(n) for n in core_names} == {"core"}
        assert "list_devices" in core_names
        assert "start_replay" not in core_names
        # Calling a hidden tool fails cleanly
        hidden = _call(server.app, "start_replay", {})
        assert hidden.is_error is True
    finally:
        _restore_scope(server, saved)

    # Mode B: read-only env
    saved = _set_scope(server, {toolsets.READ_ONLY_ENV: "1"})
    try:
        ro_tools = _list_wire_tools(server.app)
        assert ro_tools
        assert all(t["annotations"]["readOnlyHint"] is True for t in ro_tools)
        assert "send_text" not in {t["name"] for t in ro_tools}
        assert _call(server.app, "send_text", {"text": "x"}).is_error is True
    finally:
        _restore_scope(server, saved)

    # Mode C: HTTP query-param narrowing (`?toolsets=core,replay&read_only=true`)
    fake_req = SimpleNamespace(query_params={"toolsets": "core,replay", "read_only": "true"})
    monkeypatch.setattr(toolsets, "get_http_request", lambda: fake_req)
    saved = _set_scope(server, {toolsets.TOOLSETS_ENV: "all"})
    try:
        q_tools = _list_wire_tools(server.app)
        q_names = {t["name"] for t in q_tools}
        assert {toolsets.toolset_of(n) for n in q_names} <= {"core", "replay"}
        assert "get_replay_status" in q_names
        assert "start_replay" not in q_names  # hidden by read_only=true
        assert "list_usb_hubs" not in q_names  # hidden by toolsets=core,replay
    finally:
        _restore_scope(server, saved)

    # Mode D: Scoped bearer token cannot be widened by query params
    scoped_token = AccessToken(
        token="t" * 40, client_id="ci-ro", scopes=["read_only", "toolset:core"]
    )
    monkeypatch.setattr(toolsets, "get_access_token", lambda: scoped_token)
    monkeypatch.setattr(
        toolsets,
        "get_http_request",
        lambda: SimpleNamespace(query_params={"toolsets": "all", "read_only": "false"}),
    )
    saved = _set_scope(server, {toolsets.TOOLSETS_ENV: "all"})
    try:
        tok_tools = _list_wire_tools(server.app)
        tok_names = {t["name"] for t in tok_tools}
        assert {toolsets.toolset_of(n) for n in tok_names} == {"core"}
        assert all(t["annotations"]["readOnlyHint"] is True for t in tok_tools)
        assert "send_text" not in tok_names
        assert "get_replay_status" not in tok_names
    finally:
        _restore_scope(server, saved)


def test_dynamic_instructions_never_mention_hidden_tools(server) -> None:
    saved = _set_scope(server, {toolsets.READ_ONLY_ENV: "1"})
    try:
        visible = asyncio.run(server.app.list_tools())
        instr = toolsets.build_instructions(visible)
    finally:
        _restore_scope(server, saved)

    assert "read-only" in instr
    for hidden_tool in ("send_text", "set_config", "control_device_power", "start_replay"):
        assert hidden_tool not in instr, (
            f"hidden tool {hidden_tool} leaked into instructions: {instr}"
        )


def test_response_size_cap_and_null_stripping(server, monkeypatch) -> None:
    # Return a huge node DB (~200KB) with null boilerplate and verify capping + null stripping.
    huge_nodes = [
        {
            "node_num": i,
            "user": {
                "long_name": f"Node-{i}-" + ("x" * 120),
                "short_name": f"N{i % 99}",
                "role": None,
            },
            "position": None,
            "snr": None,
            "rssi": None,
            "battery_level": None,
        }
        for i in range(400)
    ]
    monkeypatch.setattr(server.info, "list_nodes", lambda port=None, timeout_s=8.0: huge_nodes)

    saved = _set_scope(server, {})
    try:
        res = _call(server.app, "list_nodes", {"limit": 400})
    finally:
        _restore_scope(server, saved)

    assert res.is_error is False
    raw_text = res.content[0].text
    assert len(raw_text.encode("utf-8")) <= mcp_guards.MAX_RESPONSE_BYTES
    parsed = json.loads(raw_text)
    assert parsed.get("truncated") is True
    # Ensure null fields were stripped inside kept nodes
    first_node = parsed["nodes"][0]
    assert "position" not in first_node and "snr" not in first_node


def test_unknown_toolset_token_scope_leaves_empty_ceiling(server, monkeypatch) -> None:
    """A token with an unrecognized `toolset:` scope must never bypass authorization."""
    bad_token = AccessToken(token="z" * 40, client_id="typo", scopes=["toolset:replaay"])
    monkeypatch.setattr(toolsets, "get_access_token", lambda: bad_token)
    monkeypatch.setattr(
        toolsets,
        "get_http_request",
        lambda: SimpleNamespace(query_params={"toolsets": "all"}),
    )
    saved = _set_scope(server, {})
    try:
        assert _list_wire_tools(server.app) == []
        assert _call(server.app, "list_devices", {}).is_error is True
        assert _call(server.app, "get_replay_status", {}).is_error is True
    finally:
        _restore_scope(server, saved)


def test_cap_payload_strict_bytes_and_preserves_empty_dicts_and_marker_data() -> None:
    # 1. Escaping bomb: 12,000 backslashes must never exceed max_bytes after final JSON encoding
    bomb = {"events": [{"ts": 1.0, "data": {"sample": "\\" * 12_000}}]}
    capped_bomb = mcp_guards.cap_payload(bomb, max_bytes=4096)
    assert len(json.dumps(capped_bomb, separators=(",", ":")).encode("utf-8")) <= 4096

    # 2. Oversized first list item must not bypass cap
    huge_list = [{"blob": "x" * 10_000}, {"blob": "small"}]
    capped_list = mcp_guards.cap_payload(huge_list, max_bytes=2048)
    assert len(json.dumps(capped_list, separators=(",", ":")).encode("utf-8")) <= 2048

    # 3. Multibyte UTF-8 plain text capped by UTF-8 bytes
    capped_str = mcp_guards.cap_payload("€" * 5000, max_bytes=1024)
    assert isinstance(capped_str, str)
    assert len(capped_str.encode("utf-8")) <= 1024

    # 4. Empty change maps and caller-owned marker `data` nulls are preserved
    diff_res = mcp_guards.strip_nulls(
        {"changed": {}, "added": {}, "removed": {}, "identical": True, "unused": None}
    )
    assert diff_res == {"changed": {}, "added": {}, "removed": {}, "identical": True}

    marker_res = mcp_guards.strip_nulls(
        {"label": "m", "note": None, "data": {"reading": None, "valid": False}}
    )
    assert "note" not in marker_res
    assert marker_res["data"] == {"reading": None, "valid": False}


def test_vanity_key_containment_and_ble_job_kind_isolation(server, monkeypatch, tmp_path) -> None:
    from fastmcp.exceptions import ToolError

    from meshtastic_mcp import jobs, vanity

    sk_hex = "40" + "11" * 30 + "40"
    desc = vanity.describe_key(sk_hex)
    fake_hit = {
        **desc,
        "private_key_hex": sk_hex,
        "private_key_b64": "fake-b64-secret",
        "verified": True,
    }
    monkeypatch.setattr(
        vanity,
        "grind_poll",
        lambda jid, tail_lines=12: {
            "job_id": jid,
            "status": "done",
            "hits": [fake_hit],
            "log_tail": [f"private_key_hex={sk_hex}"],
        },
    )
    monkeypatch.setattr(
        vanity,
        "grind_stop",
        lambda jid: {
            "job_id": jid,
            "stopped": True,
            "hits": [fake_hit],
            "log_tail": [f"private_key_hex={sk_hex}"],
        },
    )
    monkeypatch.setattr(jobs, "state_of", lambda jid: {"kind": "vanity-grinds"})

    # Preview and stop must strip private_key_hex, private_key_b64, and log_tail
    prev = server.preview_vanity_identity(job_id="v1")
    assert "log_tail" not in prev
    assert "private_key_hex" not in prev["hits"][0]
    assert "private_key_b64" not in prev["hits"][0]
    assert prev["hits"][0]["node_id"] == desc["node_id"]

    stopped = server.stop_vanity_grind("v1")
    assert "log_tail" not in stopped
    assert "private_key_hex" not in stopped["hits"][0]

    # apply_vanity_identity loads private_key_hex from grind hit without KeyError
    # and binds confirmation to the derived public node_id/public_key_b64 (never the secret)
    applied: list[str] = []
    seen_gates: list[str] = []
    monkeypatch.setattr(
        vanity,
        "apply_key",
        lambda **k: applied.append(k["private_key"]) or {"ok": True},
    )
    from meshtastic_mcp import confirm as confirm_mod

    async def fake_gate(_ctx, action: str, _confirm: bool = False, **_kwargs) -> None:
        seen_gates.append(action)

    monkeypatch.setattr(confirm_mod, "gate", fake_gate)
    asyncio.run(server.apply_vanity_identity(None, job_id="v1", confirm=True))  # type: ignore[arg-type]
    assert applied == [sk_hex]
    assert desc["node_id"] in seen_gates[-1]
    assert desc["public_key_b64"] in seen_gates[-1]
    assert sk_hex not in seen_gates[-1]

    # Swapping a key file changes the confirmation binding
    key_file = tmp_path / "swap.key"
    key_file.write_text(f"{sk_hex}\n", encoding="utf-8")
    asyncio.run(server.apply_vanity_identity(None, key_file=str(key_file), confirm=True))  # type: ignore[arg-type]
    sk_hex_2 = "40" + "22" * 30 + "40"
    desc_2 = vanity.describe_key(sk_hex_2)
    key_file.write_text(f"{sk_hex_2}\n", encoding="utf-8")
    asyncio.run(server.apply_vanity_identity(None, key_file=str(key_file), confirm=True))  # type: ignore[arg-type]
    assert desc["node_id"] in seen_gates[-2]
    assert desc_2["node_id"] in seen_gates[-1]
    assert seen_gates[-1] != seen_gates[-2]

    # Empty key file must raise ToolError (not IndexError)
    empty = tmp_path / "empty.key"
    empty.write_text("   \n", encoding="utf-8")
    with pytest.raises(ToolError, match="empty"):
        server.preview_vanity_identity(key_file=str(empty))

    # BLE status must reject non-BLE job kinds (e.g., vanity-grinds)
    with pytest.raises(ToolError, match="Unknown ble-captures job_id"):
        server.get_ble_sniffer_status(job_id="v1")


def test_firmware_rejects_dropped_build_flags_and_core_coerces_bool_strings(
    server, monkeypatch
) -> None:
    from fastmcp.exceptions import ToolError

    # flash_firmware must reject build_flags for erase/update modes
    with pytest.raises(ToolError, match="build_flags"):
        asyncio.run(
            server.flash_firmware(
                None,  # type: ignore[arg-type]
                env="tbeam",
                port="/dev/ttyFAKE0",
                mode="update",
                build_flags={"DEBUG_HEAP": 1},
                confirm=True,
            )
        )

    # set_config must coerce "false" -> False (not bool("false") == True)
    seen: list[bool] = []
    monkeypatch.setattr(
        server.admin,
        "set_debug_log_api",
        lambda enabled, port=None: (
            seen.append(enabled) or {"ok": True, "debug_log_api_enabled": enabled}
        ),
    )
    out = server.set_config("security.debug_log_api_enabled", "false")
    assert seen == [False] and out["debug_log_api_enabled"] is False


def test_replay_validates_options_and_forwards_traceroute_fields(server, monkeypatch) -> None:
    from fastmcp.exceptions import ToolError

    with pytest.raises(ToolError, match="hold"):
        server.start_replay(options={"hold": "false"})
    with pytest.raises(ToolError, match="clock_anchor"):
        server.start_replay(options={"clock_anchor": "not-an-int"})

    captured: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "meshtastic_mcp.tools.replay.replay_build.from_kind",
        lambda kind, args, from_node, to_node: (
            captured.append({"kind": kind, "args": args, "from": from_node, "to": to_node})
            or object()
        ),
    )
    monkeypatch.setattr(
        "meshtastic_mcp.tools.replay.get_replay_manager",
        lambda: SimpleNamespace(inject=lambda sid, pkts, **kw: {"id": sid, "queued": len(pkts)}),
    )
    server.inject_replay_packet(
        "s1",
        "traceroute",
        payload={"destination_node": 99, "request_id": 777},
        from_node=11,
        to_node=22,
    )
    assert captured[0]["args"]["request_id"] == 777
    assert captured[0]["to"] == 22


def test_instructions_only_mention_confirm_for_tools_that_accept_it(server) -> None:
    saved = _set_scope(server, {})
    try:
        visible = asyncio.run(server.app.list_tools())
        instr = toolsets.build_instructions(visible)
    finally:
        _restore_scope(server, saved)
    assert "`control_device_power`" in instr
    assert "`export_recorder`" not in instr


def test_stdio_live_handshake_instructions_and_tools_list(tmp_path) -> None:
    """Spawn the real stdio MCP server and verify initialize instructions + tools/list wire JSON."""
    env = os.environ.copy()
    env["FASTMCP_CHECK_FOR_UPDATES"] = "off"
    env["HOME"] = str(tmp_path)
    env.pop(toolsets.TOOLSETS_ENV, None)
    env.pop(toolsets.READ_ONLY_ENV, None)

    proc = subprocess.Popen(
        [sys.executable, "-m", "meshtastic_mcp"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        text=True,
    )
    assert proc.stdin and proc.stdout
    try:
        proc.stdin.write(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "contract-test", "version": "1.0"},
                    },
                }
            )
            + "\n"
        )
        proc.stdin.flush()
        init_msg = json.loads(proc.stdout.readline())
        instr = init_msg["result"].get("instructions") or ""
        assert "core" in instr and "list_devices" in instr
        assert "start_replay" not in instr

        proc.stdin.write(
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n"
        )
        proc.stdin.write(
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}) + "\n"
        )
        proc.stdin.flush()
        tools_msg = json.loads(proc.stdout.readline())
        tools = tools_msg["result"]["tools"]
        assert len(tools) == 18
        assert len(json.dumps({"tools": tools}, separators=(",", ":"))) / 4 < 6000
    finally:
        proc.stdin.close()
        proc.terminate()
        proc.wait(timeout=5)
