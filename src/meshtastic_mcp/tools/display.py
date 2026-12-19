# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Display tools: on-device framebuffer mirror capture and InputBroker UI driving."""

from __future__ import annotations

import os
import tempfile
import time
from pathlib import Path
from typing import Any

from .. import admin, jobs
from ._app import app
from ._shared import _capture_dir

_DISPLAY_CAPTURE_DIR = Path(tempfile.mkdtemp(prefix="meshtastic-mcp-display-"))


def _capture_target(out_path: str) -> Path:
    """Resolve a caller-named PNG path inside the capture base directory."""
    base = Path(os.environ.get("MESHTASTIC_MCP_CAPTURE_DIR") or Path.cwd()).expanduser().resolve()
    target = (base / Path(out_path).expanduser()).resolve()
    if not target.is_relative_to(base):
        raise ValueError(
            f"out_path must be inside {base} (set MESHTASTIC_MCP_CAPTURE_DIR to change it)"
        )
    if target.suffix.lower() != ".png":
        raise ValueError("out_path must name a .png file")
    return target


@app.tool()
def send_input_event(
    event_code: int | str,
    kb_char: int = 0,
    touch_x: int = 0,
    touch_y: int = 0,
    port: str | None = None,
) -> dict[str, Any]:
    """Send a button, key, or touch InputBroker event (e.g. `SELECT`, `RIGHT`, `BACK`) to device."""
    return admin.send_input_event(
        event_code=event_code,
        kb_char=kb_char,
        touch_x=touch_x,
        touch_y=touch_y,
        port=port,
    )


@app.tool()
def capture_device_display(
    port: str | None = None,
    out_path: str | None = None,
    scale: int = 1,
    timeout_s: float = 20.0,
    wake: int | str | None = None,
) -> dict[str, Any]:
    """Capture the device's mirrored screen framebuffer to a PNG. Pass `wake` if `blank: true`."""
    from .. import display_mirror

    result = display_mirror.capture(port=port, timeout_s=timeout_s, scale=scale, wake=wake)
    png = result.pop("png")
    if out_path:
        target = _capture_target(out_path)
        target.parent.mkdir(parents=True, exist_ok=True)
    else:
        target = _DISPLAY_CAPTURE_DIR / f"display-{Path(port).name if port else 'default'}.png"
    target.write_bytes(png)
    return {"path": str(target), "bytes": len(png), **result}


@app.tool()
def start_display_drive(
    steps: list[dict[str, Any]],
    port: str | None = None,
    out_dir: str | None = None,
    scale: int = 1,
    wake: int | str | None = None,
) -> dict[str, Any]:
    """Run a sequence of up to 32 device UI input steps in the background, capturing each screen."""
    from .. import display_mirror
    from ..input_events import coerce_event_code

    parsed = display_mirror.parse_steps(steps)
    if wake is not None:
        coerce_event_code(wake)
    target = _capture_dir(out_dir) if out_dir else None
    factor = int(scale)

    def _body(state: dict[str, Any], log_path: Path) -> None:
        dest = target or jobs.data_dir("display-drives") / state["job_id"]

        def on_step(result: dict[str, Any]) -> None:
            with jobs.LOCK:
                state["artifacts"].append(result["path"])
                state.setdefault("steps", []).append(result)
            with log_path.open("a", encoding="utf-8") as f:
                f.write(
                    f"{result['label']}: changed_px={result['changed_px']} "
                    f"blank={result['blank']}\n"
                )

        started = time.time()
        display_mirror.drive(port, parsed, dest, scale=factor, wake=wake, on_step=on_step)
        with jobs.LOCK:
            state["status"] = "done"
            state["exit_code"] = 0
            state["finished_at"] = time.time()
            state["duration_s"] = round(time.time() - started, 1)

    return jobs.start("display-drives", port or "default", _body)


@app.tool()
def poll_display_drive(job_id: str) -> dict[str, Any]:
    """Poll status and per-step PNG artifacts for a `start_display_drive` job."""
    from .. import display_mirror

    out = jobs.poll(job_id, tail_lines=display_mirror.MAX_DRIVE_STEPS + 2)
    if "job_id" not in out:
        return out
    state = jobs.state_of(job_id) or {}
    with jobs.LOCK:
        out["steps"] = list(state.get("steps", []))
    return out
