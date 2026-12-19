# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Core tools: the compact default device/recorder set (<25 tools, <6k tokens)."""

from __future__ import annotations

import time
from typing import Any, Literal, cast

from fastmcp import Context

from .. import admin, devices, info, log_query
from .. import config_snapshot as config_snapshot_mod
from .. import confirm as confirm_mod
from .. import doctor as doctor_mod
from ..recorder import get_recorder
from ._app import app
from ._shared import _off_loop, _to_markdown_table

# ---------- Discovery & environment (read-only) ----------------------------


@app.tool()
def check_environment() -> dict[str, Any]:
    """Probe host dependencies, active capabilities, and install commands.

    Call when a capability tool is unavailable or before running e2e tests.
    """
    return cast(dict[str, Any], doctor_mod.run().to_dict())


@app.tool()
def list_devices(
    include_unknown: bool = False,
    format: Literal["json", "table"] = "json",
) -> list[dict[str, Any]] | str:
    """List connected serial/TCP Meshtastic devices. Use `table` for compact output."""
    result = devices.list_devices(include_unknown=include_unknown)
    return _to_markdown_table(result) if format == "table" else result


@app.tool()
def get_device_info(port: str | None = None, timeout_s: float = 8.0) -> dict[str, Any]:
    """Read firmware version, region, primary channel, and node ID for one device.

    Omit `port` to auto-select the single detected device.
    """
    return info.device_info(port=port, timeout_s=timeout_s)


@app.tool()
def list_nodes(
    port: str | None = None,
    limit: int | None = None,
    timeout_s: float = 8.0,
    format: Literal["json", "table"] = "json",
) -> dict[str, Any] | str:
    """List peers in a device's node DB (unbounded by default). Prefer `table` for large meshes."""
    all_nodes = info.list_nodes(port=port, timeout_s=timeout_s)
    if limit is not None:
        if limit < 1:
            raise ValueError(f"limit must be >= 1, got {limit}")
        sliced = all_nodes[:limit]
    else:
        sliced = all_nodes
    truncated = len(sliced) < len(all_nodes)
    if format == "table":
        flat = [
            {
                "node_num": n.get("node_num"),
                "short": (n.get("user") or {}).get("short_name", ""),
                "long_name": (n.get("user") or {}).get("long_name", ""),
                "hw_model": (n.get("user") or {}).get("hw_model", ""),
                "snr": n.get("snr", ""),
                "last_heard": n.get("last_heard", ""),
            }
            for n in sliced
        ]
        table = _to_markdown_table(flat)
        if truncated:
            table += f"\n(showing {len(sliced)} of {len(all_nodes)} nodes; omit `limit` for all)"
        return table
    out: dict[str, Any] = {"nodes": sliced, "total": len(all_nodes)}
    if truncated:
        out["truncated"] = True
    return out


# ---------- Config reads & diffs (read-only) -------------------------------


@app.tool()
def get_config(
    section: str | None = None,
    port: str | None = None,
    include_all_channels: bool = False,
) -> dict[str, Any]:
    """Read live device config sections, or pass `section="channel_url"` for the share URL.

    Omit `section` for all sections. `include_all_channels` applies to `channel_url`.
    """
    if section and section.strip().lower() == "channel_url":
        return admin.get_channel_url(include_all=include_all_channels, port=port)
    return admin.get_config(section=section, port=port)


@app.tool()
def diff_config(
    name_a: str | None = None,
    name_b: str | None = None,
    port: str | None = None,
) -> dict[str, Any]:
    """Diff two saved config snapshots, or one against live config (`name_b` omitted).

    Omit `name_a` to list all saved snapshot names.
    """
    if name_a is None:
        return {"snapshots": config_snapshot_mod.list_snapshots()}
    return config_snapshot_mod.diff(name_a, name_b, port=port)


# ---------- Recorder queries (read-only) -----------------------------------


@app.tool()
def query_logs(
    start: str = "-15m",
    end: str = "now",
    grep: str | None = None,
    level: str | None = None,
    tag: str | None = None,
    port: str | None = None,
    max_lines: int = 200,
) -> dict[str, Any]:
    """Query recorded firmware log lines in a time window (default last 15m, max 200).

    Use `grep` for LogRecord streams where firmware drops log level.
    """
    return log_query.logs_window(
        start=start,
        end=end,
        grep=grep,
        level=level,
        tag=tag,
        port=port,
        max_lines=max_lines,
    )


