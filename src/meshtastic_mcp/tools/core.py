# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Core tools: the portable device set, which needs only the base install and a radio."""

from __future__ import annotations

import os
import tempfile
import time
from pathlib import Path
from typing import Any, cast

from fastmcp import Context

from .. import admin, devices, info, jobs, log_query
from .. import config_snapshot as config_snapshot_mod
from .. import confirm as confirm_mod
from .. import doctor as doctor_mod
from .. import inject as inject_mod
from ..recorder import get_recorder
from ..schemas import (
    CaptureDisplayResult,
    ConfigDiffResult,
    ConfigSnapshotResult,
    DeviceEntry,
    DeviceInfo,
    DoctorReport,
    EventsWindow,
    FactoryResetResult,
    LogsWindow,
    NodeEntry,
    PacketsWindow,
    RebootResult,
    SendInputEventResult,
    SendTextResult,
    SetChannelUrlResult,
    SetConfigResult,
    SetOwnerResult,
    ShutdownResult,
)
from ._app import app
from ._shared import _capture_dir, _off_loop, _to_markdown_table

# ---------- Discovery & metadata ------------------------------------------


@app.tool()
def doctor() -> DoctorReport:
    """Probe external dependencies, active capabilities, and platform-aware `fix_commands`.

    Call first when a capability tool fails on a missing prerequisite or before an e2e run.
    """
    return cast(DoctorReport, doctor_mod.run().to_dict())


_DISPLAY_CAPTURE_DIR = Path(tempfile.mkdtemp(prefix="meshtastic-mcp-display-"))


@app.tool()
def triage_bundle(start: str = "-2m", end: str = "now") -> dict[str, Any]:
    """Collect `{window, packets, logs, events}` from the recorder for an e2e-failure window in one
    call.

    Align timestamps with app screenshots/dumps to classify where a message stopped.

    Args:
        start: Window start: `-5m`, `now` or ISO 8601; the default is the last 2 minutes.
        end: Window end, in the same forms.
    """
    return {
        "window": {"start": start, "end": end},
        "packets": log_query.packets_window(start, end),
        "logs": log_query.logs_window(start, end),
        "events": log_query.events_window(start, end),
    }


@app.tool()
def list_devices(
    include_unknown: bool = False,
    format: str = "json",
) -> list[DeviceEntry] | str:
    """List USB/serial ports, flagging those likely to be Meshtastic devices.

    Each JSON entry has `port`, `vid`, `pid`, `description`, `manufacturer`,
    `likely_meshtastic` and more.

    Args:
        include_unknown: True lists every serial port, not only the likely candidates, to
            find a device that is not detected.
        format: `json` (default) or `table`: Markdown, about 40-60% fewer tokens than JSON
            on a long list.
    """
    result = devices.list_devices(include_unknown=include_unknown)
    return _to_markdown_table(result) if format == "table" else cast(list[DeviceEntry], result)


# ---------- Device interaction: reads -------------------------------------


@app.tool()
def device_info(port: str | None = None, timeout_s: float = 8.0) -> DeviceInfo:
    """Connect to a Meshtastic node and return its summary (firmware, hw_model, region, channel,
    display).

    A wedged USB board times out with a hint to power-cycle via `uhubctl_cycle`.

    Args:
        port: Serial port or `tcp://host[:port]`. Omitted, the one likely-Meshtastic device
            is auto-selected; otherwise the tool errors with the candidate list.
        timeout_s: Seconds to wait for the node to answer.
    """
    return cast(DeviceInfo, info.device_info(port=port, timeout_s=timeout_s))


