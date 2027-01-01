# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only
"""Install irreversibility, vendor prompt targets and the serial_open startup check."""

from __future__ import annotations

import asyncio
import os
import struct

import pytest
from fastmcp import Client, FastMCP
from mcp.types import ElicitResult

from meshtastic_mcp import config, confirm, connection, hw_tools, nrf52_bootloader, registry
from meshtastic_mcp.tools import hardware
from tests.unit._tool_fns import tool_fn

PORT = "/dev/ttyACM9"


def _uf2(family: int, addr: int) -> bytes:
    # One UF2 block: magic0, magic1, flags (family id present), address, payload size 256, block
    # 0 of 1, family; 476 data bytes; final magic. Layout from the UF2 spec.
    head = struct.pack("<8I", 0x0A324655, 0x9E5D5157, 0x2000, addr, 256, 0, 1, family)
    return head + bytes(476) + struct.pack("<I", 0x0AB16F30)


@pytest.fixture
def installs(monkeypatch, tmp_path):
    monkeypatch.setenv("MESHTASTIC_MCP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv(confirm.POLICY_ENV, "human")
    ran: list[str] = []

    def fake(port, source, erase, userprefs, build_flags):
        ran.append(port)
        return {"exit_code": 0, "method": "fake"}

    monkeypatch.setattr(hardware, "_install", fake)
    monkeypatch.setattr(connection, "resolve_port", lambda p: {"rak4631-1a2b": PORT}.get(p, p))
    return ran


def _call_install(args):
    app = FastMCP("t")
    tool = tool_fn("install")
    app.tool()(getattr(tool, "fn", tool))

    async def run():
        # No elicitation handler: a client that cannot ask the human.
        async with Client(app) as client:
            return await client.call_tool("install", args, raise_on_error=False)

    return asyncio.run(run())


def _text(result) -> str:
    return result.content[0].text


def _file(tmp_path, name, data):
    path = tmp_path / name
    path.write_bytes(data)
    return str(path)


@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("update-bootloader.uf2", _uf2(nrf52_bootloader.FAMILY_BOOTLOADER, 0)),
        ("fw.zip", b"x"),
        ("firmware-rak4631-2.8.3.factory.bin", b"x"),
    ],
)
def test_an_agents_confirm_does_not_flash_an_image_that_vendor_calls_irreversible(
    installs, tmp_path, name, data
) -> None:
    result = _call_install(
        {"port": PORT, "source": {"file": _file(tmp_path, name, data)}, "confirm": True}
    )
    assert result.is_error and "cannot be undone" in _text(result)
    assert installs == []


def test_an_application_uf2_still_installs_on_the_agents_confirm(installs, tmp_path) -> None:
    path = _file(tmp_path, "app.uf2", _uf2(nrf52_bootloader.FAMILY_NRF52840_APP, 0x26000))
    result = _call_install({"port": PORT, "source": {"file": path}, "confirm": True})
    assert not result.is_error
    assert installs == [PORT]


@pytest.mark.parametrize("name", ["app.uf2", "fw.zip"])
def test_erase_with_a_file_the_flasher_cannot_erase_for_is_refused_before_asking(
    installs, tmp_path, name
) -> None:
    path = _file(tmp_path, name, _uf2(nrf52_bootloader.FAMILY_NRF52840_APP, 0x26000))
    result = _call_install({"port": PORT, "source": {"file": path}, "erase": True, "confirm": True})
    assert result.is_error and "erase does not apply" in _text(result)
    assert installs == []


@pytest.mark.parametrize(
    ("name", "message"),
    [("missing.uf2", "no file at"), ("bootloader.bin", "not a factory image")],
)
def test_a_file_install_cannot_use_is_refused_before_asking(
    installs, tmp_path, monkeypatch, name, message
) -> None:
    """Regression: these checks ran after the gate, so a person approved an install that then
    failed on the file."""
    path = str(tmp_path / name)
    if name.endswith(".bin"):
        _file(tmp_path, name, b"x")
    asked: list[str] = []

    async def no_gate(ctx, what, **kwargs):
        asked.append(what)

    monkeypatch.setattr(hardware.confirm_mod, "gate", no_gate)
    result = _call_install({"port": PORT, "source": {"file": path}, "confirm": True})
    assert result.is_error and message in _text(result)
    assert asked == []