@app.tool()
def query_packets(
    start: str = "-5m",
    end: str = "now",
    portnum: str | None = None,
    from_node: str | None = None,
    to_node: str | None = None,
    max_items: int = 200,
) -> dict[str, Any]:
    """Query recorded mesh packets in a window (default last 5m). Local sends never appear.

    Filter `portnum` with pipe-separated names like `TEXT_MESSAGE_APP|POSITION_APP`.
    """
    return log_query.packets_window(
        start=start,
        end=end,
        portnum=portnum,
        from_node=from_node,
        to_node=to_node,
        max=max_items,
    )


@app.tool()
def query_events(
    start: str = "-1h",
    end: str = "now",
    kind: str | None = None,
    max_items: int = 200,
) -> dict[str, Any]:
    """Query recorder lifecycle events and markers (default last 1h).

    Filter `kind` with values like `mark`, `connection_lost`, or `node_updated`.
    """
    return log_query.events_window(start=start, end=end, kind=kind, max=max_items)


@app.tool()
def query_telemetry(
    window: str = "1h",
    variant: str = "local",
    field: str = "free_heap",
    port: str | None = None,
    max_points: int = 200,
) -> dict[str, Any]:
    """Query a downsampled telemetry time series and linear slope (default `local`/`free_heap`).

    `variant`: device, local, environment, power, airQuality, health, or host.
    """
    return log_query.telemetry_timeline(
        window=window,
        variant=variant,
        field=field,
        port=port,
        max_points=max_points,
    )


@app.tool()
def get_recorder_status(
    include_triage: bool = False,
    start: str = "-2m",
    end: str = "now",
) -> dict[str, Any]:
    """Get recorder status and stream sizes. Set `include_triage=True` for a failure bundle."""
    status = get_recorder().status()
    if not include_triage:
        return status
    return {
        "status": status,
        "window": {"start": start, "end": end},
        "packets": log_query.packets_window(start, end, max=50),
        "logs": log_query.logs_window(start, end, max_lines=50),
        "events": log_query.events_window(start, end, max=50),
    }


# ---------- Device & recorder writes ---------------------------------------


@app.tool()
def set_config(
    path: str,
    value: Any,
    port: str | None = None,
) -> dict[str, Any]:
    """Write a device setting by dot-path (idempotent).

    Supports `localConfig`/`moduleConfig` (e.g. `lora.region`), `security.debug_log_api_enabled`,
    `owner.long_name`, `owner.short_name`, and `channel.url`.
    """
    norm = path.strip()
    if norm == "security.debug_log_api_enabled":
        if isinstance(value, bool):
            enabled = value
        elif isinstance(value, str) and value.strip().lower() in {
            "true",
            "1",
            "yes",
            "on",
            "false",
            "0",
            "no",
            "off",
        }:
            enabled = value.strip().lower() in {"true", "1", "yes", "on"}
        elif isinstance(value, int) and value in (0, 1):
            enabled = bool(value)
        else:
            raise ValueError(f"Expected boolean for {norm}, got {value!r}")
        return admin.set_debug_log_api(enabled=enabled, port=port)
    if norm == "channel.url":
        return admin.set_channel_url(url=str(value), port=port)
    if norm == "owner.long_name":
        return admin.set_owner(long_name=str(value), short_name=None, port=port)
    if norm == "owner.short_name":
        return admin.set_owner(long_name=None, short_name=str(value), port=port)
    return admin.set_config(path=norm, value=value, port=port)


@app.tool()
def save_config_snapshot(name: str, port: str | None = None) -> dict[str, Any]:
    """Save the live device config to a named snapshot for later comparison via `diff_config`."""
    return config_snapshot_mod.capture(name, port=port)


