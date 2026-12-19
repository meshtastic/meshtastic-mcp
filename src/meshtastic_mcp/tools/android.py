# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Android tools: Android KB docs, emulator/device UI driving, and ATAK fleet orchestration."""

from __future__ import annotations

import math
import tempfile
import threading
from pathlib import Path
from typing import Any, Literal, cast

from fastmcp import Context
from fastmcp.exceptions import ToolError

from .. import confirm as confirm_mod
from ._app import android_tool
from ._shared import _off_loop

_ANDROID_SCREENSHOT_DIR = Path(tempfile.mkdtemp(prefix="meshtastic-mcp-android-"))

_ATAK_FLEET: Any = None
_ATAK_UP: dict[str, Any] = {"thread": None, "phase": "idle", "error": None}
_ATAK_DRIVES: dict[str, dict[str, Any]] = {}
_ATAK_LOCK = threading.Lock()


# ---------- Android reads --------------------------------------------------


@android_tool()
def search_android_docs(query: str) -> str:
    """Search the Android Knowledge Base; pass returned `kb://` URLs to `fetch_android_doc`."""
    from ..emulator import avd

    return avd.docs_search(query)


@android_tool()
def fetch_android_doc(url: str) -> str:
    """Fetch full text of an Android Knowledge Base article by `kb://` URL."""
    from ..emulator import avd

    return avd.docs_fetch(url)


@android_tool()
def lookup_android_version(query: str) -> str:
    """Look up the latest Maven artifact, Android SDK, or tool version (e.g. `agp`)."""
    from ..emulator import avd

    return avd.version_lookup(query)


@android_tool()
def render_compose_preview(file: str, preview: str | None = None) -> str:
    """Render a Jetpack Compose `@Preview` in `file` to PNG via Android Studio."""
    from ..emulator import avd

    return avd.render_compose_preview(file, preview=preview)


@android_tool()
def dump_android_ui(
    serial: str | None = None,
    diff: bool = False,
    resolve_label: int | None = None,
) -> list[dict[str, Any]] | dict[str, Any]:
    """Dump the Android view hierarchy, or pass `resolve_label` to map `#label` to (x, y)."""
    from ..emulator import avd

    if resolve_label is not None:
        x, y = avd.resolve_label(resolve_label, serial=serial)
        return {"x": x, "y": y}
    return avd.ui_dump(serial=serial, diff=diff)


@android_tool()
def find_android_text(
    text: str,
    serial: str | None = None,
    timeout_s: float = 0.0,
    interval_s: float = 1.0,
) -> dict[str, Any]:
    """Check if `text` appears in Android UI; set `timeout_s > 0` to poll until it appears."""
    if not (math.isfinite(timeout_s) and timeout_s >= 0):
        raise ValueError(f"timeout_s must be finite and >= 0, got {timeout_s!r}")
    if not (math.isfinite(interval_s) and interval_s > 0):
        raise ValueError(f"interval_s must be finite and > 0, got {interval_s!r}")
    from ..emulator import avd

    if timeout_s > 0:
        found = avd.poll_for_text(text, serial=serial, timeout=timeout_s, interval=interval_s)
    else:
        found = avd.find_text(text, serial=serial)
    return {"found": bool(found), "text": text}


@android_tool()
def read_android_logcat(
    serial: str | None = None,
    tags: list[str] | None = None,
    grep: str | None = None,
) -> str:
    """Read Android logcat filtered by optional `tags` and case-insensitive `grep` regex."""
    from ..emulator import avd

    return avd.read_logcat(serial=serial, tags=tags, grep=grep)


@android_tool()
def get_atak_fleet_status() -> dict[str, Any]:
    """Get ATAK emulator fleet bring-up phase, node serials, and active GPS route drives."""
    with _ATAK_LOCK:
        out: dict[str, Any] = {"phase": _ATAK_UP["phase"], "error": _ATAK_UP["error"]}
        if _ATAK_FLEET is not None:
            out["nodes"] = [n.__dict__ for n in _ATAK_FLEET.nodes]
        drives = {
            s: {"phase": d["phase"], "error": d["error"], "waypoints": d["waypoints"]}
            for s, d in _ATAK_DRIVES.items()
        }
    if drives:
        out["drives"] = drives
    return out