def test_install_flashes_the_port_a_device_name_resolves_to(installs, tmp_path) -> None:
    path = _file(tmp_path, "app.uf2", _uf2(nrf52_bootloader.FAMILY_NRF52840_APP, 0x26000))
    result = _call_install({"port": "rak4631-1a2b", "source": {"file": path}, "confirm": True})
    assert not result.is_error
    assert installs == [PORT]


# ---- vendor prompts name their target ----------------------------------------------


def _what(fn, *args, **kwargs) -> str:
    with pytest.raises(hw_tools.ConfirmRequired) as exc:
        fn(*args, **kwargs)
    return exc.value.what


def test_an_erase_prompt_names_the_port_so_another_port_is_asked_again() -> None:
    a = _what(hw_tools.esptool_erase_flash, "/dev/ttyUSB0")
    b = _what(hw_tools.esptool_erase_flash, "/dev/ttyUSB1")
    assert "/dev/ttyUSB0" in a and "/dev/ttyUSB1" in b
    assert confirm._binding(a) != confirm._binding(b)


def test_a_raw_prompt_names_the_arguments_and_port() -> None:
    a = _what(hw_tools.esptool_raw, ["write_flash", "0x0", "a.bin"], port="/dev/ttyUSB0")
    b = _what(hw_tools.esptool_raw, ["write_flash", "0x0", "b.bin"], port="/dev/ttyUSB0")
    assert "a.bin" in a and "/dev/ttyUSB0" in a
    assert confirm._binding(a) != confirm._binding(b)


def test_dfu_nrfutil_and_picotool_prompts_name_their_target() -> None:
    assert "/dev/ttyACM1" in _what(hw_tools.nrfutil_dfu, "/dev/ttyACM1", "x.zip")
    assert "--package fw.zip" in _what(
        hw_tools.nrfutil_raw, ["dfu", "serial", "--package", "fw.zip"]
    )
    assert "fw.uf2" in _what(hw_tools.picotool_load, "fw.uf2")
    assert "fw.uf2" in _what(hw_tools.picotool_raw, ["load", "fw.uf2"])


def test_a_remote_admin_prompt_names_the_local_radio_too() -> None:
    seen: list[str] = []

    async def handler(message, response_type, params, context):
        seen.append(message)
        return ElicitResult(action="decline", content=None)

    app = FastMCP("t")
    tool = tool_fn("admin")
    app.tool()(getattr(tool, "fn", tool))

    async def run():
        async with Client(app, elicitation_handler=handler) as client:
            return await client.call_tool(
                "admin",
                {"action": "reboot", "node": "/dev/ttyUSB7", "dest": "!c2c91376"},
                raise_on_error=False,
            )

    assert asyncio.run(run()).is_error
    assert "!c2c91376" in seen[0] and "/dev/ttyUSB7" in seen[0]


# ---- serial_open reports a monitor that dies at open --------------------------------


@pytest.mark.skipif(os.name == "nt", reason="posix")
def test_serial_open_reports_a_monitor_child_that_exits_at_open(monkeypatch, tmp_path) -> None:
    pio = tmp_path / "pio"
    pio.write_text("#!/bin/sh\necho \"Error: could not open port 'COM9': busy\"\nexit 1\n")
    pio.chmod(0o755)
    monkeypatch.setattr(config, "pio_bin", lambda: pio)
    monkeypatch.setattr(config, "firmware_root", lambda: tmp_path)
    with pytest.raises(Exception, match=r"exited at open.*could not open port") as exc:
        fn = tool_fn("serial_open")
        getattr(fn, "fn", fn)(port=str(tmp_path / "tty-x"))
    assert type(exc.value).__name__ == "ToolError"
    assert registry.all_sessions() == []


@pytest.mark.skipif(os.name == "nt", reason="posix")
def test_serial_open_keeps_a_monitor_child_that_is_still_running(monkeypatch, tmp_path) -> None:
    pio = tmp_path / "pio"
    pio.write_text("#!/bin/sh\necho started\nsleep 30\n")
    pio.chmod(0o755)
    monkeypatch.setattr(config, "pio_bin", lambda: pio)
    monkeypatch.setattr(config, "firmware_root", lambda: tmp_path)
    fn = tool_fn("serial_open")
    fn = getattr(fn, "fn", fn)
    result = fn(port=str(tmp_path / "tty-y"))
    try:
        assert registry.get_session(result["session_id"])
    finally:
        from meshtastic_mcp import serial_session

        session = registry.remove_session(result["session_id"])
        assert session is not None
        serial_session.close_session(session)