def _confirm_tx(
    packet_id: int | None,
    port: str | None,
    tx_timeout_s: float,
) -> tuple[bool | None, float | None, str | None]:
    """Poll recorder logs/packets for positive evidence that `packet_id` transmitted."""
    if packet_id is None:
        return None, None, "no packet id returned for this send"

    tx_pattern = rf"Started Tx \(id=0x{packet_id:08x}\b"
    t0 = time.monotonic()
    deadline = t0 + tx_timeout_s
    saw_any_log = False
    packets_truncated = False

    while True:
        hits = log_query.logs_window(start="-2m", port=port, grep=tx_pattern, max_lines=20)
        if hits.get("lines"):
            return True, round(time.monotonic() - t0, 2), None

        if not saw_any_log:
            probe = log_query.logs_window(start="-2m", port=port, max_lines=1)
            if probe.get("lines") or probe.get("total_matched"):
                saw_any_log = True

        packets = log_query.packets_window(start="-2m", max=200)
        for pkt in packets.get("packets", []):
            if pkt.get("id") == packet_id:
                return True, round(time.monotonic() - t0, 2), None
        if packets.get("dropped", 0) > 0:
            packets_truncated = True

        if time.monotonic() >= deadline:
            break
        time.sleep(1.0)

    if not saw_any_log:
        reason = (
            "no firmware logs captured; enable security.debug_log_api_enabled via set_config "
            "to observe TX"
        )
        if packets_truncated:
            reason += "; packet window truncated (dropped>0)"
        return None, None, reason
    return False, None, "firmware logs flowed with no 'Started Tx' for this packet"


@app.tool()
def send_text(
    text: str,
    to: str | int | None = None,
    channel_index: int = 0,
    want_ack: bool = False,
    port: str | None = None,
    wait_for_tx: bool = False,
    tx_timeout_s: float = 30.0,
    tx_linger_s: float = 8.0,
) -> dict[str, Any]:
    """Send a mesh text message (defaults to broadcast `^all` on channel 0).

    Returns `{ok, packet_id, destination}` plus `tx_confirmed` (`bool|null`; null=unobservable,
    not failure), `tx_latency_s`, `tx_unconfirmed_reason` when `wait_for_tx=True`.
    """
    result = admin.send_text(
        text=text,
        to=to,
        channel_index=channel_index,
        want_ack=want_ack,
        port=port,
        tx_linger_s=tx_linger_s,
    )
    if not wait_for_tx:
        return result

    confirmed, latency_s, reason = _confirm_tx(result.get("packet_id"), port, tx_timeout_s)
    result["tx_confirmed"] = confirmed
    result["tx_latency_s"] = latency_s
    if reason is not None:
        result["tx_unconfirmed_reason"] = reason
    return result


@app.tool()
async def control_device_power(
    ctx: Context,
    action: Literal["reboot", "shutdown", "factory_reset", "factory_reset_full"],
    seconds: int = 10,
    port: str | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    """Reboot, shut down, or factory-reset a device. Destructive; requires `confirm=True`.

    `factory_reset_full` also wipes identity/keys. `seconds` applies to reboot/shutdown.
    """
    target = port or "the default port"
    if action == "reboot":
        pending = await confirm_mod.gate(ctx, f"reboot the node on {target}", confirm)
        if pending is not None:
            return cast(dict[str, Any], pending)
        return cast(
            dict[str, Any],
            await _off_loop(lambda: admin.reboot(port=port, confirm=True, seconds=seconds)),
        )
    if action == "shutdown":
        pending = await confirm_mod.gate(ctx, f"shut down the node on {target}", confirm)
        if pending is not None:
            return cast(dict[str, Any], pending)
        return cast(
            dict[str, Any],
            await _off_loop(lambda: admin.shutdown(port=port, confirm=True, seconds=seconds)),
        )
    full = action == "factory_reset_full"
    scope = "wipe its identity and keys" if full else "reset its config to defaults"
    pending = await confirm_mod.gate(
        ctx, f"factory-reset the node on {target} and {scope}", confirm, irreversible=True
    )
    if pending is not None:
        return cast(dict[str, Any], pending)
    return cast(
        dict[str, Any],
        await _off_loop(lambda: admin.factory_reset(port=port, confirm=True, full=full)),
    )


@app.tool()
def manage_recorder(
    action: Literal["pause", "resume"],
    reason: str | None = None,
) -> dict[str, Any]:
    """Pause or resume the local persistent recorder streams."""
    if action == "pause":
        get_recorder().pause(reason=reason)
        return {"ok": True, "paused": True, "reason": reason}
    get_recorder().resume()
    return {"ok": True, "paused": False}


@app.tool()
def mark_recorder_event(
    label: str,
    note: str | None = None,
    data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Write a named timestamp marker into recorder events and logs for timeline alignment."""
    return get_recorder().mark_event(label=label, note=note, data=data)


@app.tool()
def export_recorder(
    start: str,
    end: str,
    dest_dir: str,
    streams: list[str] | None = None,
) -> dict[str, Any]:
    """Export a time slice of recorder streams into `dest_dir` (overwrites existing JSONL files)."""
    return log_query.export(start=start, end=end, dest_dir=dest_dir, streams=streams)
