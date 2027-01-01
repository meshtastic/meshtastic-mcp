# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Recorder, hub, UF2 and screen results name their fields, and what the code returns fits them.

The client validates each structured result against the tool's schema, so a wrong type is an
error here. The hardware is faked below the code that builds the result.
"""

from __future__ import annotations

import asyncio
import base64
import json
from types import SimpleNamespace

import pytest
from fastmcp import Client

from meshtastic_mcp import toolsets

INFO_UF2 = "UF2 Bootloader 2.6.0 lib/nrfx\nModel: T-Echo\nBoard-ID: nRF52840-TEcho-v1\n"
UHUBCTL = """\
Current status for hub 1-1.3 [2109:2817 VIA Labs, Inc. USB2.0 Hub, USB 2.10, 4 ports, ppps]
  Port 1: 0503 power highspeed enable connect [239a:8029 RAKwireless WisCore RAK4631]
  Port 2: 0100 power
"""


@pytest.fixture(scope="module")
def server():
    from meshtastic_mcp import server as server_mod

    return server_mod


def _call(server, name: str, args: dict | None = None):
    async def run():
        async with Client(server.app) as client:
            return await client.call_tool(name, args or {}, raise_on_error=False)

    result = asyncio.run(run())
    assert result.is_error is False, result.content
    return result


def test_no_default_tool_publishes_an_empty_schema(server) -> None:
    async def run():
        async with Client(server.app) as client:
            return await client.list_tools()

    def fields(schema: dict) -> dict:
        if set(schema.get("properties", {})) == {"result"}:
            schema = schema["properties"]["result"]
        return schema.get("items", schema)

    default = toolsets.default_toolsets()
    empty = [
        t.name
        for t in asyncio.run(run())
        if toolsets.toolset_of(t.name) in default
        and not {"properties", "$ref", "anyOf"} & set(fields(t.output_schema or {}))
    ]
    assert empty == []


def test_recorder_results_fit(server, monkeypatch, tmp_path) -> None:
    from meshtastic_mcp import log_query
    from meshtastic_mcp.recorder.recorder import Recorder
    from meshtastic_mcp.tools import core

    recorder = Recorder(base_dir=tmp_path / "rec")
    monkeypatch.setattr(core, "get_recorder", lambda: recorder)
    monkeypatch.setattr(log_query, "get_recorder", lambda: recorder)
    assert _call(server, "recorder_status").structured_content["started_at"] is None
    recorder.start()
    try:
        _call(server, "mark_event", {"label": "x"})
        assert _call(server, "recorder_status").structured_content["files"]["events"]["lines"]
        _call(server, "recorder_pause")
        _call(server, "recorder_resume")
        out = {"start": "-1h", "end": "now", "dest_dir": str(tmp_path / "out")}
        assert _call(server, "recorder_export", out).structured_content["paths"]["events_count"]
    finally:
        recorder.stop()


def test_hub_results_fit(server, monkeypatch) -> None:
    from meshtastic_mcp import uhubctl

    monkeypatch.setattr(uhubctl, "_IS_WINDOWS", False)
    monkeypatch.setattr(
        uhubctl,
        "_run_uhubctl",
        lambda *a, **k: {"exit_code": 0, "stdout": UHUBCTL, "duration_s": 0.2},
    )
    hub = _call(server, "uhubctl_list").structured_content["result"][0]
    assert [p["device_vid"] for p in hub["ports"]] == [0x239A, None]
    target = {"location": "1-1.3", "port": 2, "confirm": True}
    _call(server, "uhubctl_power", {**target, "action": "on"})
    _call(server, "uhubctl_cycle", target)


def test_uf2_drive_results_fit(server, monkeypatch, tmp_path) -> None:
    from meshtastic_mcp import config, nrf52_bootloader

    drive = tmp_path / "TECHOBOOT"
    drive.mkdir()
    (drive / "INFO_UF2.TXT").write_text(INFO_UF2)
    (drive / "CURRENT.UF2").write_bytes(nrf52_bootloader.factory_erase_uf2_bytes())
    find = nrf52_bootloader.find_uf2_drives
    monkeypatch.setattr(
        nrf52_bootloader, "find_uf2_drives", lambda *a, **k: find(roots=[tmp_path], mounts="")
    )
    monkeypatch.setattr(config, "mcp_data_dir", lambda: tmp_path / "data")
    info = _call(server, "nrf52_bootloader_info").structured_content
    assert info["drives"][0]["info"]["board_id"] == "nRF52840-TEcho-v1"
    _call(server, "nrf52_mount_uf2")
    assert _call(server, "nrf52_backup_firmware").structured_content["ok"]


def _pictures(result) -> list[bytes]:
    return [base64.b64decode(c.data) for c in result.content if c.type == "image"]


def test_a_camera_frame_is_a_picture_not_text(server, monkeypatch) -> None:
    from meshtastic_mcp import camera

    frame = camera.NullBackend().capture()
    webcam = SimpleNamespace(name="webcam", capture=lambda: frame, close=lambda: None)
    monkeypatch.setattr(camera, "get_camera", lambda role=None: webcam)
    monkeypatch.setenv("MESHTASTIC_MCP_TOOLSETS", "all")
    result = asyncio.run(server.app.local_provider.get_tool("capture_screen")).fn(ocr=False)
    assert _pictures(result) == [frame]
    assert result.structured_content is None
    assert json.loads(result.content[0].text) == {"backend": "webcam", "bytes": len(frame)}


def test_no_camera_means_no_picture_and_no_ocr(server, monkeypatch) -> None:
    from meshtastic_mcp import ocr

    monkeypatch.setenv("MESHTASTIC_UI_CAMERA_BACKEND", "null")
    monkeypatch.setenv("MESHTASTIC_MCP_TOOLSETS", "all")
    monkeypatch.setattr(ocr, "ocr_text", lambda png: pytest.fail("ran OCR on no frame"))
    result = _call(server, "capture_screen")
    assert _pictures(result) == []
    assert json.loads(result.content[0].text)["backend"] == "null"