@app.tool()
def list_nodes(
    port: str | None = None,
    timeout_s: float = 8.0,
    format: str = "json",
) -> list[NodeEntry] | str:
    """Return the device's current node database (local node + all known peers).

    Returns `[{node_num, user: {long_name, short_name, hw_model, role}, position, snr, rssi,
    last_heard, battery_level, is_favorite}]` as JSON.

    Args:
        port: Serial port or `tcp://host[:port]`; omit to auto-select the one likely
            Meshtastic device.
        timeout_s: Seconds to wait for the node to answer.
        format: `json` (default) or `table` (Markdown). Use `table` when there are many
            nodes: repeating every field name per row in JSON costs ~7k tokens for 100
            nodes, and a table header appears once.
    """
    result = info.list_nodes(port=port, timeout_s=timeout_s)
    if format == "table":
        # Flatten nested user dict for tabular display
        flat = [
            {
                "node_num": n.get("node_num"),
                "short": (n.get("user") or {}).get("short_name", ""),
                "long_name": (n.get("user") or {}).get("long_name", ""),
                "hw_model": (n.get("user") or {}).get("hw_model", ""),
                "snr": n.get("snr", ""),
                "last_heard": n.get("last_heard", ""),
            }
            for n in result
        ]
        return _to_markdown_table(flat)
    return cast(list[NodeEntry], result)


# ---------- Device interaction: writes ------------------------------------


@app.tool()
def set_owner(
    long_name: str, short_name: str | None = None, port: str | None = None
) -> SetOwnerResult:
    """Set the device's owner long name and optional short name.

    Returns `{ok, long_name, short_name}`.

    Args:
        long_name: The owner's long name.
        short_name: The owner's short name, at most 4 characters; omit to keep the current
            one.
        port: Serial port or `tcp://host[:port]`; omit to auto-select the one likely
            Meshtastic device.
    """
    return cast(
        SetOwnerResult, admin.set_owner(long_name=long_name, short_name=short_name, port=port)
    )


@app.tool()
def get_config(section: str | None = None, port: str | None = None) -> dict[str, Any]:
    """Read one or all config sections.

    Returns `{config: {<section>: {...}}}`.

    Args:
        section: Any LocalConfig section (device, position, power, network, display, lora,
            bluetooth, security) or LocalModuleConfig section (mqtt, serial, telemetry,
            external_notification, canned_message, range_test, store_forward,
            neighbor_info, ambient_lighting, detection_sensor, paxcounter, audio,
            remote_hardware, statusmessage, traffic_management). Omit or pass "all" for
            every section.
        port: Serial port or `tcp://host[:port]`; omit to auto-select the one likely
            Meshtastic device.
    """
    return admin.get_config(section=section, port=port)


@app.tool()
def set_config(path: str, value: Any, port: str | None = None) -> SetConfigResult:
    """Set one config field via dot-path (e.g. `lora.region`) and write it to the device
    (idempotent; auto-restarts most sections).

    Returns `{ok, path, section, parent, old_value, new_value}`.

    Args:
        path: Dot-path of one scalar field, such as "lora.region", "lora.modem_preset",
            "device.role", "mqtt.enabled" or "mqtt.address".
        value: The new value, such as "US", "LONG_FAST", "ROUTER", True or "host". Enum
            fields accept their name (case-insensitive) or int.
        port: Serial port or `tcp://host[:port]`; omit to auto-select the one likely
            Meshtastic device.
    """
    return cast(SetConfigResult, admin.set_config(path=path, value=value, port=port))


@app.tool()
def get_channel_url(include_all: bool = False, port: str | None = None) -> dict[str, Any]:
    """Get the shareable channel URL (QR-code content).

    Returns `{url}`.

    Args:
        include_all: True returns the admin URL including all secondary channels; False
            returns only the primary channel (what users typically share).
        port: Serial port or `tcp://host[:port]`; omit to auto-select the one likely
            Meshtastic device.
    """
    return admin.get_channel_url(include_all=include_all, port=port)


@app.tool()
def set_channel_url(url: str, port: str | None = None) -> SetChannelUrlResult:
    """Import channels from a Meshtastic channel URL.

    Replaces the device's channel set with the channels encoded in `url`. Idempotent:
    applying the same URL twice leaves identical channel state.

    Returns `{ok, channels_imported}`.

    Args:
        url: A Meshtastic channel URL, such as `get_channel_url` returns.
        port: Serial port or `tcp://host[:port]`; omit to auto-select the one likely
            Meshtastic device.
    """
    return cast(SetChannelUrlResult, admin.set_channel_url(url=url, port=port))