# ---------- Android writes -------------------------------------------------


@android_tool()
def capture_android_screenshot(serial: str | None = None, annotate: bool = False) -> dict[str, Any]:
    """Capture an Android screen PNG; `annotate=True` numbers elements for `interact_android_ui`."""
    from ..emulator import avd

    out_path = _ANDROID_SCREENSHOT_DIR / f"android-screenshot-{serial or 'default'}.png"
    avd.screenshot(out_path, serial=serial, annotate=annotate)
    return {"path": str(out_path), "annotate": annotate}


@android_tool()
def interact_android_ui(
    action: Literal["tap", "swipe", "type"],
    serial: str | None = None,
    x: int | None = None,
    y: int | None = None,
    x2: int | None = None,
    y2: int | None = None,
    label: int | None = None,
    text: str | None = None,
    duration_ms: int = 400,
) -> dict[str, Any]:
    """Drive Android UI: `tap` (by `label` or `x`/`y`), `swipe` (`x`/`y`->`x2`/`y2`), or `type`."""
    from ..emulator import avd

    if action == "tap":
        if label is not None:
            x, y = avd.resolve_label(label, serial=serial)
        if x is None or y is None:
            raise ValueError("action='tap' requires `label` or both `x` and `y`")
        avd.tap(x, y, serial=serial)
        return {"ok": True, "x": x, "y": y}
    if action == "swipe":
        if None in (x, y, x2, y2):
            raise ValueError("action='swipe' requires `x`, `y`, `x2`, and `y2`")
        avd.swipe(int(x), int(y), int(x2), int(y2), ms=duration_ms, serial=serial)  # type: ignore[arg-type]
        return {"ok": True}
    if text is None:
        raise ValueError("action='type' requires `text`")
    avd.type_text(text, serial=serial)
    return {"ok": True}


@android_tool()
def clear_android_logcat(serial: str | None = None) -> dict[str, Any]:
    """Clear the Android device's logcat ring buffer before running a test stimulus."""
    from ..emulator import avd

    avd.clear_logcat(serial=serial)
    return {"ok": True}


@android_tool()
def start_atak_fleet(
    count: int,
    apk_path: str,
    base_avd: str,
    relay_port: int = 8087,
    use_snapshot: bool = True,
) -> dict[str, Any]:
    """Start bringing up `count` provisioned ATAK emulators in the background; poll status."""
    global _ATAK_FLEET
    from ..emulator import atak

    with _ATAK_LOCK:
        if _ATAK_FLEET is not None:
            raise ToolError("a fleet is already up; call stop_atak_fleet first")
        if _ATAK_UP["phase"] in {"bringing_up", "tearing_down"}:
            raise ToolError(f"fleet transition already in progress ({_ATAK_UP['phase']})")
        _ATAK_UP.update(thread=None, phase="bringing_up", error=None)

    def _run() -> None:
        global _ATAK_FLEET
        try:
            fleet = atak.fleet_up(
                count,
                apk_path,
                base_avd=base_avd,
                relay_port=relay_port,
                use_snapshot=use_snapshot,
            )
            with _ATAK_LOCK:
                _ATAK_FLEET = fleet
                _ATAK_UP["phase"] = "ready"
        except Exception as exc:
            with _ATAK_LOCK:
                _ATAK_UP.update(phase="error", error=str(exc))

    t = threading.Thread(target=_run, daemon=True)
    _ATAK_UP["thread"] = t
    t.start()
    return {"starting": True, "count": count, "poll": "get_atak_fleet_status"}


