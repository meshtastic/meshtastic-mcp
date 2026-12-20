# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Replay tools: simulated TCP Meshtastic devices, packet/frame injection, and CoT relay."""

from __future__ import annotations

import base64
import binascii
import threading
from datetime import UTC
from pathlib import Path
from typing import Any, Literal, cast

from fastmcp import Context
from fastmcp.exceptions import ToolError

from .. import config
from .. import confirm as confirm_mod
from .. import inject as inject_mod
from ..replay import ReplayParams
from ..replay import build as replay_build
from ..replay import capture as replay_capture
from ..replay import engine as replay_engine
from ..replay import fuzz as replay_fuzz
from ..replay import get_manager as get_replay_manager
from ..replay import sim as replay_sim
from ._app import app
from ._shared import _off_loop

_COT_RELAY: Any = None
_COT_LOCK = threading.Lock()


def _cot_data_dir() -> Path:
    return config.mcp_data_dir() / "cot_captures"


def _decode_psk_to_hex(raw: str, path: Path) -> str:
    """Decode a hex or base64 PSK line from `path` into lowercase hex bytes."""
    s = raw.strip()
    if s.lower().startswith("base64:"):
        b64 = s.split(":", 1)[1].strip()
        try:
            decoded = base64.b64decode(b64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ToolError(f"Invalid base64 PSK in {path}: {exc}") from exc
        if not decoded:
            raise ToolError(f"Empty base64 PSK in {path}")
        return decoded.hex()

    hex_cand = s[2:] if s.lower().startswith("0x") else s
    if hex_cand and len(hex_cand) % 2 == 0 and all(c in "0123456789abcdefABCDEF" for c in hex_cand):
        return hex_cand.lower()

    try:
        decoded = base64.b64decode(s, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ToolError(f"Beacon PSK in {path} must be hex or valid base64: {exc}") from exc
    if not decoded:
        raise ToolError(f"Empty PSK in {path}")
    return decoded.hex()


def _safe_session_name(session: str) -> str:
    if (
        not session
        or session in (".", "..")
        or "/" in session
        or "\\" in session
        or "\x00" in session
        or Path(session).is_absolute()
        or Path(session).name != session
    ):
        raise ValueError(f"invalid session name {session!r}: must be a single path component")
    return session


def _parse_iso_epoch(s: str) -> int:
    from datetime import datetime

    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return int(dt.timestamp())


def _load_replay_capture(
    source: str,
    *,
    kind: str,
    limit_nodes: int,
    sim_nodes: int,
    sim_days: int,
    sim_seed: int,
    sim_start: int | None,
    channels: list[dict[str, Any]] | None = None,
    sim_profile: str | dict[str, Any] | None = None,
) -> Any:
    if kind == "sim" or source in ("sim", *replay_sim.PRESETS):
        preset = "meshcon" if source in ("sim", "meshcon") else source
        override: dict[str, Any] | None = None
        if sim_profile is not None:
            if isinstance(sim_profile, str):
                import json

                sim_profile = json.loads(sim_profile)
            if not isinstance(sim_profile, dict):
                raise ValueError("sim_profile must be a JSON object/dict of profile overrides")
            override = sim_profile
        prof = replay_sim.preset_profile(preset, override)
        return replay_sim.generate(
            nodes=sim_nodes, days=sim_days, seed=sim_seed, start=sim_start, profile=prof
        )
    if kind == "auto":  # the file's suffix decides only when no format was named
        if source.endswith(".jsonl"):
            kind = "jsonl"
        elif source.endswith(".mtcap"):
            kind = "mtcap"
    if kind == "jsonl":
        return replay_capture.from_recorder_jsonl(source)
    if kind == "mtcap":
        return replay_capture.from_mtcap(source, limit_nodes=max(limit_nodes, 0))
    return replay_capture.from_sqlite(source, limit_nodes=limit_nodes, channel_specs=channels)


# ---------- Replay reads ---------------------------------------------------


@app.tool()
def get_replay_status(
    session_id: str | None = None,
    include_fuzz_presets: bool = False,
) -> dict[str, Any]:
    """Get replay session status (omit `session_id` for all), or list fuzz presets."""
    out = get_replay_manager().status(session_id)
    if not include_fuzz_presets:
        return out
    gated = {
        "evil_twin_interval": "evil_twin",
        "flooder_rate": "flooder",
        "gps_spoofer_interval": "gps_spoofer",
        "forged_acks_interval": "forged_acks",
        "rogue_admin_interval": "rogue_admin",
        "waypoint_spam_interval": "waypoint_spam",
        "ninja_flood_interval": "ninja_flood",
        "ninja_flood_batch": "ninja_flood",
    }
    presets: dict[str, dict[str, Any]] = {}
    for nm in replay_fuzz.PRESET_NAMES:
        cfg = replay_fuzz.preset(nm)
        enabled = {}
        for k in cfg.__dataclass_fields__:
            if k in ("seed", "name"):
                continue
            v = getattr(cfg, k)
            gate = gated.get(k)
            if v and not (gate and not getattr(cfg, gate)):
                enabled[k] = v
        presets[nm] = enabled
    return {**out, "fuzz_presets": presets}


@app.tool()
def get_cot_relay_status() -> dict[str, Any]:
    """Get live ATAK/iTAK CoT relay state, connected peers, and captured event counts."""
    if _COT_RELAY is None:
        return {"running": False}
    return _COT_RELAY.status()


# ---------- Replay writes --------------------------------------------------


@app.tool()
def start_replay(
    source: str = "meshcon",
    kind: Literal["auto", "sim", "sqlite", "jsonl", "mtcap"] = "auto",
    host: str = "0.0.0.0",
    port: int = 4403,
    speed: float = 1.0,
    rate: float | None = None,
    duration: float | None = None,
    loop: bool = False,
    limit_nodes: int = 200,
    sim_nodes: int = 800,
    sim_days: int = 3,
    sim_seed: int = 1337,
    fuzz: str | dict[str, Any] | None = None,
    fuzz_seed: int = 0,
    options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Start a simulated TCP or serial Meshtastic device streaming a preset or capture (`options`
    for extras).

    `source`: `meshcon`, `burningman`, `defcon`, `conference-stress`, `*.db`, `*.jsonl`, or
    `*.mtcap`.
    """
    opts = dict(options or {})
    allowed_opts = {
        "max_gap",
        "start",
        "end",
        "node_delay",
        "channels",
        "announce_interval",
        "stats_interval",
        "dupe_every",
        "modem_preset",
        "firmware_edition",
        "firmware_version",
        "observer_lat",
        "observer_lon",
        "observer_num",
        "sim_profile",
        "mdns",
        "local_metrics_interval",
        "clock_anchor",
        "hold",
        "beacon_listen",
        "serial",
        "serial_baud",
        "canned_messages",
    }
    bad_opts = sorted(set(opts) - allowed_opts)
    if bad_opts:
        raise ToolError(f"Unknown replay options: {', '.join(bad_opts)}")

    def _opt_bool(name: str, default: bool) -> bool:
        val = opts.get(name, default)
        if not isinstance(val, bool):
            raise ToolError(f"Replay option `{name}` must be a boolean, got {val!r}")
        return val

    def _opt_opt_bool(name: str) -> bool | None:
        val = opts.get(name)
        if val is not None and not isinstance(val, bool):
            raise ToolError(f"Replay option `{name}` must be a boolean, got {val!r}")
        return val

    def _opt_int(name: str, default: int) -> int:
        val = opts.get(name, default)
        if isinstance(val, bool) or not isinstance(val, int):
            raise ToolError(f"Replay option `{name}` must be an integer, got {val!r}")
        return val

    def _opt_opt_int(name: str) -> int | None:
        val = opts.get(name)
        if val is not None and (isinstance(val, bool) or not isinstance(val, int)):
            raise ToolError(f"Replay option `{name}` must be an integer, got {val!r}")
        return val

    def _opt_float(name: str, default: float) -> float:
        val = opts.get(name, default)
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise ToolError(f"Replay option `{name}` must be a number, got {val!r}")
        return float(val)

    max_gap = _opt_float("max_gap", 20.0)
    node_delay = _opt_float("node_delay", 0.01)
    announce_interval = _opt_float("announce_interval", 0.0)
    stats_interval = _opt_float("stats_interval", 5.0)
    dupe_every = _opt_int("dupe_every", 0)
    observer_lat = _opt_opt_int("observer_lat")
    observer_lon = _opt_opt_int("observer_lon")
    obs_num = _opt_opt_int("observer_num")
    clock_anchor = _opt_opt_int("clock_anchor")
    hold = _opt_bool("hold", False)
    beacon_listen = _opt_bool("beacon_listen", False)
    mdns = _opt_opt_bool("mdns")
    local_metrics_interval = _opt_float("local_metrics_interval", 300.0)
    serial_opt = opts.get("serial")
    if serial_opt is not None and not isinstance(serial_opt, str):
        raise ToolError(f"Replay option `serial` must be a string, got {serial_opt!r}")
    serial_baud = _opt_int("serial_baud", 38400)
    canned_messages = opts.get("canned_messages", "Hi|Bye|Yes|No|Ok")
    if not isinstance(canned_messages, str):
        raise ToolError(
            f"Replay option `canned_messages` must be a string, got {canned_messages!r}"
        )

    def _opt_iso(name: str) -> int | None:
        val = opts.get(name)
        if val is None:
            return None
        if not isinstance(val, str) or not val.strip():
            raise ToolError(f"Replay option `{name}` must be an ISO-8601 string, got {val!r}")
        return _parse_iso_epoch(val)

    fw_ver = opts.get("firmware_version")
    if fw_ver is not None and not isinstance(fw_ver, str):
        raise ToolError(f"Replay option `firmware_version` must be a string, got {fw_ver!r}")

    try:
        sim_start = None
        s_epoch = _opt_iso("start")
        e_epoch = _opt_iso("end")
        is_sim = kind == "sim" or source in ("sim", *replay_sim.PRESETS)
        if is_sim and s_epoch is None:
            import time as _t

            sim_start = int(_t.time()) - sim_days * 86400
        cap = _load_replay_capture(
            source,
            kind=kind,
            limit_nodes=limit_nodes,
            sim_nodes=sim_nodes,
            sim_days=sim_days,
            sim_seed=sim_seed,
            sim_start=sim_start,
            channels=opts.get("channels"),
            sim_profile=opts.get("sim_profile"),
        )
        params = ReplayParams(
            host=host,
            port=port,
            speed=speed,
            rate=rate,
            duration=duration,
            max_gap=max_gap,
            start=s_epoch,
            end=e_epoch,
            loop=loop,
            limit_nodes=limit_nodes,
            node_delay=node_delay,
            announce_interval=announce_interval,
            stats_interval=stats_interval,
            dupe_every=dupe_every,
            modem_preset=str(opts.get("modem_preset", "LONG_FAST")),
            firmware_edition=str(opts.get("firmware_edition", "VANILLA")),
            firmware_version=fw_ver,
            observer_lat=observer_lat,
            observer_lon=observer_lon,
            clock_anchor=clock_anchor,
            hold=hold,
            beacon_listen=beacon_listen,
            observer_num=obs_num if obs_num is not None else replay_engine.OBSERVER_NUM,
            fuzz=replay_fuzz.from_spec(fuzz, seed=fuzz_seed),
            mdns=mdns,
            local_metrics_interval=local_metrics_interval,
            serial=serial_opt,
            serial_baud=serial_baud,
            canned_messages=canned_messages,
        )
        return get_replay_manager().start(cap, params)
    except (replay_engine.PortInUseError, replay_engine.SerialOpenError, ValueError) as exc:
        raise ToolError(str(exc)) from exc


@app.tool()
def stop_replay(session_id: str | None = None) -> dict[str, Any]:
    """Stop one replay session by ID, or omit `session_id` to stop all running sessions."""
    return get_replay_manager().stop(session_id)


@app.tool()
def inject_replay_packet(
    session_id: str,
    kind: Literal[
        "text",
        "position",
        "waypoint",
        "nodeinfo",
        "beacon",
        "traceroute",
        "fileinfo",
        "client_notification",
        "raw",
    ],
    payload: dict[str, Any] | None = None,
    from_node: int | None = None,
    to_node: int | None = None,
    channel: str = "LongFast",
    count: int = 1,
    fuzz: bool = False,
) -> dict[str, Any]:
    """Inject synthetic packets or FromRadio frames into a running replay session.

    Use `payload` for kind-specific fields (e.g. `body`, `lat`/`lon`, `file_name`, `variant`).
    """
    data = dict(payload or {})
    # Reject raw PSK/secret keys in tool arguments.
    for forbidden in ("offer_channel_psk_hex", "psk", "private_key"):
        if forbidden in data:
            raise ToolError(f"Secret field `{forbidden}` is not accepted in tool arguments")

    n = max(1, count)
    if kind == "fileinfo":
        file_name = str(data.get("file_name") or "file.bin")
        size_bytes = int(data.get("size_bytes", 0))
        msgs = [
            replay_build.fromradio_from_kind(
                "fileinfo",
                {
                    "file_name": file_name if n == 1 else f"{file_name}.{i}",
                    "size_bytes": size_bytes,
                },
            )
            for i in range(n)
        ]
        return get_replay_manager().inject_fromradio(session_id, msgs)

    if kind == "client_notification":
        msgs = [replay_build.fromradio_from_kind("client_notification", data) for _ in range(n)]
        return get_replay_manager().inject_fromradio(session_id, msgs)

    if kind == "beacon":
        if "offer_channel_psk_file" in data:
            psk_path = Path(str(data.pop("offer_channel_psk_file"))).expanduser().resolve()
            if not psk_path.is_file():
                raise ToolError(f"Beacon PSK file not found: {psk_path}")
            psk_lines = [
                ln.strip() for ln in psk_path.read_text(encoding="utf-8").splitlines() if ln.strip()
            ]
            if not psk_lines:
                raise ToolError(f"Beacon PSK file is empty: {psk_path}")
            data["offer_channel_psk_hex"] = _decode_psk_to_hex(psk_lines[0], psk_path)
        data.setdefault("message", "Mesh beacon — join the network")
        data.setdefault("offer_region", "US")
        data.setdefault("offer_preset", "LONG_FAST")

    if kind == "traceroute":
        dest = int(data.get("destination_node", 0x0A1B2C3F))
        frm = from_node if from_node is not None else dest
        to = to_node if to_node is not None else replay_build.BROADCAST
        route = data.get("route")
        if route:
            effective_route = route
        elif frm != dest:
            effective_route = [frm, dest]
        else:
            effective_route = [0x0A1B2C3D, 0x0A1B2C3E, dest]
        tr_args = {
            "route": effective_route,
            "snr_towards": data.get("snr_towards"),
            "route_back": data.get("route_back"),
            "snr_back": data.get("snr_back"),
            "request_id": data.get("request_id", 0),
        }
        pkts = [
            replay_build.from_kind("traceroute", tr_args, from_node=frm, to_node=to)
            for _ in range(n)
        ]
        return get_replay_manager().inject(session_id, pkts, channel=channel, fuzz=fuzz)

    frm = from_node if from_node is not None else 0x0A1B2C3D
    to = to_node if to_node is not None else replay_build.BROADCAST
    pkts = [replay_build.from_kind(kind, data, from_node=frm, to_node=to) for _ in range(n)]
    return get_replay_manager().inject(session_id, pkts, channel=channel, fuzz=fuzz)


@app.tool()
async def inject_radio_frame(
    ctx: Context,
    mode: Literal["text", "raw", "admin", "ciphertext", "fuzz"] = "text",
    payload: dict[str, Any] | None = None,
    from_node: str = "0xdeadbeef",
    to: str | None = None,
    channel_index: int = 0,
    encrypt: bool = True,
    confirm: bool = False,
    port: str | None = None,
) -> dict[str, Any]:
    """Forge an over-the-air frame into a connected board's RX pipeline. Requires `confirm=True`.

    Target must enable `MESHTASTIC_ENABLE_FRAME_INJECTION=1` (or portduino sim).
    """
    pending = await confirm_mod.gate(
        ctx, f"inject a forged {mode} frame into {port or 'the default port'}", confirm
    )
    if pending is not None:
        return cast(dict[str, Any], pending)
    data = dict(payload or {})
    return await _off_loop(
        lambda: inject_mod.inject_frame(
            mode=mode,
            body=data.get("body"),
            portnum=data.get("portnum"),
            payload_hex=str(data.get("payload_hex", "")),
            ciphertext_hex=str(data.get("ciphertext_hex", "")),
            long_name=str(data.get("long_name", "INJECTED")),
            short_name=str(data.get("short_name", "INJ")),
            session_hex=str(data.get("session_hex", "")),
            from_node=from_node,
            to=to,
            channel_index=channel_index,
            packet_id=data.get("packet_id"),
            want_response=bool(data.get("want_response", False)),
            encrypt=encrypt,
            pki=bool(data.get("pki", False)),
            public_key_b64=data.get("public_key_b64"),
            fuzz_count=int(data.get("fuzz_count", 10)),
            fuzz_seed=int(data.get("fuzz_seed", 1)),
            confirm=True,
            port=port,
        )
    )


@app.tool()
def start_cot_relay(port: int = 8087, session: str | None = None) -> dict[str, Any]:
    """Start an unauthenticated plain-TCP CoT relay for ATAK/iTAK: saves XML to disk and
    rebroadcasts to all connected peers (stop with `stop_cot_relay`).
    """
    global _COT_RELAY
    from datetime import datetime

    from ..replay.cot_relay import CotRelay

    try:
        name = (
            _safe_session_name(session) if session else datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
        )
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    with _COT_LOCK:
        if _COT_RELAY is not None:
            raise ToolError("a relay is already running; call stop_cot_relay first")
        relay = CotRelay(outdir=_cot_data_dir() / name, port=port)
        try:
            bound = relay.start()
        except OSError as exc:
            raise ToolError(f"could not bind port {port}: {exc}") from exc
        _COT_RELAY = relay
    return {"started": True, "port": bound, **relay.status()}


@app.tool()
def stop_cot_relay() -> dict[str, Any]:
    """Stop the running CoT relay and close its capture files."""
    global _COT_RELAY
    with _COT_LOCK:
        if _COT_RELAY is None:
            return {"running": False}
        relay, _COT_RELAY = _COT_RELAY, None
    final = relay.status()
    relay.stop()
    return {"stopped": True, **final}