@app.tool()
def set_debug_log_api(enabled: bool, port: str | None = None) -> dict[str, Any]:
    """Toggle `security.debug_log_api_enabled` so firmware streams `LogRecord` logs over StreamAPI.

    Needed for `send_text(wait_for_tx=True)` without holding a serial session; persists in NVS.

    Args:
        enabled: True turns the log stream on, False turns it off.
        port: Serial port or `tcp://host[:port]`; omit to auto-select the one likely
            Meshtastic device.
    """
    return admin.set_debug_log_api(enabled=enabled, port=port)


# ---------- Config snapshots + diff ---------------------------------------


@app.tool()
def config_snapshot(name: str, port: str | None = None) -> ConfigSnapshotResult:
    """Save full device config (`localConfig` + `moduleConfig`) to a named snapshot (overwrites
    same name; diff with `config_diff`).

    Returns `{ok, name, path, local_sections, module_sections}`.

    Args:
        name: Snapshot name; [A-Za-z0-9._-] only.
        port: Serial port or `tcp://host[:port]`; omit to auto-select the one likely
            Meshtastic device.
    """
    return cast(ConfigSnapshotResult, config_snapshot_mod.capture(name, port=port))


@app.tool()
def config_snapshots_list() -> list[dict[str, Any]]:
    """List saved config snapshots with capture time and source port.

    Returns `[{name, captured_at, port, path}]`, with `captured_at` in epoch seconds.
    """
    return config_snapshot_mod.list_snapshots()


@app.tool()
def config_diff(
    name_a: str, name_b: str | None = None, port: str | None = None
) -> ConfigDiffResult:
    """Diff two config snapshots, or one snapshot against the live device.

    Fields are keyed by dot-path, e.g. "localConfig.lora.region".

    Returns `{from, to, changed: {path: {from, to}}, added, removed, identical}`.

    Args:
        name_a: The snapshot to diff from.
        name_b: The snapshot to diff to; omit to diff `name_a` against the current live
            device config, captured on the fly.
        port: Serial port or `tcp://host[:port]` for a live diff; omit to auto-select the
            one likely Meshtastic device.
    """
    return cast(ConfigDiffResult, config_snapshot_mod.diff(name_a, name_b, port=port))


