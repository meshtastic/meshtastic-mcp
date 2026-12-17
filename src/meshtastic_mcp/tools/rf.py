# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""RF tools: RTL-SDR compliance oracle, PA power meter bench, BLE sniffer, and vanity identity."""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

from fastmcp import Context
from fastmcp.exceptions import ToolError

from .. import ble_sniffer, rf_oracle, vanity
from .. import confirm as confirm_mod
from .. import pa_sweep as pa_sweep_mod
from ._app import app, ble_sniffer_tool, sdr_tool, vanity_tool
from ._shared import _off_loop


def _load_vanity_key(*, key_file: str | None, job_id: str | None, hit_index: int) -> str:
    """Resolve an X25519 private key from a local file or grind job without taking raw secrets."""
    if (key_file is None) == (job_id is None):
        raise ToolError("Pass exactly one of `key_file` or `job_id`.")
    if key_file is not None:
        path = Path(key_file).expanduser().resolve()
        if not path.is_file():
            raise ToolError(f"Key file not found: {path}")
        hits = vanity.parse_hits(path)
        if hits:
            if hit_index < 0 or hit_index >= len(hits):
                raise ToolError(f"hit_index {hit_index} out of range (0..{len(hits) - 1})")
            return str(hits[hit_index]["private_key"])
        # Plain single-key file (hex or base64)
        text = path.read_text(encoding="utf-8").strip().splitlines()[0].strip()
        return text
    poll = vanity.grind_poll(job_id or "", tail_lines=1)
    hits = poll.get("hits") or []
    if not hits:
        raise ToolError(f"No hits found yet for grind job {job_id!r}")
    if hit_index < 0 or hit_index >= len(hits):
        raise ToolError(f"hit_index {hit_index} out of range (0..{len(hits) - 1})")
    return str(hits[hit_index]["private_key"])


# ---------- RF reads -------------------------------------------------------


@sdr_tool()
def scan_rf_spectrum(
    center_freq_hz: float,
    span_khz: float = 1000.0,
    duration_s: float = 2.0,
    gain: float | str = "auto",
    device_index: int = 0,
) -> dict[str, Any]:
    """Capture passive RTL-SDR RF occupancy at `center_freq_hz` without driving a radio."""
    return rf_oracle.scan(
        center_freq_hz,
        span_khz=span_khz,
        duration_s=duration_s,
        gain=gain,
        device_index=device_index,
    )


@app.tool()
def get_power_meter_status(meter_port: str | None = None) -> dict[str, Any]:
    """Check ImmersionRC RF Power Meter presence, calibration band, and live dBm reading."""
    return pa_sweep_mod.status(meter_port=meter_port)


@app.tool()
def get_ble_sniffer_status(
    job_id: str | None = None,
    tail_lines: int = 12,
    max_advertisers: int = 40,
) -> dict[str, Any]:
    """Check BLE sniffer readiness, or pass `job_id` to poll an active capture's advertisers."""
    if job_id is not None:
        return ble_sniffer.capture_poll(
            job_id, tail_lines=tail_lines, max_advertisers=max_advertisers
        )
    return ble_sniffer.status()


@app.tool()
def preview_vanity_identity(
    key_file: str | None = None,
    job_id: str | None = None,
    hit_index: int = 0,
    tail_lines: int = 12,
) -> dict[str, Any]:
    """Inspect derived node ID/color from a local `key_file` or poll a vanity grind `job_id`.

    Never echoes raw private keys; pass `key_file` or `job_id` to `apply_vanity_identity`.
    """
    if job_id is not None and key_file is None:
        poll = dict(vanity.grind_poll(job_id, tail_lines=tail_lines))
        if isinstance(poll.get("hits"), list):
            poll["hits"] = [
                {k: v for k, v in h.items() if k != "private_key"}
                for h in poll["hits"]
                if isinstance(h, dict)
            ]
        return poll
    key = _load_vanity_key(key_file=key_file, job_id=job_id, hit_index=hit_index)
    desc = dict(vanity.describe_key(key))
    desc.pop("private_key", None)
    desc.pop("private_key_b64", None)
    desc.pop("private_key_hex", None)
    return desc


# ---------- RF writes ------------------------------------------------------


@sdr_tool()
def confirm_rf_tx(
    text: str,
    channel_index: int = 0,
    port: str | None = None,
    window_s: float = 5.0,
    gain: float | str = "auto",
    device_index: int = 0,
    tx_confirm_lookback_s: float = 60.0,
) -> dict[str, Any]:
    """Send a mesh text while capturing on RTL-SDR to verify actual on-air TX and frequency."""
    return rf_oracle.confirm_tx(
        text,
        channel_index=channel_index,
        port=port,
        window_s=window_s,
        gain=gain,
        device_index=device_index,
        tx_confirm_lookback_s=tx_confirm_lookback_s,
    )


