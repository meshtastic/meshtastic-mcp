# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Hardware tools: serial sessions, USB power, vendor flash tools, nRF52 UF2 and the webcam."""

from __future__ import annotations

import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any, cast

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
from ..schemas import SerialCloseResult
from ._app import app
from ._shared import _confirmed_hw_call, _off_loop, _run_job


@app.tool()
def touch_1200bps(port: str, settle_ms: int = 250) -> dict[str, Any]:
    """Open and close `port` at 1200 baud (dropping DTR on nRF52) to enter USB bootloader mode.

    Reboots without erasing and reports `{ok, former_port, new_port, new_port_vid_pid, ...}`.

    Args:
        port: The board's serial port.
        settle_ms: Milliseconds to hold the port open at 1200 baud before closing it.
    """
    return flash.touch_1200bps(port, settle_ms=settle_ms)


# ---------- Serial log sessions -------------------------------------------


@app.tool()
def serial_open(
    port: str,
    baud: int = 115200,
    env: str | None = None,
    filters: list[str] | None = None,
) -> dict[str, Any]:
    """Open an exclusive `pio device monitor` (or pyserial on Windows) session reading `port`.

    Holds `port` until `serial_close` (admin tools cannot use it meanwhile). Returns
    `{session_id, resolved_baud, resolved_filters, env}`.

    Args:
        port: The serial port to read.
        baud: Line speed, used without `env`.
        env: A PlatformIO env whose `monitor_speed` and `monitor_filters` pio takes from
            platformio.ini, which turns on the ESP32 exception decoders for firmware
            debugging.
        filters: Monitor filters, used without `env`: default ["direct"]; others are time,
            hexlify, esp32_exception_decoder, esp32_c3_exception_decoder, log2file.
    """
    # Enforce the exclusive-port invariant atomically. The admin path
    # (connection.connect) already checks active_session_for_port + holds
    # port_lock; mirror that here so two concurrent serial_open calls (or a
    # serial_open racing an admin connect) can't both own `port`. The lock is
    # held only across the check + spawn + register; the running monitor's
    # ongoing ownership is then tracked via the registry session.
    lock = registry.port_lock(port)
    if not lock.acquire(blocking=False):
        raise connection.ConnectionError(
            f"Port {port} is busy — another device operation is in flight. Retry shortly."
        )
    try:
        active = registry.active_session_for_port(port)
        if active is not None:
            raise connection.ConnectionError(
                f"Port {port} is held by serial session {active.id}. Call `serial_close` first."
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
def serial_read(
    session_id: str,
    max_lines: int = 200,
    since_cursor: int | None = None,
) -> dict[str, Any]:
    """Read buffered lines from a serial monitor session.

    Returns `{lines, new_cursor, eof, dropped}`. `dropped` counts lines that aged out of
    the 10k-line ring buffer between reads, so a value > 0 means you missed data.

    Args:
        session_id: Id from `serial_open`.
        max_lines: Cap on the lines returned.
        since_cursor: Omit to get everything since your last `serial_read` (an advancing
            cursor). Pass `since_cursor=N` to re-read from a specific point, or
            `since_cursor=0` to read from the start of the in-memory buffer.
    """
    session = registry.get_session(session_id)
    return serial_session.read_session(session, max_lines=max_lines, since_cursor=since_cursor)


@app.tool()
def serial_list() -> list[dict[str, Any]]:
    """List all active serial monitor sessions."""
    return [serial_session.session_summary(s) for s in registry.all_sessions()]


@app.tool()
def serial_close(session_id: str) -> SerialCloseResult:
    """Terminate a serial monitor session and free its port.

    Returns `{ok: true}` on success, or `{ok: false, reason}` if the session is unknown.

    Args:
        session_id: Id from `serial_open`.
    """
    session = registry.remove_session(session_id)
    if session is None:
        return {"ok": False, "reason": f"Unknown session_id {session_id!r}"}
    serial_session.close_session(session)
    return {"ok": True}


@app.tool()
def capture_screen(role: str | None = None, ocr: bool = True) -> dict[str, Any]:
    """Capture a USB webcam frame of a device screen with optional OCR (`[ui]` extra; prefer
    `capture_display`).

    Untrusted screen text. Returns `{backend, bytes, image_base64, ocr_backend?, ocr_text?}`.

    Args:
        role: Which camera, picking `MESHTASTIC_UI_CAMERA_DEVICE_<ROLE>`; omit for the
            default one.
        ocr: Also run OCR on the frame.
    """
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


# ---------- USB power control (uhubctl) -----------------------------------


@app.tool()
def uhubctl_list() -> list[dict[str, Any]]:
    """List smart USB hubs, per-port power capability, and attached VID:PIDs (`uhubctl` / Windows
    `vhfilter`).

    Read-only; pass reported `location` and `port` unchanged to `uhubctl_power` / `uhubctl_cycle`.
    """
    from .. import uhubctl as uhubctl_mod

    return uhubctl_mod.list_hubs()


@app.tool()
async def uhubctl_power(
    ctx: Context,
    action: str,
    location: str | None = None,
    port: int | None = None,
    role: str | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    """Switch a smart USB hub port `on` or `off` (`uhubctl` / `vhfilter`).

    Target by (`location`, `port`) from `uhubctl_list` OR by `role`, never both.
    `action="off"` requires `confirm=True`; `on` does not.

    Args:
        action: `on` or `off`.
        location: The hub location from `uhubctl_list`: uhubctl notation, or a PnP device
            path on Windows.
        port: The port number on that hub.
        role: A device role ("nrf52", "esp32s3"). Role lookup honors
            `MESHTASTIC_UHUBCTL_LOCATION_<ROLE>` + `_PORT_<ROLE>` env vars first, then
            falls back to VID auto-detection.
        confirm: `True` once the user agreed; omitted, a client that can ask prompts the
            human. Only `off` asks.
    """
    from .. import uhubctl as uhubctl_mod

    action_lower = action.lower()
    if action_lower not in {"on", "off"}:
        raise ValueError(f"action must be 'on' or 'off', got {action!r}")
    loc, p = _resolve_uhubctl_target(location, port, role)
    if action_lower == "off":
        pending = await confirm_mod.gate(ctx, f"cut power to the USB hub port {loc}:{p}", confirm)
        if pending is not None:
            return cast(dict[str, Any], pending)
    if action_lower == "on":
        return cast(dict[str, Any], await _off_loop(lambda: uhubctl_mod.power_on(loc, p)))
    return cast(dict[str, Any], await _off_loop(lambda: uhubctl_mod.power_off(loc, p)))


@app.tool()
async def uhubctl_cycle(
    ctx: Context,
    location: str | None = None,
    port: int | None = None,
    role: str | None = None,
    delay_s: int = 2,
    confirm: bool = False,
) -> dict[str, Any]:
    """Power-cycle a USB hub port off for `delay_s` seconds then on to recover a wedged board.

    Target by (`location`, `port`) from `uhubctl_list` OR `role`. Requires `confirm=True`.

    Args:
        location: The hub location from `uhubctl_list`.
        port: The port number on that hub.
        role: A device role, resolved as in `uhubctl_power`; not with `location`/`port`.
        delay_s: Seconds the port stays off, 0..60.
        confirm: `True` once the user agreed; omitted, a client that can ask prompts the
            human.
    """
    from .. import uhubctl as uhubctl_mod

    if delay_s < 0 or delay_s > 60:
        raise ValueError(f"delay_s must be 0..60, got {delay_s}")
    loc, p = _resolve_uhubctl_target(location, port, role)
    pending = await confirm_mod.gate(ctx, f"power-cycle the USB hub port {loc}:{p}", confirm)
    if pending is not None:
        return cast(dict[str, Any], pending)
    return cast(dict[str, Any], await _off_loop(lambda: uhubctl_mod.cycle(loc, p, delay_s=delay_s)))


def _resolve_uhubctl_target(
    location: str | None, port: int | None, role: str | None
) -> tuple[str, int]:
    """Shared arg-resolution for uhubctl_power + uhubctl_cycle."""
    from .. import uhubctl as uhubctl_mod

    if role is not None:
        if location is not None or port is not None:
            raise ValueError("pass either `role` OR (`location` + `port`), not both")
        return uhubctl_mod.resolve_target(role)
    if location is None or port is None:
        raise ValueError("must pass `role` or both `location` and `port`")
    return (location, int(port))


# ---------- Direct hardware tools -----------------------------------------


@app.tool()
def esptool_chip_info(port: str) -> dict[str, Any]:
    """Run `esptool flash_id` and return chip, MAC, crystal, and flash size.

    Read-only, so no confirm is required. Prefer this over parsing pio upload logs when you
    just want to identify the chip.

    Args:
        port: The ESP32's serial port.
    """
    return hw_tools.esptool_chip_info(port)


@app.tool()
async def esptool_erase_flash(ctx: Context, port: str, confirm: bool = False) -> dict[str, Any]:
    """Full-chip erase via `esptool erase_flash` (irreversible; leaves ESP32 unbootable).

    Prefer `erase_and_flash` to also write firmware. Requires `confirm=True`.

    Args:
        port: The ESP32's serial port.
        confirm: `True` once the user agreed; omitted, a client that can ask prompts the
            human.
    """
    return await _confirmed_hw_call(
        ctx, lambda c: hw_tools.esptool_erase_flash(port, confirm=c), confirm
    )


@app.tool()
async def esptool_raw(
    ctx: Context, args: list[str], port: str | None = None, confirm: bool = False
) -> dict[str, Any]:
    """Pass trusted raw arguments to `esptool` (destructive subcommands require `confirm=True`;
    never pass untrusted content).

    Returns `{exit_code, stdout, stderr, stdout_tail, stderr_tail, duration_s}`.

    Args:
        args: The esptool arguments, from a trusted source only.
        port: Serial port, passed as `--port`; omit to leave it to `args` or esptool.
        confirm: `True` once the user agreed; omitted, a client that can ask prompts the
            human. Only destructive subcommands ask.
    """
    return await _confirmed_hw_call(
        ctx, lambda c: hw_tools.esptool_raw(args, port=port, confirm=c), confirm
    )


@app.tool()
async def nrfutil_dfu(
    ctx: Context, port: str, package_path: str, confirm: bool = False
) -> dict[str, Any]:
    """Serial DFU-flash a `.zip` package to an nRF52840 via `nrfutil` (`confirm=True`).

    Auto-touches 1200 baud only with `adafruit-nrfutil` (Nordic `nrfutil` expects DFU mode).
    Prefer `nrf52_flash_uf2`, or `nrfutil_raw` if already in DFU.

    Args:
        port: The app's serial port; a `/dev/serial/by-id` link works.
        package_path: The DFU .zip package.
        confirm: `True` once the user agreed; omitted, a client that can ask prompts the
            human.
    """
    return await _confirmed_hw_call(
        ctx, lambda c: hw_tools.nrfutil_dfu(port, package_path, confirm=c), confirm
    )


@app.tool()
async def nrfutil_raw(ctx: Context, args: list[str], confirm: bool = False) -> dict[str, Any]:
    """Pass trusted raw arguments to `nrfutil` (`dfu`/`settings` require `confirm=True`; never pass
    untrusted content).

    Returns `{exit_code, stdout, stderr, stdout_tail, stderr_tail, duration_s}`.

    Args:
        args: The nrfutil arguments, from a trusted source only.
        confirm: `True` once the user agreed; omitted, a client that can ask prompts the
            human. Only dfu/settings subcommands ask.
    """
    return await _confirmed_hw_call(ctx, lambda c: hw_tools.nrfutil_raw(args, confirm=c), confirm)


@app.tool()
def picotool_info(port: str | None = None) -> dict[str, Any]:
    """Run `picotool info -a`.

    Requires the RP2040 to be in BOOTSEL mode (hold BOOTSEL button while plugging in, or
    call `touch_1200bps` if the firmware supports 1200bps-reset).

    Args:
        port: Informational only; picotool finds the device itself.
    """
    return hw_tools.picotool_info(port=port)


@app.tool()
async def picotool_load(ctx: Context, uf2_path: str, confirm: bool = False) -> dict[str, Any]:
    """Load a UF2 to a Pico in BOOTSEL mode via `picotool load -x -t uf2`.

    Prefer `pio_flash` for flashing firmware built from this repo. Requires confirm=True,
    or the user's answer when the client can ask.

    Args:
        uf2_path: The .uf2 file to load.
        confirm: `True` once the user agreed; omitted, a client that can ask prompts the
            human.
    """
    return await _confirmed_hw_call(
        ctx, lambda c: hw_tools.picotool_load(uf2_path, confirm=c), confirm
    )


@app.tool()
async def picotool_raw(ctx: Context, args: list[str], confirm: bool = False) -> dict[str, Any]:
    """Pass trusted raw arguments to `picotool` (`load`/`reboot`/`save`/`erase` require
    `confirm=True`; never pass untrusted content).

    Returns `{exit_code, stdout, stderr, stdout_tail, stderr_tail, duration_s}`.

    Args:
        args: The picotool arguments, from a trusted source only.
        confirm: `True` once the user agreed; omitted, a client that can ask prompts the
            human. Only load/reboot/save/erase ask.
    """
    return await _confirmed_hw_call(ctx, lambda c: hw_tools.picotool_raw(args, confirm=c), confirm)


# ---------- nRF52 bootloader UF2 drive --------------------------------------
# The Meshtastic nRF52 bootloader (meshtastic/nRF52_Bootloader) shows a USB drive in UF2 mode:
# INFO_UF2.TXT names its version, board and SoftDevice and whether it takes the factory-erase
# file, and CURRENT.UF2 is the installed app. See nrf52_bootloader.py.

# Application start for each SoftDevice; a UF2 built for the other one does not boot.
_SD_APP_START = {"S140 6.1.1": 0x26000, "S140 7.3.0": 0x27000}
_BY_ID_SERIAL = re.compile(r"_([0-9A-Fa-f]{8,})-if\d+$")


def _uf2_drive(port: str | None) -> dict[str, Any]:
    """The mounted UF2 drive for `port`'s board, or the only one mounted when `port` is None."""
    drives = nrf52_bootloader.find_uf2_drives().get("drives", [])
    if port is None:
        if len(drives) == 1:
            return drives[0]
        if not drives:
            raise ToolError(
                "no UF2 drive is mounted; put the board in UF2 mode with nrf52_enter_uf2, and "
                "mount its drive on a host that does not automount"
            )
        raise ToolError(
            f"{len(drives)} UF2 drives are mounted; pass the board's port "
            "(nrf52_bootloader_info with no port lists them)"
        )
    # In UF2 mode the app's by-id link is gone, but its name still carries the USB serial the
    # drive reports.
    serial = None
    if not os.path.exists(port):
        m = _BY_ID_SERIAL.search(os.path.basename(port))
        serial = m.group(1) if m else None
    match = nrf52_bootloader.find_drive_for_port(
        port=None if serial else port, serial_number=serial, drives=drives
    )
    if not match.get("ok"):
        reason = match.get("error") or f"no mounted UF2 drive belongs to {port}"
        raise ToolError(
            f"{reason}. Check the board is in UF2 mode with its drive mounted, and pass the app "
            "port it had before (its /dev/serial/by-id path still identifies it)"
        )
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


@app.tool()
def nrf52_bootloader_info(port: str | None = None) -> dict[str, Any]:
    """Read mounted nRF52 UF2 drive info (bootloader version, board, SoftDevice, factory-erase,
    Last-Fault).

    Requires UF2 mode. Returns `{drive}` with `port`, else `{ok, count, drives, searched_roots,
    ...}`.

    Args:
        port: Returns the drive for that board, matched by USB serial: pass the app port you
            used before, ideally its `/dev/serial/by-id` path, which still works after the
            link is gone in UF2 mode. Without it, lists every mounted UF2 drive.
    """
    if port is not None:
        return {"drive": _uf2_drive(port)}
    return nrf52_bootloader.find_uf2_drives()


@app.tool()
async def nrf52_enter_uf2(
    ctx: Context, port: str | None = None, confirm: bool = False
) -> dict[str, Any]:
    """Reboot an nRF52 board into UF2 bootloader mode over USB (`confirm=True`; requires running app
    firmware, else double-reset).

    Returns `{ok, requested, drive}`.

    Args:
        port: The serial port of a board attached to this host by USB (the UF2 drive mounts
            here, so `tcp://` cannot work); omit to auto-select the one likely Meshtastic
            device. Keep passing the same `port` to the other `nrf52_*` tools.
        confirm: `True` once the user agreed; omitted, a client that can ask prompts the
            human.
    """
    pending = await confirm_mod.gate(
        ctx, f"reboot the node on {port or 'the default port'} into its UF2 bootloader", confirm
    )
    if pending is not None:
        return cast(dict[str, Any], pending)
    resolved = connection.resolve_port(port)

    def _enter() -> dict[str, Any]:
        sent = admin.enter_uf2_mode(port=resolved, confirm=True)
        return {**sent, "drive": _wait_for_uf2_drive(resolved)}

    return cast(dict[str, Any], await _off_loop(_enter))


@app.tool()
async def nrf52_backup_firmware(port: str | None = None) -> dict[str, Any]:
    """Copy CURRENT.UF2 (the installed application) off a board's UF2 drive into the data dir.

    The dump restores byte-for-byte with `nrf52_flash_uf2`; take one before flashing. Reads
    only; the board stays in UF2 mode. Returns the backup's path.

    Args:
        port: The board's app port, ideally its `/dev/serial/by-id` path; omit when only one
            UF2 drive is mounted.
    """
    drive = await _off_loop(lambda: _uf2_drive(port))
    dest = config.mcp_data_dir() / "uf2-backups"
    result = await _off_loop(lambda: nrf52_bootloader.backup_current_uf2(drive, dest))
    if not result.get("ok"):
        raise ToolError(f"backup of {drive.get('label')} failed: {result.get('error') or result}")
    return cast(dict[str, Any], result)


def _check_softdevice(drive: dict[str, Any], uf2_path: str) -> dict[str, Any]:
    image = nrf52_bootloader.uf2_file_info(uf2_path)
    softdevice = (drive.get("info") or {}).get("softdevice")
    start = _SD_APP_START.get(softdevice or "")
    target = image.get("target_start")
    if start is not None and target is not None and int(str(target), 16) != start:
        raise ToolError(
            f"{os.path.basename(uf2_path)} starts at {target}, but this board's {softdevice} "
            f"application starts at 0x{start:05X}; it is built for the other SoftDevice."
        )
    return image


@app.tool(**tasks_mod.task_kwargs())
async def nrf52_flash_uf2(
    ctx: Context, uf2_path: str, port: str | None = None, confirm: bool = False
) -> dict[str, Any]:
    """Flash a `.uf2` image onto a mounted nRF52 UF2 drive (`confirm=True`; rejects mismatched
    SoftDevice).

    Write continues if canceled — follow logged `job_id` (`flash_poll` if enabled). Returns
    `{job_id, ok, outcome, exit_code, image, ...}`.

    Args:
        uf2_path: The .uf2 file to copy.
        port: The board's app port, ideally its `/dev/serial/by-id` path; omit when only one
            UF2 drive is mounted.
        confirm: `True` once the user agreed; omitted, a client that can ask prompts the
            human.
    """
    drive = await _off_loop(lambda: _uf2_drive(port))
    image = await _off_loop(lambda: _check_softdevice(drive, uf2_path))
    pending = await confirm_mod.gate(
        ctx,
        f"flash {os.path.basename(uf2_path)} onto {drive.get('label')} at {drive.get('mount')}",
        confirm,
    )
    if pending is not None:
        return cast(dict[str, Any], pending)
    result = await _run_job(
        ctx,
        "flashes",
        str(drive.get("label")),
        lambda: _uf2_result(nrf52_bootloader.flash_uf2(drive, uf2_path, timeout_s=60)),
        # A UF2 copy finishes in seconds, and flash_poll exists only with a firmware tree.
        poll_tool=None,
    )
    return {**result, "image": image}


def _uf2_result(res: dict[str, Any]) -> dict[str, Any]:
    # A copy the bootloader took detaches the drive; anything else did not program the board.
    ok = res.get("ok") and res.get("outcome") == "detached"
    return {**res, "exit_code": 0 if ok else 1, "stderr_tail": "" if ok else str(res)}


@app.tool()
async def nrf52_factory_erase(
    ctx: Context, port: str | None = None, confirm: bool = False
) -> dict[str, Any]:
    """Irreversibly wipe an nRF52's saved data (config, NodeDB, keys, BLE bonds) via UF2 bootloader.

    Keeps firmware installed; requires UF2 mode, bootloader factory-erase support, and
    `confirm=True`.

    Args:
        port: The board's app port, ideally its `/dev/serial/by-id` path; omit when only one
            UF2 drive is mounted.
        confirm: `True` once the user agreed; omitted, a client that can ask prompts the
            human.
    """
    drive = await _off_loop(lambda: _uf2_drive(port))
    if not ((drive.get("info") or {}).get("factory_erase") or {}).get("supported"):
        version = (drive.get("info") or {}).get("bootloader_version")
        raise ToolError(
            f"bootloader {version} on {drive.get('label')} does not accept the factory-erase "
            "file; reset or power-cycle the board back into its app and use factory_reset"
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
        raise ToolError(
            f"factory erase of {drive.get('label')} did not complete: "
            f"{result.get('error') or result}"
        )
    return cast(dict[str, Any], result)