def _atak_teardown(atak: Any, delete_clones: bool) -> dict[str, Any]:
    global _ATAK_FLEET
    with _ATAK_LOCK:
        if _ATAK_UP["phase"] == "bringing_up":
            raise ToolError("fleet is still bringing up; wait for phase=ready")
        if _ATAK_UP["phase"] == "tearing_down":
            raise ToolError("a teardown is already in progress")
        fleet = _ATAK_FLEET
        if fleet is None:
            return {"running": False}
        for d in _ATAK_DRIVES.values():
            d["stop"].set()
        _ATAK_DRIVES.clear()
        nodes = [n.__dict__ for n in fleet.nodes]
        _ATAK_FLEET = None
        _ATAK_UP.update(phase="tearing_down", error=None)
    try:
        atak.fleet_down(fleet, delete_clones=delete_clones)
    finally:
        with _ATAK_LOCK:
            _ATAK_UP.update(phase="idle", error=None)
    return {"stopped": True, "nodes": nodes, "clones_deleted": delete_clones}


@android_tool()
async def stop_atak_fleet(
    ctx: Context,
    delete_clones: bool = False,
    confirm: bool = False,
) -> dict[str, Any]:
    """Stop the ATAK fleet. `delete_clones=True` is irreversible and requires `confirm=True`."""
    from ..emulator import atak

    if delete_clones:
        pending = await confirm_mod.gate(
            ctx,
            "delete the cloned ATAK AVDs and their provisioned snapshots",
            confirm,
            irreversible=True,
        )
        if pending is not None:
            return cast(dict[str, Any], pending)
    return cast(dict[str, Any], await _off_loop(lambda: _atak_teardown(atak, delete_clones)))


@android_tool()
def drive_atak_route(
    serial: str | None = None,
    waypoints: list[list[float]] | None = None,
    speed_mps: float = 10.0,
    step_s: float = 2.0,
    stop: bool = False,
) -> dict[str, Any]:
    """Drive an ATAK emulator's GPS along `[lat, lon]` waypoints, or pass `stop=True` to halt."""
    if stop:
        with _ATAK_LOCK:
            targets = [serial] if serial else list(_ATAK_DRIVES)
            stopped = []
            for s in targets:
                d = _ATAK_DRIVES.get(s)
                if d is not None:
                    d["stop"].set()
                    stopped.append(s)
        return {"stopped": stopped}

    if not serial or not waypoints or len(waypoints) < 2:
        raise ToolError("starting a route requires `serial` and at least 2 waypoints")
    from ..emulator import atak

    pts = [(float(w[0]), float(w[1])) for w in waypoints]
    with _ATAK_LOCK:
        existing = _ATAK_DRIVES.get(serial)
        if existing and existing["phase"] == "driving":
            raise ToolError(f"{serial} is already driving; call drive_atak_route(stop=True) first")
        stop_ev = threading.Event()
        state: dict[str, Any] = {
            "thread": None,
            "stop": stop_ev,
            "phase": "driving",
            "error": None,
            "waypoints": len(pts),
        }
        _ATAK_DRIVES[serial] = state

    def _run() -> None:
        try:
            atak.drive_route(serial, pts, speed_mps=speed_mps, step_s=step_s, stop_event=stop_ev)
            state["phase"] = "stopped" if stop_ev.is_set() else "done"
        except Exception as exc:
            state["phase"] = "error"
            state["error"] = str(exc)

    t = threading.Thread(target=_run, daemon=True)
    state["thread"] = t
    t.start()
    return {
        "driving": True,
        "serial": serial,
        "waypoints": len(pts),
        "poll": "get_atak_fleet_status",
    }


@android_tool()
def share_atak_item(serial: str, name: str) -> dict[str, Any]:
    """Broadcast an existing ATAK map item by Overlay Manager `name` to all connected peers."""
    from ..emulator import atak

    try:
        return atak.share_item(serial, name)
    except atak.AtakError as exc:
        raise ToolError(str(exc)) from exc