@app.tool()
def measure_tx_power(
    band: str,
    samples: int = 20,
    interval_s: float = 0.05,
    attenuator_db: float = 0.0,
    meter_port: str | None = None,
    peak: bool = False,
) -> dict[str, Any]:
    """Sample RF power on the ImmersionRC meter at `band` without keying a Meshtastic device."""
    return pa_sweep_mod.measure(
        band,
        samples=samples,
        interval_s=interval_s,
        attenuator_db=attenuator_db,
        meter_port=meter_port,
        peak=peak,
    )


@app.tool()
async def run_pa_sweep(
    ctx: Context,
    powers: list[int],
    band: str | None = None,
    port: str | None = None,
    meter_port: str | None = None,
    channel_index: int = 0,
    attenuator_db: float = 0.0,
    burst_repeat: int = 3,
    tx_linger_s: float | None = None,
    settle_s: float = 1.5,
    reboot_between_steps: bool = False,
    override_duty_cycle: bool = True,
    restore_config: bool = True,
    confirm: bool = False,
) -> dict[str, Any]:
    """Step `lora.tx_power` across `powers`, key TX bursts, and measure PA saturation.

    Destructive; writes radio power config and keys RF. Requires `confirm=True`.
    """
    pending = await confirm_mod.gate(
        ctx,
        f"sweep TX power {powers} dBm on {port or 'the default port'} (keys real TX onto the mesh)",
        confirm,
    )
    if pending is not None:
        return cast(dict[str, Any], pending)
    return cast(
        dict[str, Any],
        await _off_loop(
            lambda: pa_sweep_mod.sweep(
                powers,
                band=band,
                port=port,
                meter_port=meter_port,
                channel_index=channel_index,
                attenuator_db=attenuator_db,
                burst_repeat=burst_repeat,
                tx_linger_s=tx_linger_s,
                settle_s=settle_s,
                reboot_between_steps=reboot_between_steps,
                override_duty_cycle=override_duty_cycle,
                restore_config=restore_config,
                confirm=True,
            )
        ),
    )


@ble_sniffer_tool()
def start_ble_sniff(
    port: str | None = None,
    duration_s: float = ble_sniffer.DEFAULT_DURATION_S,
    follow: str | None = None,
    only_advertising: bool = False,
    scan_follow_rsp: bool = False,
    rssi_cut_off: int | None = None,
) -> dict[str, Any]:
    """Start a background nRF BLE sniffer capture; poll via `get_ble_sniffer_status`."""
    return ble_sniffer.capture_start(
        port=port,
        duration_s=duration_s,
        follow=follow,
        only_advertising=only_advertising,
        scan_follow_rsp=scan_follow_rsp,
        rssi_cut_off=rssi_cut_off,
    )


@ble_sniffer_tool()
def stop_ble_sniff(job_id: str) -> dict[str, Any]:
    """Stop a running BLE sniffer capture and return its pcap summary."""
    return ble_sniffer.capture_stop(job_id)


@vanity_tool()
def start_vanity_grind(
    pattern: str | None = None,
    color: str | None = None,
    tol: int = 0,
    count: int = 1,
    device: int | None = None,
    timeout_s: float = vanity.DEFAULT_TIMEOUT_S,
) -> dict[str, Any]:
    """Start a background GPU grind for a matching node ID or color; saves hits to a 0600 file."""
    return vanity.grind_start(
        pattern=pattern,
        color=color,
        tol=tol,
        count=count,
        device=device,
        timeout_s=timeout_s,
    )


@vanity_tool()
def stop_vanity_grind(job_id: str) -> dict[str, Any]:
    """Stop a running GPU vanity grind job."""
    out = dict(vanity.grind_stop(job_id))
    if isinstance(out.get("hits"), list):
        out["hits"] = [
            {k: v for k, v in h.items() if k != "private_key"}
            for h in out["hits"]
            if isinstance(h, dict)
        ]
    return out


@app.tool()
async def apply_vanity_identity(
    ctx: Context,
    key_file: str | None = None,
    job_id: str | None = None,
    hit_index: int = 0,
    port: str | None = None,
    confirm: bool = False,
    verify: bool = True,
    verify_timeout_s: float = 75.0,
) -> dict[str, Any]:
    """Replace a node's X25519 identity from a local `key_file` or grind `job_id`.

    Irreversibly changes NodeNum/keys and reboots the board; requires `confirm=True`.
    """
    key = _load_vanity_key(key_file=key_file, job_id=job_id, hit_index=hit_index)
    pending = await confirm_mod.gate(
        ctx,
        f"replace the identity (NodeNum and keys) of the node on {port or 'the default port'}",
        confirm,
        irreversible=True,
    )
    if pending is not None:
        return cast(dict[str, Any], pending)
    return cast(
        dict[str, Any],
        await _off_loop(
            lambda: vanity.apply_key(
                private_key=key,
                port=port,
                confirm=True,
                verify=verify,
                verify_timeout_s=verify_timeout_s,
            )
        ),
    )