def _confirm_tx(
    packet_id: int | None,
    port: str | None,
    tx_timeout_s: float,
) -> tuple[bool | None, float | None, str | None]:
    """Poll for evidence that `packet_id` actually reached the air.

    Returns `(confirmed, latency_s, reason)` where `confirmed` is:
      * `True`  — positive evidence of transmission,
      * `False` — an evidence channel was working and showed no transmission,
      * `None`  — no evidence channel available, so we genuinely cannot tell.

    The `None` case matters. A node cannot observe its own transmission through
    the receive path. The firmware *does* echo the packet back, but it omits the
    now-redundant `from` field on that echo, and
    `MeshInterface._handlePacketFromRadio` treats a missing `from` as "Device
    returned a packet we sent, ignoring" and returns before publishing any pubsub
    event (`mesh_interface.py`). So it never reaches `meshtastic.receive`, and so
    never reaches the recorder's packet stream. Reporting that absence as `False`
    claimed failure for messages that were verifiably delivered.

    `rf_oracle.confirm_tx` documents the same constraint from the RF side, and
    its `firmware_self_reported_tx` field carries the identical caveat — it is a
    known, documented limitation there, not a bug.

    Two things do constitute evidence:

    1. The firmware's own log line ``Started Tx (id=0x…)``, captured when
       `set_debug_log_api(True)` is on (or a `serial_session` is tapping the
       port). Deliberately NOT ``enqueue for send`` — a packet can be enqueued
       and then killed before airtime, which is exactly the bug PR #18 fixed,
       so matching the enqueue line would restore a false positive.
    2. A neighbour rebroadcasting our packet, which arrives back on the receive
       path carrying the same id. Real proof it reached the air, and it works
       even with no log capture.
    """
    if packet_id is None:
        return None, None, "no packet id was returned for this send, so nothing to match against"

    # Firmware prints the id as lowercase, zero-padded 32-bit hex. Push this at
    # `logs_window` as its `grep` rather than filtering the results ourselves:
    # grep is applied *before* the max_lines cap, so the one line we need can
    # never be truncated away by an unrelated burst of firmware chatter. That is
    # not hypothetical — an unfiltered 2 min window on real hardware measured
    # total_matched=455 / dropped=395.
    tx_pattern = rf"Started Tx \(id=0x{packet_id:08x}\b"
    t0 = time.monotonic()
    deadline = t0 + tx_timeout_s
    saw_any_log = False
    packets_truncated = False

    while True:
        hits = log_query.logs_window(start="-2m", port=port, grep=tx_pattern, max_lines=20)
        if hits.get("lines"):
            return True, round(time.monotonic() - t0, 2), None

        # Separate existence probe: "is any log flowing for this port at all?"
        # Only ever asks for one line, so the cap is irrelevant here too.
        if not saw_any_log:
            probe = log_query.logs_window(start="-2m", port=port, max_lines=1)
            if probe.get("lines") or probe.get("total_matched"):
                saw_any_log = True

        # A neighbour's rebroadcast comes back with our id. `packets_window` has
        # no grep, so honour `dropped` instead of silently trusting a capped list.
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
            "no firmware log lines were captured for this port, so transmission "
            "could not be observed — enable set_debug_log_api(True) (or hold a "
            "serial_session) to make tx_confirmed meaningful"
        )
        if packets_truncated:
            reason += (
                "; the packet window was also truncated (dropped>0), so a "
                "rebroadcast may have been missed — narrow the window and retry"
            )
        return None, None, reason
    return False, None, "firmware logs were captured but showed no 'Started Tx' for this packet"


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
) -> SendTextResult:
    """Send a mesh text message (broadcast unless `to` is set).

    Returns `{ok, packet_id, destination}` plus `tx_confirmed` (`bool|null`; null=unobservable,
    not failure), `tx_latency_s`, `tx_unconfirmed_reason` when `wait_for_tx=True`.

    Args:
        text: The message.
        to: A node id ("!abcdef01") or number to direct-message; omit to broadcast
            ("^all").
        channel_index: The channel to send on.
        want_ack: Ask the recipient for an acknowledgement.
        port: Serial port or `tcp://host[:port]`; omit to auto-select the one likely
            Meshtastic device.
        wait_for_tx: Also wait for evidence that the packet reached the air.
        tx_timeout_s: Seconds `wait_for_tx` polls before giving up.
        tx_linger_s: Seconds to hold the connection open after the send, so the firmware's
            ~4 s politeness delay and the airtime finish before the port resets, which
            would drop a queued broadcast.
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
        return cast(SendTextResult, result)

    confirmed, latency_s, reason = _confirm_tx(result.get("packet_id"), port, tx_timeout_s)
    result["tx_confirmed"] = confirmed
    result["tx_latency_s"] = latency_s
    if reason is not None:
        result["tx_unconfirmed_reason"] = reason
    return cast(SendTextResult, result)


@app.tool()
async def inject_frame(
    ctx: Context,
    mode: str = "text",
    body: str | None = None,
    portnum: int | None = None,
    payload_hex: str = "",
    ciphertext_hex: str = "",
    long_name: str = "INJECTED",
    short_name: str = "INJ",
    session_hex: str = "",
    from_node: str = "0xdeadbeef",
    to: str | None = None,
    channel_index: int = 0,
    packet_id: str | None = None,
    want_response: bool = False,
    encrypt: bool = True,
    pki: bool = False,
    public_key_b64: str | None = None,
    fuzz_count: int = 10,
    fuzz_seed: int = 1,
    confirm: bool = False,
    port: str | None = None,
) -> dict[str, Any]:
    """Inject a forged LoRa packet through the board's real receive path (destructive;
    `confirm=True`).

    Requires firmware built with `-D MESHTASTIC_ENABLE_FRAME_INJECTION=1` (always enabled
    on portduino sim nodes).

    Args:
        mode: `text` (`body`), `raw` (`payload_hex` on `portnum`), `admin` (set_owner with
            `long_name`/`short_name`, optional `session_hex`; add `pki=true` and
            `public_key_b64` for the PKC-admin path), `ciphertext` (`ciphertext_hex`
            verbatim) or `fuzz` (`fuzz_count` malformed frames).
        body: The message text, for `text`.
        portnum: The port number the `raw` payload goes on.
        payload_hex: The decoded payload as hex, for `raw`.
        ciphertext_hex: Encrypted bytes as hex, injected verbatim, for `ciphertext`.
        long_name: The owner long name an `admin` frame sets.
        short_name: The owner short name an `admin` frame sets.
        session_hex: The admin session passkey as hex, for `admin`; empty sends none.
        from_node: The forged sender; 0 is dropped, as on air.
        to: The destination node; defaults to the target.
        channel_index: The channel whose key `encrypt` uses.
        packet_id: The packet id to forge; omit for a random one.
        want_response: Set the packet's want_response flag.
        encrypt: Encrypt with `channel_index`'s key (default true); pass false to inject
            decoded, which `pki` needs.
        pki: Send the `admin` frame as PKI-encrypted, for the PKC-admin path; needs
            `public_key_b64` and `encrypt=false`.
        public_key_b64: The sender's public key, base64, for `pki`.
        fuzz_count: How many malformed frames `fuzz` sends.
        fuzz_seed: The RNG seed for `fuzz`, so a run repeats.
        confirm: `True` once the user agreed; omitted, a client that can ask prompts the
            human.
        port: Serial port or `tcp://host[:port]`; omit to auto-select the one likely
            Meshtastic device.
    """
    pending = await confirm_mod.gate(
        ctx, f"inject a forged {mode} frame into {port or 'the default port'}", confirm
    )
    if pending is not None:
        return cast(dict[str, Any], pending)
    return await _off_loop(
        lambda: inject_mod.inject_frame(
            mode=mode,
            body=body,
            portnum=portnum,
            payload_hex=payload_hex,
            ciphertext_hex=ciphertext_hex,
            long_name=long_name,
            short_name=short_name,
            session_hex=session_hex,
            from_node=from_node,
            to=to,
            channel_index=channel_index,
            packet_id=packet_id,
            want_response=want_response,
            encrypt=encrypt,
            pki=pki,
            public_key_b64=public_key_b64,
            fuzz_count=fuzz_count,
            fuzz_seed=fuzz_seed,
            confirm=True,
            port=port,
        )
    )


@app.tool()
async def reboot(
    ctx: Context, port: str | None = None, confirm: bool = False, seconds: int = 10
) -> RebootResult:
    """Reboot the connected node in `seconds` seconds; needed after `set_config` to commit.

    Requires confirm=True, or the user's answer when the client can ask.

    Returns `{ok, rebooting_in_s}`.

    Args:
        port: Serial port or `tcp://host[:port]`; omit to auto-select the one likely
            Meshtastic device.
        confirm: `True` once the user agreed; omitted, a client that can ask prompts the
            human.
        seconds: Delay before the node reboots.
    """
    pending = await confirm_mod.gate(
        ctx, f"reboot the node on {port or 'the default port'}", confirm
    )
    if pending is not None:
        return cast(RebootResult, pending)
    return cast(
        RebootResult,
        await _off_loop(lambda: admin.reboot(port=port, confirm=True, seconds=seconds)),
    )


@app.tool()
async def shutdown(
    ctx: Context, port: str | None = None, confirm: bool = False, seconds: int = 10
) -> ShutdownResult:
    """Shut down the connected node in `seconds` seconds.

    Requires confirm=True, or the user's answer when the client can ask.

    Returns `{ok, shutting_down_in_s}`.

    Args:
        port: Serial port or `tcp://host[:port]`; omit to auto-select the one likely
            Meshtastic device.
        confirm: `True` once the user agreed; omitted, a client that can ask prompts the
            human.
        seconds: Delay before the node shuts down.
    """
    pending = await confirm_mod.gate(
        ctx, f"shut down the node on {port or 'the default port'}", confirm
    )
    if pending is not None:
        return cast(ShutdownResult, pending)
    return cast(
        ShutdownResult,
        await _off_loop(lambda: admin.shutdown(port=port, confirm=True, seconds=seconds)),
    )


@app.tool()
async def factory_reset(
    ctx: Context, port: str | None = None, confirm: bool = False, full: bool = False
) -> FactoryResetResult:
    """Factory-reset the connected node (irreversible; requires `confirm=True`).

    Use `nrf52_factory_erase` for an nRF52 in UF2 mode. Returns `{ok, full}`.

    Args:
        port: Serial port or `tcp://host[:port]`; omit to auto-select the one likely
            Meshtastic device.
        confirm: `True` once the user agreed; omitted, a client that can ask prompts the
            human.
        full: `full=True` also wipes device identity/keys, not just config.
    """
    scope = "wipe its identity and keys" if full else "reset its config to defaults"
    pending = await confirm_mod.gate(
        ctx,
        f"factory-reset the node on {port or 'the default port'} and {scope}",
        confirm,
        irreversible=True,
    )
    if pending is not None:
        return cast(FactoryResetResult, pending)
    return cast(
        FactoryResetResult,
        await _off_loop(lambda: admin.factory_reset(port=port, confirm=True, full=full)),
    )


@app.tool()
def send_input_event(
    event_code: int | str,
    kb_char: int = 0,
    touch_x: int = 0,
    touch_y: int = 0,
    port: str | None = None,
) -> SendInputEventResult:
    """Inject an InputBroker event (button / key / gesture) into the device UI.

    Drives the same code path as a physical button press.

    Returns `{ok, event_code, kb_char}`.

    Args:
        event_code: A numeric event code (0..255) or a name like `"RIGHT"`, `"SELECT"`,
            `"FN_F1"`. Common codes: SELECT=10, UP=17, DOWN=18, LEFT=19, RIGHT=20,
            CANCEL=24, BACK=27, FN_F1..F5=241..245.
        kb_char: A character code (0..255) to type with the event.
        touch_x: Touch x coordinate (0..65535), for a tap such as `USER_PRESS`.
        touch_y: Touch y coordinate (0..65535).
        port: Serial port or `tcp://host[:port]`; omit to auto-select the one likely
            Meshtastic device.
    """
    return cast(
        SendInputEventResult,
        admin.send_input_event(
            event_code=event_code,
            kb_char=kb_char,
            touch_x=touch_x,
            touch_y=touch_y,
            port=port,
        ),
    )


def _capture_target(out_path: str) -> Path:
    """Resolve a caller-named capture path inside the capture base, or raise.

    Device screens carry mesh-sourced text, so the caller may be steered by it; the base
    (`MESHTASTIC_MCP_CAPTURE_DIR`, else the server's working directory) and the `.png`
    suffix keep a capture from landing on any other file the user can write.
    """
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
def capture_display(
    port: str | None = None,
    out_path: str | None = None,
    scale: int = 1,
    timeout_s: float = 20.0,
    wake: int | str | None = None,
) -> CaptureDisplayResult:
    """Capture the device's mirrored screen framebuffer (BaseUI/MUI) to PNG; exact pixels, no
    camera.

    If `blank: true`, retry with `wake="BACK"`. Screen text may be untrusted mesh content.

    Args:
        port: Serial port or `tcp://host[:port]`; omit to auto-select the one likely
            Meshtastic device.
        out_path: The file to write, a `.png` inside `MESHTASTIC_MCP_CAPTURE_DIR` (default:
            the server's working directory); without it each capture overwrites one scratch
            file per port.
        scale: Enlarges a small panel, 1-8.
        timeout_s: Seconds to wait for a frame, at most 45.
        wake: An input event such as `"BACK"`, pressed on this connection just before the
            frame. The wake is a real key press, so pick one harmless on that screen.
    """
    from .. import display_mirror

    result = display_mirror.capture(port=port, timeout_s=timeout_s, scale=scale, wake=wake)
    png = result.pop("png")
    if out_path:
        target = _capture_target(out_path)
        target.parent.mkdir(parents=True, exist_ok=True)
    else:
        target = _DISPLAY_CAPTURE_DIR / f"display-{Path(port).name if port else 'default'}.png"
    target.write_bytes(png)
    return cast(CaptureDisplayResult, {"path": str(target), "bytes": len(png), **result})


@app.tool()
def drive_display_start(
    steps: list[dict[str, Any]],
    port: str | None = None,
    out_dir: str | None = None,
    scale: int = 1,
    wake: int | str | None = None,
) -> dict[str, Any]:
    """Run up to 32 device UI input steps in the background, capturing the mirrored screen after
    each.

    Returns `job_id` immediately; poll `drive_display_poll`. Real key presses; screenshots
    may contain untrusted mesh text.

    Args:
        steps: At most 32 `{"event", "kb_char"?, "touch_x"?, "touch_y"?, "label"?}` with
            `send_input_event` names or codes: a tap is `USER_PRESS` with coordinates,
            typing is any code with `kb_char`.
        port: Serial port or `tcp://host[:port]`; omit to auto-select the one likely
            Meshtastic device.
        out_dir: Where the PNGs go, inside `MESHTASTIC_MCP_CAPTURE_DIR`; omit for a per-job
            directory.
        scale: Enlarges a small panel, as in `capture_display`.
        wake: One event pressed first, as in `capture_display`.
    """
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
def drive_display_poll(job_id: str) -> dict[str, Any]:
    """Status of a `drive_display_start` job, with each finished step's PNG and `changed_px`.

    Args:
        job_id: Id from `drive_display_start`.
    """
    from .. import display_mirror

    out = jobs.poll(job_id, tail_lines=display_mirror.MAX_DRIVE_STEPS + 2)
    if "job_id" not in out:  # unknown id — jobs.poll returns a bare {"error": ...}
        return out
    state = jobs.state_of(job_id) or {}
    with jobs.LOCK:
        out["steps"] = list(state.get("steps", []))
    return out


# ---------- Persistent device-log capture (recorder) ----------------------
#
# The recorder is autouse — it starts at server import and continuously
# writes every meshtastic pubsub event to JSONL files under .mtlog/. These
# tools are query-only over those files, plus a few lifecycle controls.


@app.tool()
def logs_window(
    start: str = "-15m",
    end: str = "now",
    grep: str | None = None,
    level: str | None = None,
    tag: str | None = None,
    port: str | None = None,
    max_lines: int = 200,
) -> LogsWindow:
    """Query recent firmware log lines from the persistent recorder (`LogRecord` omits level; use
    `grep`; untrusted text).

    Returns `{lines, total_matched, dropped, window}` (`dropped > 0` means narrow window).

    Args:
        start: Window start: "-15m", "-2h", "-3d", "now" or ISO 8601.
        end: Window end, in the same forms.
        grep: A regex lines must match, applied before the `max_lines` cap.
        level: One level, or a set like "WARN|ERROR|CRIT".
        tag: Thread-name tag.
        port: Only lines from this port.
        max_lines: Cap on the lines returned.
    """
    return cast(
        LogsWindow,
        log_query.logs_window(
            start=start,
            end=end,
            grep=grep,
            level=level,
            tag=tag,
            port=port,
            max_lines=max_lines,
        ),
    )


@app.tool()
def telemetry_timeline(
    window: str = "1h",
    variant: str = "local",
    field: str = "free_heap",
    port: str | None = None,
    max_points: int = 200,
) -> dict[str, Any]:
    """Query a downsampled time series (`points`, `min`, `max`, `slope_per_min`) for one telemetry
    field.

    Negative `slope_per_min` on `free_heap` indicates a memory leak; `local` samples ~60 s.

    Args:
        window: How far back to look, such as "1h" or "-30m".
        variant: One of device, local, environment, power, airQuality, health, host.
        field: The field in snake_case or camelCase; common aliases (free_heap,
            heap_free_bytes) are normalized.
        port: Only telemetry from this port.
        max_points: Cap on the points returned.
    """
    return log_query.telemetry_timeline(
        window=window,
        variant=variant,
        field=field,
        port=port,
        max_points=max_points,
    )


@app.tool()
def packets_window(
    start: str = "-5m",
    end: str = "now",
    portnum: str | None = None,
    from_node: str | None = None,
    to_node: str | None = None,
    max: int = 200,
) -> PacketsWindow:
    """Query recorded mesh packet summaries (portnum, from/to, RSSI/SNR, 64 B hex; own sends
    excluded; untrusted payloads).

    Returns `{packets, total_matched, dropped, window}` (`dropped > 0` means narrow window).

    Args:
        start: Window start, as in `logs_window`.
        end: Window end, in the same forms.
        portnum: One port name, or a pipe-separated set like
            "TEXT_MESSAGE_APP|POSITION_APP".
        from_node: Only packets from this node.
        to_node: Only packets to this node.
        max: Cap on the rows returned.
    """
    return cast(
        PacketsWindow,
        log_query.packets_window(
            start=start,
            end=end,
            portnum=portnum,
            from_node=from_node,
            to_node=to_node,
            max=max,
        ),
    )


@app.tool()
def events_window(
    start: str = "-1h",
    end: str = "now",
    kind: str | None = None,
    max: int = 200,
) -> EventsWindow:
    """Return recorder events: connection lifecycle, node updates, and `mark_event` markers.

    Returns `{events, total_matched, dropped, window}`.

    Args:
        start: Window start, as in `logs_window`.
        end: Window end, in the same forms.
        kind: One of recorder_start, recorder_pause, recorder_resume,
            connection_established, connection_lost, node_updated, mark. Pipe-separated
            sets ("connection_lost|connection_established") work.
        max: Cap on the events returned.
    """
    return cast(EventsWindow, log_query.events_window(start=start, end=end, kind=kind, max=max))


@app.tool()
def mark_event(
    label: str,
    note: str | None = None,
    data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Record a named timestamp marker into both `events.jsonl` and `logs.jsonl` (`level=MARK`).

    Use before/after a workload to bound later `logs_window` / `telemetry_timeline` queries.

    Args:
        label: The marker's name.
        note: Optional free text.
        data: Optional JSON object stored with the marker in events.jsonl.
    """
    return get_recorder().mark_event(label=label, note=note, data=data)


@app.tool()
def recorder_status() -> dict[str, Any]:
    """Return recorder runtime info: running, paused, file sizes, last_ts per stream.

    Use this to sanity-check that capture is working before you trust a
    `logs_window` / `telemetry_timeline` result.
    """
    return get_recorder().status()


@app.tool()
def recorder_pause(reason: str | None = None) -> dict[str, Any]:
    """Pause recorder writes to all four JSONL streams (events dropped until `recorder_resume`).

    Rarely needed; useful to avoid pre-test noise before a baseline.

    Args:
        reason: Optional note on why, echoed back.
    """
    get_recorder().pause(reason=reason)
    return {"ok": True, "paused": True, "reason": reason}


@app.tool()
def recorder_resume() -> dict[str, Any]:
    """Resume writes after `recorder_pause`. No-op if already running."""
    get_recorder().resume()
    return {"ok": True, "paused": False}


@app.tool()
def recorder_export(
    start: str,
    end: str,
    dest_dir: str,
    streams: list[str] | None = None,
) -> dict[str, Any]:
    """Export a time slice of recorder streams as uncompressed JSONL files into `dest_dir`.

    Returns `{dest_dir, paths, window}` with per-stream file paths and row counts.

    Args:
        start: Slice start, as in `logs_window`.
        end: Slice end, in the same forms.
        dest_dir: The directory to write into; created if missing.
        streams: Any of logs, telemetry, packets, events; omit for all four.
    """
    return log_query.export(
        start=start,
        end=end,
        dest_dir=dest_dir,
        streams=streams,
    )
