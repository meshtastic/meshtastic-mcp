# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Hardware tools: serial sessions, USB power, bootloaders, vendor flash tools, and camera."""

from __future__ import annotations

import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any, Literal, cast

from fastmcp import Context
from fastmcp.exceptions import ToolError

from .. import (
    admin,
    config,
    connection,
    flash,
    hw_tools,
    nrf52_bootloader,
    registry,
    serial_session,
)
from .. import confirm as confirm_mod
from .. import tasks as tasks_mod
from ._app import app
from ._shared import _confirmed_hw_call, _off_loop, _run_job

_SD_APP_START = {"S140 6.1.1": 0x26000, "S140 7.3.0": 0x27000}
_BY_ID_SERIAL = re.compile(r"_([0-9A-Fa-f]{8,})-if\d+$")


def _uf2_drive(port: str | None) -> dict[str, Any]:
    drives = nrf52_bootloader.find_uf2_drives().get("drives", [])
    if port is None:
        if len(drives) == 1:
            return drives[0]
        if not drives:
            raise ToolError(
                "no UF2 drive is mounted; enter UF2 mode via trigger_bootloader(mode='nrf52_uf2')"
            )
        raise ToolError(
            f"{len(drives)} UF2 drives are mounted; pass `port` "
            "(inspect_chip(backend='nrf52') lists them)"
        )
    serial = None
    if not os.path.exists(port):
        m = _BY_ID_SERIAL.search(os.path.basename(port))
        serial = m.group(1) if m else None
    match = nrf52_bootloader.find_drive_for_port(
        port=None if serial else port, serial_number=serial, drives=drives
    )
    if not match.get("ok"):
        reason = match.get("error") or f"no mounted UF2 drive belongs to {port}"
        raise ToolError(f"{reason}. Ensure the board is in UF2 mode with its drive mounted.")
    return cast(dict[str, Any], match["drive"])


