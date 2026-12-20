# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Apple tools: iOS Simulator orchestration and cross-platform screenshot sets."""

from __future__ import annotations

import secrets
import tempfile
import time
from pathlib import Path
from typing import Any, Literal

from ._app import app_plane_tool, apple_tool
from ._shared import _capture_dir

_IOS_SCREENSHOT_DIR = Path(tempfile.mkdtemp(prefix="meshtastic-mcp-ios-"))


@apple_tool()
def list_ios_simulators(available_only: bool = True) -> list[dict[str, Any]]:
    """List iOS Simulator devices (`udid`, `name`, `state`, `runtime`)."""
    from ..emulator import apple_sim

    return apple_sim.list_simulators(available_only=available_only)


@apple_tool()
def dump_ios_ui(udid: str | None = None) -> list[dict[str, Any]]:
    """Dump the iOS Simulator accessibility tree (labels, values, frames). Requires `idb`."""
    from ..emulator import apple_sim

    return apple_sim.ui_dump(udid=udid)


@app_plane_tool()
def poll_screenshot_set(job_id: str) -> dict[str, Any]:
    """Poll status, log tail, and captured PNG paths for a `start_screenshot_set` job."""
    from .. import jobs

    state = jobs.state_of(job_id)
    if state is not None and state.get("kind") != "screenshot_set":
        return {"error": f"Unknown screenshot_set job_id {job_id!r}"}
    return jobs.poll(job_id)


@apple_tool()
def boot_ios_simulator(name_contains: str = "iPhone", udid: str | None = None) -> dict[str, Any]:
    """Boot an iOS Simulator by `udid` or `name_contains` (reuses booted simulator if present)."""
    from ..emulator import apple_sim

    booted = apple_sim.ensure_booted(name_contains, udid=udid)
    return {"udid": booted, "idb": apple_sim.has_idb()}


@apple_tool()
def capture_ios_screenshot(
    udid: str | None = None,
    appearance: Literal["light", "dark"] | None = None,
    clean_status_bar: bool = False,
) -> dict[str, Any]:
    """Capture the iOS Simulator screen to PNG; optionally switch appearance or clean status bar."""
    from ..emulator import apple_sim

    if appearance is not None:
        apple_sim.set_appearance(appearance, udid=udid)
        time.sleep(1.0)
    if clean_status_bar:
        apple_sim.clean_status_bar(udid=udid)
    out_path = _IOS_SCREENSHOT_DIR / f"ios-screenshot-{udid or 'booted'}.png"
    apple_sim.screenshot(out_path, udid=udid)
    return {"path": str(out_path), "appearance": appearance, "clean_status_bar": clean_status_bar}


@apple_tool()
def open_ios_url(
    url: str | None = None,
    port: int | None = None,
    udid: str | None = None,
) -> dict[str, Any]:
    """Open a deep link `url` or host replay `port` link in the iOS Simulator (pass one).

    With idb, confirms "Open in Meshtastic?"; after a `port` link, also confirm "Connect to
    this device?" via `interact_ios_ui`. Returns `{url, confirmed_open_sheet}`.
    """
    from ..emulator import apple_sim

    if (url is None) == (port is None):
        raise ValueError("pass exactly one of `url` or `port`")
    target = url if url is not None else apple_sim.connect_link(port or 0)
    apple_sim.open_url(target, udid=udid)
    sheet = apple_sim.dismiss_open_sheet(udid=udid) if apple_sim.has_idb() else None
    return {"url": target, "confirmed_open_sheet": sheet}


@apple_tool()
def interact_ios_ui(
    action: Literal["tap", "type"],
    x: int | None = None,
    y: int | None = None,
    text: str | None = None,
    udid: str | None = None,
) -> dict[str, Any]:
    """Drive iOS Simulator UI via `idb`: `tap` at `(x, y)` points or `type` `text` into focus."""
    from ..emulator import apple_sim

    if action == "tap":
        if x is None or y is None:
            raise ValueError("`x` and `y` are required for action='tap'")
        apple_sim.tap(x, y, udid=udid)
        return {"tapped": [x, y]}
    if text is None:
        raise ValueError("`text` is required for action='type'")
    apple_sim.type_text(text, udid=udid)
    return {"typed": len(text)}


@app_plane_tool()
def start_screenshot_set(
    screens: list[str | dict[str, Any]],
    platforms: list[str] | None = None,
    appearances: list[str] | None = None,
    out_dir: str | None = None,
    android_serial: str | None = None,
    ios_udid: str | None = None,
    sim_nodes: int = 60,
    sim_seed: int = 1337,
    settle_s: float = 3.0,
    clean_status_bar: bool = True,
    reset_apps: bool = False,
    beacon_listen: bool = False,
) -> dict[str, Any]:
    """Capture matching Android/iOS screenshots on a shared simulated mesh in the background.

    Switches both apps to the replay node without restoring prior connections.
    """
    from .. import jobs
    from .. import screenshot_set as ss

    if out_dir:
        target = _capture_dir(out_dir)
    else:
        stamp = f"{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"
        target = jobs.data_dir("screenshot_set") / stamp
    plan = ss.make_plan(
        screens,
        platforms or list(ss.PLATFORMS),
        appearances or list(ss.APPEARANCES),
        target,
        android_serial=android_serial,
        ios_udid=ios_udid,
        sim_nodes=sim_nodes,
        sim_seed=sim_seed,
        settle_s=settle_s,
        clean_status_bar=clean_status_bar,
        reset_apps=reset_apps,
        beacon_listen=beacon_listen,
    )

    def _body(state: dict[str, Any], log_path: Path) -> None:
        ss.run(plan, state, log_path)

    started = jobs.start("screenshot_set", ", ".join(n for n, _ in plan.screens), _body)
    return {**started, "out_dir": str(target)}