def _wait_for_uf2_drive(port: str, timeout_s: float = 15.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            return _uf2_drive(port)
        except ToolError:
            if time.monotonic() > deadline:
                raise
        time.sleep(0.5)


def _check_softdevice(drive: dict[str, Any], uf2_path: str) -> dict[str, Any]:
    image = nrf52_bootloader.uf2_file_info(uf2_path)
    softdevice = (drive.get("info") or {}).get("softdevice")
    start = _SD_APP_START.get(softdevice or "")
    target = image.get("target_start")
    if start is not None and target is not None and int(str(target), 16) != start:
        raise ToolError(
            f"{os.path.basename(uf2_path)} starts at {target}, but this board's {softdevice} "
            f"application starts at 0x{start:05X}."
        )
    return image


def _uf2_result(res: dict[str, Any]) -> dict[str, Any]:
    ok = res.get("ok") and res.get("outcome") == "detached"
    return {**res, "exit_code": 0 if ok else 1, "stderr_tail": "" if ok else str(res)}


def _resolve_uhubctl_target(
    location: str | None, port: int | None, role: str | None
) -> tuple[str, int]:
    from .. import uhubctl as uhubctl_mod

    if role is not None:
        if location is not None or port is not None:
            raise ValueError("pass either `role` OR (`location` + `port`), not both")
        return uhubctl_mod.resolve_target(role)
    if location is None or port is None:
        raise ValueError("must pass `role` or both `location` and `port`")
    return (location, int(port))


# ---------- Hardware reads -------------------------------------------------


@app.tool()
def list_usb_hubs() -> list[dict[str, Any]]:
    """List USB hubs and per-port attachments (uhubctl/vhfilter) before power switching."""
    from .. import uhubctl as uhubctl_mod

    return uhubctl_mod.list_hubs()


@app.tool()
def inspect_chip(
    backend: Literal["esptool", "picotool", "nrf52"],
    port: str | None = None,
) -> dict[str, Any]:
    """Read chip or bootloader info via `esptool`, `picotool` (BOOTSEL), or `nrf52` UF2 drive."""
    if backend == "esptool":
        if not port:
            raise ValueError("`port` is required for backend='esptool'")
        return hw_tools.esptool_chip_info(port)
    if backend == "picotool":
        return hw_tools.picotool_info(port=port)
    if port is not None:
        return {"drive": _uf2_drive(port)}
    return nrf52_bootloader.find_uf2_drives()


@app.tool()
def read_serial_session(
    session_id: str | None = None,
    max_lines: int = 200,
    since_cursor: int | None = None,
) -> dict[str, Any]:
    """Read buffered lines from a serial session, or omit `session_id` to list active sessions."""
    if session_id is None:
        return {"sessions": [serial_session.session_summary(s) for s in registry.all_sessions()]}
    session = registry.get_session(session_id)
    return serial_session.read_session(session, max_lines=max_lines, since_cursor=since_cursor)


@app.tool()
def capture_screen_camera(role: str | None = None, ocr: bool = True) -> dict[str, Any]:
    """Capture a USB webcam frame pointed at a device screen, with optional OCR."""
    import base64

    from .. import camera as camera_mod

    cam = camera_mod.get_camera(role)
    try:
        png = cam.capture()
    finally:
        cam.close()

    result: dict[str, Any] = {
        "backend": cam.name,
        "bytes": len(png),
        "image_base64": base64.b64encode(png).decode("ascii"),
    }
    if ocr:
        from .. import ocr as ocr_mod

        result["ocr_backend"] = ocr_mod.backend_name()
        result["ocr_text"] = ocr_mod.ocr_text(png)
    return result


# ---------- Serial & backup writes (non-destructive) -----------------------


@app.tool()
def open_serial_session(
    port: str,
    baud: int = 115200,
    env: str | None = None,
    filters: list[str] | None = None,
) -> dict[str, Any]:
    """Open an exclusive serial monitor session on `port`; release with `close_serial_session`."""
    lock = registry.port_lock(port)
    if not lock.acquire(blocking=False):
        raise connection.ConnectionError(f"Port {port} is busy; retry shortly.")
    try:
        active = registry.active_session_for_port(port)
        if active is not None:
            raise connection.ConnectionError(
                f"Port {port} is held by serial session {active.id}; close it first."
            )
        session = serial_session.open_session(port=port, baud=baud, env=env, filters=filters)
        registry.register_session(session)
    finally:
        lock.release()
    return {
        "session_id": session.id,
        "resolved_baud": session.baud,
        "resolved_filters": session.filters,
        "env": session.env,
    }


@app.tool()
def close_serial_session(session_id: str) -> dict[str, Any]:
    """Close an open serial monitor session and release its port lock."""
    session = registry.remove_session(session_id)
    if session is None:
        return {"ok": False, "reason": f"Unknown session_id {session_id!r}"}
    serial_session.close_session(session)
    return {"ok": True}


@app.tool()
async def backup_nrf52_firmware(port: str | None = None) -> dict[str, Any]:
    """Copy `CURRENT.UF2` off a mounted nRF52 UF2 drive into the host backup directory."""
    drive = await _off_loop(lambda: _uf2_drive(port))
    dest = config.mcp_data_dir() / "uf2-backups"
    result = await _off_loop(lambda: nrf52_bootloader.backup_current_uf2(drive, dest))
    if not result.get("ok"):
        raise ToolError(f"backup of {drive.get('label')} failed: {result.get('error') or result}")
    return cast(dict[str, Any], result)


# ---------- Destructive hardware operations --------------------------------


@app.tool()
async def control_usb_power(
    ctx: Context,
    action: Literal["on", "off", "cycle"],
    location: str | None = None,
    port: int | None = None,
    role: str | None = None,
    delay_s: int = 2,
    confirm: bool = False,
) -> dict[str, Any]:
    """Switch or power-cycle a smart USB hub port by (`location`, `port`) or `role`.

    `off` and `cycle` require `confirm=True`; `delay_s` (0..60) applies to `cycle`.
    """
    from .. import uhubctl as uhubctl_mod

    loc, p = _resolve_uhubctl_target(location, port, role)
    if action == "on":
        return cast(dict[str, Any], await _off_loop(lambda: uhubctl_mod.power_on(loc, p)))
    if action == "off":
        pending = await confirm_mod.gate(ctx, f"cut power to USB hub port {loc}:{p}", confirm)
        if pending is not None:
            return cast(dict[str, Any], pending)
        return cast(dict[str, Any], await _off_loop(lambda: uhubctl_mod.power_off(loc, p)))
    if delay_s < 0 or delay_s > 60:
        raise ValueError(f"delay_s must be 0..60, got {delay_s}")
    pending = await confirm_mod.gate(ctx, f"power-cycle USB hub port {loc}:{p}", confirm)
    if pending is not None:
        return cast(dict[str, Any], pending)
    return cast(dict[str, Any], await _off_loop(lambda: uhubctl_mod.cycle(loc, p, delay_s=delay_s)))


@app.tool()
async def trigger_bootloader(
    ctx: Context,
    mode: Literal["touch_1200bps", "nrf52_uf2"],
    port: str | None = None,
    settle_ms: int = 250,
    confirm: bool = False,
) -> dict[str, Any]:
    """Reboot a board into bootloader mode via 1200-baud touch or nRF52 UF2 API request."""
    if mode == "touch_1200bps":
        if not port:
            raise ValueError("`port` is required for mode='touch_1200bps'")
        pending = await confirm_mod.gate(ctx, f"1200bps bootloader touch on {port}", confirm)
        if pending is not None:
            return cast(dict[str, Any], pending)
        return cast(
            dict[str, Any],
            await _off_loop(lambda: flash.touch_1200bps(port, settle_ms=settle_ms)),
        )
    pending = await confirm_mod.gate(
        ctx, f"reboot {port or 'the default port'} into UF2 bootloader", confirm
    )
    if pending is not None:
        return cast(dict[str, Any], pending)
    resolved = connection.resolve_port(port)

    def _enter() -> dict[str, Any]:
        sent = admin.enter_uf2_mode(port=resolved, confirm=True)
        return {**sent, "drive": _wait_for_uf2_drive(resolved)}

    return cast(dict[str, Any], await _off_loop(_enter))


@app.tool(**tasks_mod.task_kwargs())
async def flash_hardware_image(
    ctx: Context,
    backend: Literal["nrf52_uf2", "nrfutil_dfu", "picotool"],
    image_path: str,
    port: str | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    """Flash a prebuilt `.uf2` or DFU `.zip` image directly to hardware (`confirm=True`).

    `nrfutil_dfu` auto-touches 1200 baud only with `adafruit-nrfutil`. `nrf52_uf2` writes
    continue if canceled — follow logged `job_id` via `poll_firmware_job`.
    """
    if backend == "nrfutil_dfu":
        if not port:
            raise ValueError("`port` is required for backend='nrfutil_dfu'")
        return await _confirmed_hw_call(
            ctx, lambda c: hw_tools.nrfutil_dfu(port, image_path, confirm=c), confirm
        )
    if backend == "picotool":
        return await _confirmed_hw_call(
            ctx, lambda c: hw_tools.picotool_load(image_path, confirm=c), confirm
        )
    drive = await _off_loop(lambda: _uf2_drive(port))
    image = await _off_loop(lambda: _check_softdevice(drive, image_path))
    pending = await confirm_mod.gate(
        ctx,
        f"flash {os.path.basename(image_path)} onto {drive.get('label')} at {drive.get('mount')}",
        confirm,
    )
    if pending is not None:
        return cast(dict[str, Any], pending)
    result = await _run_job(
        ctx,
        "flashes",
        str(drive.get("label")),
        lambda: _uf2_result(nrf52_bootloader.flash_uf2(drive, image_path, timeout_s=60)),
        poll_tool=None,
    )
    return {**result, "image": image}


@app.tool()
async def erase_hardware_flash(
    ctx: Context,
    backend: Literal["esptool", "nrf52"],
    port: str | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    """Irreversibly erase flash (`esptool` full chip) or saved data (`nrf52` UF2 factory erase)."""
    if backend == "esptool":
        if not port:
            raise ValueError("`port` is required for backend='esptool'")
        return await _confirmed_hw_call(
            ctx, lambda c: hw_tools.esptool_erase_flash(port, confirm=c), confirm
        )
    drive = await _off_loop(lambda: _uf2_drive(port))
    if not ((drive.get("info") or {}).get("factory_erase") or {}).get("supported"):
        version = (drive.get("info") or {}).get("bootloader_version")
        raise ToolError(
            f"bootloader {version} on {drive.get('label')} does not support UF2 factory erase"
        )
    pending = await confirm_mod.gate(
        ctx,
        f"erase all saved data (config, node DB, keys) on {drive.get('label')}",
        confirm,
        irreversible=True,
    )
    if pending is not None:
        return cast(dict[str, Any], pending)

    def _erase() -> dict[str, Any]:
        with tempfile.TemporaryDirectory() as tmp:
            erase = Path(tmp) / "meshtastic_factory_erase.uf2"
            erase.write_bytes(nrf52_bootloader.factory_erase_uf2_bytes())
            return nrf52_bootloader.factory_erase(drive, erase)

    result = await _off_loop(_erase)
    if not result.get("ok"):
        raise ToolError(f"factory erase failed: {result.get('error') or result}")
    return cast(dict[str, Any], result)


@app.tool()
async def run_vendor_tool(
    ctx: Context,
    tool: Literal["esptool", "nrfutil", "picotool"],
    args: list[str],
    port: str | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    """Run trusted raw arguments on `esptool`, `nrfutil`, or `picotool`. Destructive ops ask."""
    if tool == "esptool":
        return await _confirmed_hw_call(
            ctx, lambda c: hw_tools.esptool_raw(args, port=port, confirm=c), confirm
        )
    if tool == "nrfutil":
        return await _confirmed_hw_call(
            ctx, lambda c: hw_tools.nrfutil_raw(args, confirm=c), confirm
        )
    return await _confirmed_hw_call(ctx, lambda c: hw_tools.picotool_raw(args, confirm=c), confirm)
