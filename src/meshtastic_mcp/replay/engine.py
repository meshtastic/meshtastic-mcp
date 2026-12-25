# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Replay engine — a simulated Meshtastic TCP and WebSocket (or serial) device.

The inverse of the recorder: instead of subscribing to a live mesh and writing
packets out, this *serves* a :class:`~meshtastic_mcp.replay.capture.Capture` as
a network device. An app (or the meshtastic Python lib) connects to the listen port,
performs the standard want-config handshake, and then receives a paced stream of
the captured packets — restamped to "now" — exactly as if a radio were sitting
in the mesh.

This is a from-scratch implementation of the Meshtastic stream protocol
(``0x94 0xc3`` + big-endian uint16 length + protobuf) and the two-phase
want-config handshake. The same port serves firmware's WebSocket phone API at
``/api/v1/ws`` (see :mod:`.ws`), told apart by the client's first bytes. It shares
nothing with any external replay tool; it only reuses the project's bundled
meshtastic protobufs.

The same stream is what a radio's UART carries in ``serial.mode PROTO``, so a
session can serve on a serial line instead (``ReplayParams.serial``): a pty of
its own, or an existing tty such as an emulator's UART. See :mod:`.serial_link`.

Sessions run in background threads under a process-global :class:`ReplayManager`
so the MCP tools can ``start`` / ``status`` / ``stop`` them without blocking.
"""

from __future__ import annotations

import contextlib
import os
import queue
import random
import socket
import statistics
import struct
import threading
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Protocol

from meshtastic.protobuf import (
    admin_pb2,
    channel_pb2,
    config_pb2,
    mesh_pb2,
    module_config_pb2,
    portnums_pb2,
    telemetry_pb2,
)

from ..recorder.recorder import _default_dir as _recorder_default_dir
from ..recorder.rotating import _RotatingJsonl
from . import mdns as _mdns
from . import serial_link as _serial
from . import ws as _ws
from .capture import Capture, node_to_nodeinfo
from .fuzz import FuzzConfig, Fuzzer

# What firmware's External Notification module answers a ringtone request with until one
# is set (src/modules/ExternalNotificationModule.cpp).
FIRMWARE_DEFAULT_RINGTONE = (
    "24:d=32,o=5,b=565:f6,p,f6,4p,p,f6,p,f6,2p,p,b6,p,b6,p,b6,p,b6,"
    "p,b,p,b,p,b,p,b,p,b,p,b,p,b,p,b,1p.,2p.,p"
)

# Portnum for TRACEROUTE_APP — mirrored from portnums_pb2 for readability.
_TRACEROUTE_APP = portnums_pb2.PortNum.TRACEROUTE_APP  # 70


def _replay_log_dir() -> Path:
    """Per-session replay lifecycle logs, alongside the recorder's `.mtlog/`.

    Every replay session gets its own append-only JSONL
    (`<data_dir>/replay-logs/<session_id>.jsonl`) recording lifecycle events
    (start/connect/disconnect/stop) and a final traffic+fuzz summary — so a
    soak-test run can be analyzed after the fact without having had to poll
    `replay_status()` live and capture it yourself. Shares the recorder's data
    dir resolution (`$MESHTASTIC_MCP_DATA_DIR` override / platformdirs / cwd)
    so both land under the same root.
    """
    return _recorder_default_dir().parent / "replay-logs"


START1 = 0x94
START2 = 0xC3

# How long a new connection may stay silent before it is served as a stream client; a
# WebSocket client opens with its upgrade request.
SNIFF_WAIT_S = 0.5

# want_config nonces as firmware's PhoneAPI reads them: 69420 (SPECIAL_NONCE_ONLY_CONFIG)
# skips the node DB, 69421 (SPECIAL_NONCE_ONLY_NODES) sends only the node's own NodeInfo
# and the node DB, and any other nonce sends both. Android and Apple send 69420 then
# 69421; meshtastic-python sends one random nonce.
NONCE_NODELESS = 69420
NONCE_CONFIG = NONCE_NODELESS  # backwards-compatible alias
NONCE_DB = 69421

# A radio's want-config carries every channel slot, unused ones DISABLED; strict clients
# (Apple) refuse a channel set that is missing any slot.
MAX_CHANNELS = 8

# Synthetic observer node the app connects "as" (must not collide with capture).
# Overridable so multiple replay instances can present distinct radios (node num, device id,
# and the mDNS identity all derive from this) — required for driving app node-SWITCH flows.
OBSERVER_NUM = int(
    os.environ.get("MESHTASTIC_REPLAY_OBSERVER_NUM", str(0x42524331)), 0
)  # default "BRC1"
# Opaque 8-byte admin session passkey the replay device hands a client in its
# get_owner_response. Value is irrelevant (replay is read-only / tx disabled);
# strict clients only need *a* passkey to finish their post-NodeDB seeding step.
OWNER_SESSION_PASSKEY = b"replay01"

# Default DeviceMetadata.firmware_version reported for each firmware edition when the
# caller does not override it. Event editions report the real event build served by
# api.meshtastic.org/resource/eventFirmware so a replay of that event drives the app's
# event-info build comparison exactly as a live event node would; everything else keeps
# the historical placeholder. Update the event values as the published builds advance.
DEFAULT_FIRMWARE_VERSION = "2.7.8"
EVENT_FIRMWARE_VERSIONS = {
    "DEFCON": "2.8.0.c800fc8",
}


def firmware_version_for(edition: str, override: str | None) -> str:
    """Resolve the reported firmware version: caller override wins, else per-edition default."""
    if override:
        return override
    return EVENT_FIRMWARE_VERSIONS.get(edition, DEFAULT_FIRMWARE_VERSION)


class _Conn(Protocol):
    """What the engine needs of a client connection: a TCP socket, or a
    :class:`~meshtastic_mcp.replay.serial_link.SerialLink`."""

    def recv(self, n: int, /) -> bytes: ...
    def sendall(self, data: bytes, /) -> None: ...
    def shutdown(self, how: int, /) -> None: ...
    def close(self) -> None: ...


class PortInUseError(RuntimeError):
    """Raised when the replay listen port is already taken (clear, actionable)."""


class SerialOpenError(RuntimeError):
    """Raised when the serial line a session was asked to serve on cannot be opened."""


# Synthetic "Replay Clock" node that posts progress messages into the mesh.
ANNOUNCER_NUM = 0x5245504C  # "REPL"
TEXT_MESSAGE_APP = 1
TELEMETRY_APP = portnums_pb2.PortNum.TELEMETRY_APP  # 67


def _format_eta(seconds: float) -> str:
    s = max(0, int(seconds))
    return f"~{s // 60}m {s % 60}s left" if s >= 60 else f"~{s}s left"


def _representative_radio_metrics(
    packets: list[tuple[int, bytes, str]],
) -> tuple[float, float]:
    """Median radio load from captured DeviceMetrics, for observer LocalStats."""
    channel_utilization: list[float] = []
    air_util_tx: list[float] = []
    packet = mesh_pb2.MeshPacket()
    telemetry = telemetry_pb2.Telemetry()
    for _rx_time, raw, _channel in packets:
        packet.Clear()
        try:
            packet.ParseFromString(raw)
        except Exception:
            continue
        if (
            packet.WhichOneof("payload_variant") != "decoded"
            or packet.decoded.portnum != TELEMETRY_APP
        ):
            continue
        telemetry.Clear()
        try:
            telemetry.ParseFromString(packet.decoded.payload)
        except Exception:
            continue
        if telemetry.WhichOneof("variant") != "device_metrics":
            continue
        metrics = telemetry.device_metrics
        if metrics.HasField("channel_utilization"):
            channel_utilization.append(float(metrics.channel_utilization))
        if metrics.HasField("air_util_tx"):
            air_util_tx.append(float(metrics.air_util_tx))

    channel = statistics.median(channel_utilization) if channel_utilization else 0.0
    air = statistics.median(air_util_tx) if air_util_tx else 0.0
    channel = min(100.0, max(0.0, channel))
    air = min(channel, max(0.0, air))
    return round(channel, 3), round(air, 4)


def local_ips() -> list[str]:
    """Best-effort list of this host's IPs (so a user knows where to point an app)."""
    ips = {"127.0.0.1"}
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    return sorted(ips)


# ── Frame helpers ────────────────────────────────────────────────────────────
def _frame(payload: bytes) -> bytes:
    return bytes([START1, START2]) + struct.pack(">H", len(payload)) + payload


def _set_send_timeout(sock: socket.socket, seconds: float) -> None:
    """Bound only `send()`/`sendall()` on `sock`, leaving `recv()` blocking indefinitely.

    Root-cause note (found 2026-07-01 investigating spurious ~10-290s disconnects
    against a real Android app, reproduced with fuzz completely off): the old code
    called `sock.settimeout(seconds)`, which in Python governs *every* blocking
    call on the socket — recv() as well as send(). This protocol is push-mostly
    (FromRadio flows server→client continuously; ToRadio flows client→server only
    for user-initiated actions / occasional heartbeats), so idle gaps on the read
    side of many seconds — or minutes — are completely normal, not a sign of a
    stuck client. With a shared 10s timeout, `_read_toradio()`'s `sock.recv(1)`
    would raise `TimeoutError("timed out")` the moment the client went 10s without
    sending anything, and `_accept_loop` caught that as `(OSError, ConnectionError)`
    and tore down an otherwise-healthy connection — misreported as the *app*
    stalling when it was actually the server's own read-side timeout firing.
    `SO_SNDTIMEO` is a genuine kernel-level option that only bounds send()s
    (protects the server's push loop from a receiver that stops draining its
    socket buffer, e.g. under `fuzz`'s flooder or a slow/backgrounded app) and
    leaves recv() to block forever, matching this protocol's real traffic shape.
    No-op (falls back to the old shared-timeout behavior) on platforms without
    `SO_SNDTIMEO` (Windows) — fine since replay is a dev/CI tool, not prod.
    """
    if seconds <= 0:
        return
    if hasattr(socket, "SO_SNDTIMEO"):
        secs = int(seconds)
        usecs = int((seconds - secs) * 1_000_000)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDTIMEO, struct.pack("ll", secs, usecs))
    else:  # pragma: no cover - Windows fallback
        sock.settimeout(seconds)


def _recv_exact(sock: _Conn, n: int) -> bytes | None:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def _read_toradio(sock: _Conn) -> mesh_pb2.ToRadio | None:
    """Block until one full ToRadio frame is read; None on EOF."""
    state = 0
    while True:
        b = sock.recv(1)
        if not b:
            return None
        byte = b[0]
        if state == 0 and byte == START1:
            state = 1
        elif state == 1 and byte == START2:
            break
        else:
            state = 1 if byte == START1 else 0
    hdr = _recv_exact(sock, 2)
    if hdr is None:
        return None
    (length,) = struct.unpack(">H", hdr)
    payload = _recv_exact(sock, length) if length else b""
    if payload is None:
        return None
    return _parse_toradio(payload)


def _parse_toradio(payload: bytes) -> mesh_pb2.ToRadio:
    tr = mesh_pb2.ToRadio()
    try:
        tr.ParseFromString(payload)
    except Exception:
        return mesh_pb2.ToRadio()
    return tr


# ── Session ──────────────────────────────────────────────────────────────────
@dataclass
class ReplayParams:
    host: str = "0.0.0.0"
    port: int = 4403
    speed: float = 1.0  # playback multiplier (preserves cadence)
    rate: float | None = None  # steady packets/sec (ignores capture timing)
    # compress the whole windowed capture into this many wall-clock seconds
    # (derives a steady rate = packets / duration); takes precedence over rate.
    duration: float | None = None
    max_gap: float = 20.0  # cap idle seconds between packets
    start: int | None = None  # window start epoch
    end: int | None = None  # window end epoch
    loop: bool = False
    # Play the window once per connection, then stay connected and quiet; a client
    # that hangs up or is preempted can reconnect, as with a radio. Ignored with `loop`.
    hold: bool = False
    limit_nodes: int = 200
    node_delay: float = 0.01  # spacing between NodeInfos during DB download
    fuzz: FuzzConfig | None = None  # fault-injection / adversary layer (None = clean)
    # observer (connected node) position; None => derive from the capture center
    observer_lat: int | None = None
    observer_lon: int | None = None
    # Synthetic observer node num this session presents as. Defaults to the process-wide
    # OBSERVER_NUM (env-overridable), but each concurrent session can be given a distinct
    # value so ReplayManager.start() can run more than one session without identity collisions.
    observer_num: int = OBSERVER_NUM
    modem_preset: str = "LONG_FAST"  # advertised LoRa preset
    firmware_edition: str = "VANILLA"  # drives the app's event banner (e.g. DEFCON, HAMVENTION)
    # Reported DeviceMetadata.firmware_version. None => a per-edition default (see
    # EVENT_FIRMWARE_VERSIONS): event editions report the real event build so the app's
    # event-info build comparison behaves like a live event node instead of a placeholder.
    firmware_version: str | None = None
    # Replay Clock: post a kickoff + periodic "ETA — done/total" to the busiest
    # channel so you can see, from inside the app, that it's a replay. 0 = off.
    announce_interval: float = 0.0
    # Advertise ModuleConfig.mesh_beacon with FLAG_LISTEN_ENABLED in the config phase, so
    # the app treats the connected device as listening for MESH_BEACON_APP packets.
    beacon_listen: bool = False
    # Observer LocalStats cadence while replay packets flow. The initial snapshot is
    # always sent before the bulk node DB; 0 disables only periodic updates.
    stats_interval: float = 5.0
    # Simulate a duplicate radio RX every Nth replay packet so LocalStats duplicate
    # accounting is observable. Firmware suppresses these before the app; 0 disables.
    dupe_every: int = 0
    # true SO_SNDTIMEO seconds; a stalled app can't hang our sends. 0 = none
    send_timeout: float = 10.0
    # mDNS/Bonjour advertisement (`_meshtastic._tcp` like real firmware, so
    # apps discover the session without manual IP entry). None = auto: on
    # unless bound loopback-only; True/False force. Best-effort — a missing
    # backend degrades to a hint in status, never a failure.
    mdns: bool | None = None
    # Local device metrics: emit a DEVICE_METRICS telemetry packet from the
    # connected/observer node every N seconds (like real firmware reporting its
    # own battery/chutil/air-util/uptime), so the app's "Device Metrics" view for
    # the device it's connected to populates and updates. chutil tracks the live
    # replay load. Seconds; 0 = off. Default 300 (5 min).
    local_metrics_interval: float = 300.0
    # Epoch the capture's last packet is stamped as. None stamps every packet and
    # node-DB entry with the wall clock as it is sent. Set, the window keeps its own
    # spacing and ends at this instant, so sessions sharing an anchor give their apps
    # identical last-heard and message times whenever each one connects.
    clock_anchor: int | None = None
    # Serve on a serial line instead of TCP (see `serial_link`): "pty" creates a
    # pseudo-terminal whose slave path a client opens like a USB serial radio; any
    # other value is the path of an existing tty to attach to as the radio — an
    # emulator's UART pty, a USB-UART adapter. None = TCP on host:port.
    serial: str | None = None
    # The radio's canned messages (the Canned Message module's list, `|`-separated), handed
    # to a client that asks with `get_canned_message_module_messages_request`. Default is
    # the firmware's own.
    canned_messages: str = "Hi|Bye|Yes|No|Ok"
    # Line speed: set on a device, and the pace bytes are written to a pty at.
    # Default is the firmware serial module's. 0 = unpaced pty (device: 115200).
    serial_baud: int = _serial.DEFAULT_BAUD


@dataclass
class _SessionState:
    id: str
    params: ReplayParams
    capture_label: str
    packets_total: int
    started_at: float
    stop: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None
    client_addr: str | None = None
    packets_sent: int = 0
    injected: int = 0
    stats_sent: int = 0  # LOCAL_STATS telemetry emitted for the observer node
    stats_dupes: int = 0
    dupe_source_packets: int = 0
    # wall-clock time the current connection's stream began emitting packets and
    # the streamed-packet count at that instant, so status can report the
    # *achieved* stream rate (self-verifying stress tests). Reset per connection
    # so idle gaps between a disconnect and a reconnect don't dilute the rate.
    stream_started_at: float | None = None
    pass_complete: bool = False  # the current connection has received the whole window
    stream_base: int = 0
    local_metrics_sent: int = 0  # DEVICE_METRICS telemetry emitted for the local node
    connected: bool = False
    transport: str | None = None  # "tcp", "websocket" or "serial" for the connected client
    # The current client has finished a handshake that included the node DB (its
    # config_complete_id went out). On TCP a client is connected only once it opens a
    # socket; on a serial line `connected` just means the line is open, so this is the
    # signal that the app on the far end is there and listening.
    synced: bool = False
    error: str | None = None
    ended: bool = False


class ReplaySession:
    """One TCP listener (or serial line) serving a capture to a single connected client."""

    def __init__(self, sid: str, capture: Capture, params: ReplayParams):
        # Own a private copy: the session mutates rate (below) and port (in
        # start(), for port=0 auto-pick), and a caller's ReplayParams must not
        # change as a side effect of handing it in.
        params = replace(params)
        window = capture.window(params.start, params.end)
        # `duration` compresses the whole windowed capture into a fixed wall-clock
        # span: derive the steady rate from the packet count so "replay the whole
        # of X in T seconds" is exact regardless of how many packets X holds. It
        # overrides `rate` (the more specific intent wins).
        if params.duration is not None:
            if params.duration <= 0:
                raise ValueError(f"duration must be > 0 seconds (got {params.duration})")
            if window:
                params.rate = len(window) / params.duration
        if params.dupe_every < 0:
            raise ValueError(f"dupe_every must be >= 0 packets (got {params.dupe_every})")
        self.capture = capture
        self.params = params
        self.window = window
        # Ground the observer's advertised radio load in the capture itself rather
        # than in synthetic noise: the median of every DeviceMetrics sample in the
        # replay window. Computed once — the window never changes.
        self._channel_utilization, self._air_util_tx = _representative_radio_metrics(window)
        self._clock_shift, self._last_rx = _anchored_clock(
            capture.window(None, params.end), window, params.clock_anchor
        )
        # Guards the observer LocalStats counters. `_send_node_db` runs on the
        # reader thread and can re-enter on a second want_config_id while the
        # stream thread is already emitting periodic stats + counting duplicates.
        self._stats_lock = threading.Lock()
        self.state = _SessionState(
            id=sid,
            params=params,
            capture_label=capture.label,
            packets_total=len(window),
            started_at=time.time(),
        )
        self._srv: socket.socket | None = None
        self._client: _Conn | None = None  # currently-connected client, if any
        # Upgraded connections, so a preempt or stop can send their close frame.
        self._ws_conns: dict[_Conn, _ws.WebSocketConn] = {}
        # Ownership of the connection state changes hands only under this lock; the
        # event ends the owner's waits early when a newer client preempts it.
        self._owner_lock = threading.Lock()
        self._owner_cancel: threading.Event | None = None
        self._pty: _serial.Pty | None = None  # serial="pty": the pty this session owns
        self._advertiser: _mdns.Advertiser | None = None  # mDNS/Bonjour, if enabled
        # The config phase advertises only the first MAX_CHANNELS; traffic on a later
        # capture channel is dropped, since no slot carries it.
        self._channels = capture.channels[:MAX_CHANNELS]
        self._ch_index = {name: i for i, name in enumerate(self._channels)}
        self._unadvertised = set(capture.channels[MAX_CHANNELS:]) - set(self._ch_index)
        # live-injection queue: (MeshPacket, channel_name, fuzz) drained per client
        self._inject_q: queue.Queue[tuple[mesh_pb2.MeshPacket, str, bool]] = queue.Queue()
        # live-injection queue for top-level FromRadio messages (FileInfo, MyInfo, Config,
        # ModuleConfig, Channel, ...) -- the handshake-phase counterpart to _inject_q. These
        # oneofs are only ever sent during _send_config_phase/_send_node_db today, so there was
        # no way to exercise a handler for them (e.g. handleFileInfo) outside the initial
        # handshake window. Most app-side handlers don't gate on handshake state, so injecting
        # one mid-session is a legitimate way to fuzz/exercise that code path on demand.
        self._inject_fr_q: queue.Queue[mesh_pb2.FromRadio] = queue.Queue()
        # Nodes the client deleted (AdminMessage.remove_by_nodenum). Unlike firmware, which
        # re-adds a node the next time it's heard, the replay keeps them gone for the rest of
        # the session: left out of the node DB on reconnect, their packets dropped.
        self._removed_nodes: set[int] = set()
        self._injected_senders: set[int] = set()  # a node that spoke by inject() answers acks
        # Seconds between a want_ack send and the Routing packet that resolves it.
        self._ack_delay: tuple[float, float] = (0.5, 1.5)
        # Held across a sender's removed check and its write, and around a removal, so no
        # packet from a node goes out once its removal is recorded.
        self._removal_lock = threading.Lock()
        # Channels and LoRa config a client set over the admin API: served from then on
        # in place of the capture's, so a client that changes them sees its change.
        self._channel_overrides: dict[int, channel_pb2.Channel] = {}
        self._lora_override: config_pb2.Config.LoRaConfig | None = None
        # External Notification as a client set it (a radio out of the box has it off).
        self._extnotif = module_config_pb2.ModuleConfig.ExternalNotificationConfig()
        self.fuzzer: Fuzzer | None = (
            Fuzzer(params.fuzz, capture.nodes, self._ch_index) if params.fuzz else None
        )
        # Per-session lifecycle log — every session gets its own JSONL under
        # `_replay_log_dir()` so a soak-test run can be analyzed after the fact
        # (start/connect/disconnect/stop + a status snapshot at each transition)
        # without having had to poll `replay_status()` live yourself.
        self._log = _RotatingJsonl(_replay_log_dir() / f"{sid}.jsonl")
        self._log_event(
            "session_created",
            capture=capture.label,
            packets_total=len(window),
            params={
                "host": params.host,
                "port": params.port,
                "rate": params.rate,
                "duration": params.duration,
                "speed": params.speed,
                "loop": params.loop,
                "send_timeout": params.send_timeout,
                "fuzz": params.fuzz.name if params.fuzz else None,
            },
        )

    def _log_event(self, kind: str, **fields: Any) -> None:
        with contextlib.suppress(Exception):  # logging must never break the session
            self._log.write({"t": time.time(), "kind": kind, "session_id": self.state.id, **fields})

    # -- lifecycle --
    def start(self) -> None:
        if self.params.serial:
            self._start_serial()
            return
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            srv.bind((self.params.host, self.params.port))
        except OSError as exc:
            srv.close()
            self._log_event("bind_failed", error=str(exc))
            raise PortInUseError(
                f"cannot bind {self.params.host}:{self.params.port} ({exc}). "
                f"Another server is using it — stop it (replay_stop), or pass port=0 "
                f"to auto-pick a free port."
            ) from exc
        # port=0 -> OS picks a free port; surface the real one in status
        self.params.port = srv.getsockname()[1]
        srv.listen(4)
        srv.settimeout(1.0)
        self._srv = srv
        t = threading.Thread(target=self._accept_loop, name=f"replay-{self.state.id}", daemon=True)
        self.state.thread = t
        t.start()
        self._log_event("listening", host=self.params.host, port=self.params.port)
        # mDNS/Bonjour: advertise like real firmware so apps list the session.
        # Auto mode skips loopback-only binds (nothing off-host could connect) —
        # in any of its spellings: 127.0.0.0/8, `localhost`, or IPv6 `::1`.
        p = self.params
        loopback = p.host.startswith("127.") or p.host.lower() in ("localhost", "::1")
        enabled = p.mdns if p.mdns is not None else not loopback
        if enabled:
            self._advertiser = _mdns.Advertiser(
                f"Meshtastic Replay {self.capture.label}",
                self.params.port,
                _mdns.txt_records("RPLY", f"!{self.params.observer_num:08x}"),
            ).start()
            self._log_event("mdns", **self._advertiser.status())

    def stop(self) -> None:
        self._log_event("stop_requested")
        if self._advertiser is not None:
            self._advertiser.stop()
            self._advertiser = None
        self.state.stop.set()
        if self._srv is not None:
            try:
                self._srv.close()
            except OSError:
                pass
        # The client socket's recv() side is intentionally left blocking with no
        # timeout (see `_set_send_timeout`) since idle read gaps are normal for
        # this protocol — closing `_srv` alone won't unblock an already-accepted,
        # idly-connected client's `_read_toradio()`. shutdown() reliably interrupts
        # a blocking recv() from another thread (unlike close(), which risks an FD-
        # reuse race); best-effort since the client may have already disconnected.
        self._cancel_owner()
        if self._client is not None:
            self._close_client(self._client, _ws.CLOSE_GOING_AWAY)
        # A serial session holds its tty exclusively (open_device uses flock), and
        # the worker closes it only as it unwinds. A replacement session on the
        # same path must not race that close, so wait for the worker to finish
        # before reporting the stop complete. (Not from inside the worker itself.)
        thread = self.state.thread
        if (
            self.params.serial is not None
            and thread is not None
            and thread is not threading.current_thread()
        ):
            thread.join(timeout=5.0)

    # -- server loop --
    def _accept_loop(self) -> None:
        assert self._srv is not None
        serving: tuple[socket.socket, threading.Thread] | None = None
        try:
            while not self.state.stop.is_set():
                keep_listening = self.params.loop or self.params.hold
                if serving is not None and not serving[1].is_alive() and not keep_listening:
                    break  # the client hung up on its own; a non-loop session is done
                try:
                    client, addr = self._srv.accept()
                except TimeoutError:
                    continue
                except OSError:
                    break
                try:
                    client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    _set_send_timeout(client, self.params.send_timeout)
                except OSError:
                    # The client vanished between accept() and configuration (macOS raises
                    # EINVAL from setsockopt on a dead socket). Wait for the next client
                    # instead of tearing down the whole accept loop.
                    with contextlib.suppress(OSError):
                        client.close()
                    continue
                # Like firmware's APIServerPort, a new connection force-closes the
                # previous one. Apps open a fresh socket before giving up on the old
                # one, and Meshtastic-Apple holds a heartbeat-only socket open while it
                # sends want_config on a second, so serving clients in turn hangs it.
                if serving is not None and serving[1].is_alive():
                    self._log_event("client_preempted", client=self.state.client_addr)
                    self._cancel_owner()
                    self._close_client(serving[0], _ws.CLOSE_REPLACED)
                    serving[1].join(timeout=10.0)
                t = threading.Thread(
                    target=self._run_client,
                    args=(client, f"{addr[0]}:{addr[1]}"),
                    daemon=True,
                    name=f"replay-client-{self.state.id}",
                )
                serving = (client, t)
                t.start()
        finally:
            if serving is not None:
                self._close_client(serving[0], _ws.CLOSE_GOING_AWAY)
                serving[1].join(timeout=10.0)
            try:
                self._srv.close()
            except OSError:
                pass
            self._end_session()

    def _end_session(self) -> None:
        # Write the terminal log line *before* flipping `ended` so any
        # observer polling `state.ended` is guaranteed to see `session_ended`
        # already on disk (avoids a stop_requested-is-last race).
        self._log_event(
            "session_ended",
            packets_sent_total=self.state.packets_sent,
            error=self.state.error,
            fuzz=self.fuzzer.status() if self.fuzzer is not None else None,
        )
        self._log.close()
        self.state.ended = True

    def _cancel_owner(self) -> None:
        with self._owner_lock:
            if self._owner_cancel is not None:
                self._owner_cancel.set()

    def _run_client(self, client: _Conn, label: str) -> None:
        """Serve one connection (a TCP client, or a serial link) until it ends."""
        cancel = threading.Event()
        with self._owner_lock:
            if self._owner_cancel is not None:
                self._owner_cancel.set()
            self._owner_cancel = cancel
            self._client = client
            self.state.client_addr = label
            self.state.connected = True
            self.state.error = None  # clear any prior disconnect's error on a fresh connect
        self._log_event("client_connected", client=label)
        packets_before = self.state.packets_sent
        error: str | None = None
        try:
            self._serve_client(client, cancel)
        except (OSError, ConnectionError) as exc:
            error = str(exc)
        finally:
            # End this connection's injector workers (and any in-flight node-DB
            # send) so they do not linger until session stop and accumulate across
            # reconnects; a queued injection is handed back for the next client.
            cancel.set()
            self._ws_conns.pop(client, None)
            with contextlib.suppress(OSError):
                client.close()
            # A preempted connection must not touch its successor's state.
            with self._owner_lock:
                if self._client is client:
                    self.state.error = error
                    self.state.connected = False
                    self.state.transport = None
                    self.state.synced = False
                    self.state.pass_complete = False
                    self._client = None
                    self._owner_cancel = None
            self._log_event(
                "client_disconnected",
                client=label,
                error=error,
                packets_sent_this_connection=self.state.packets_sent - packets_before,
                packets_sent_total=self.state.packets_sent,
                fuzz=self.fuzzer.status() if self.fuzzer is not None else None,
            )

    # -- serial line (instead of the TCP listener) --
    def _open_serial(self) -> _serial.SerialLink:
        p = self.params
        if self._pty is not None:
            return self._pty.link(send_timeout=p.send_timeout, pace_baud=p.serial_baud)
        assert p.serial is not None
        return _serial.open_device(p.serial, p.serial_baud, send_timeout=p.send_timeout)

    def _start_serial(self) -> None:
        p = self.params
        assert p.serial is not None
        if p.serial_baud < 0:
            raise ValueError(f"serial_baud must be >= 0 (got {p.serial_baud})")
        # Open before the thread starts, so a wrong path fails `start()` itself
        # and the pty's path is in the first status.
        try:
            if p.serial == "pty":
                self._pty = _serial.Pty()
            first = self._open_serial()
        except OSError as exc:
            self._log_event("serial_open_failed", serial=p.serial, error=str(exc))
            raise SerialOpenError(f"cannot open serial {p.serial!r}: {exc}") from exc
        t = threading.Thread(
            target=self._serial_loop, args=(first,), name=f"replay-{self.state.id}", daemon=True
        )
        self.state.thread = t
        t.start()
        self._log_event("serial_open", serial=p.serial, path=first.path, baud=p.serial_baud)

    def _serial_loop(self, link: _serial.SerialLink | None) -> None:
        """The serial counterpart of `_accept_loop`: one link at a time.

        A serial line has a single far end, so there is no preempting: a link
        ends when that end goes away (an emulator that exits, an unplugged
        adapter) or stops reading for `send_timeout`. With `loop` the line is
        then served again: the session's own pty at once, a device as soon as it
        can be opened again.
        """
        try:
            while not self.state.stop.is_set():
                if link is None:
                    try:
                        link = self._open_serial()
                    except OSError as exc:
                        self.state.error = str(exc)
                        self.state.stop.wait(1.0)
                        continue
                self._run_client(link, f"serial:{link.path}")
                link = None
                if not self.params.loop:
                    break
                if self._pty is not None:
                    self._pty.discard_unread()
        finally:
            if link is not None:
                link.close()
            if self._pty is not None:
                self._pty.close()
            self._end_session()

    def _serve_client(self, client: _Conn, cancel: threading.Event | None = None) -> None:
        send_lock = threading.Lock()
        # The live stream thread for this connection, or None/dead. A serial
        # client can reconnect (a fresh want_config) after the old stream severed;
        # keyed on the thread's liveness, the next want_config restarts it. A bool
        # here never reset, so once set it blocked every restart.
        stream_thread: list[threading.Thread | None] = [None]
        conn: _ws.WebSocketConn | None = None
        # Only a TCP client can upgrade; a serial line carries the stream protocol alone.
        if isinstance(client, socket.socket) and _ws.is_upgrade_request(client, SNIFF_WAIT_S):
            conn = _ws.WebSocketConn(client)
            conn.handshake()
            self._ws_conns[client] = conn
        if isinstance(client, _serial.SerialLink):
            transport = "serial"
        else:
            transport = "tcp" if conn is None else "websocket"
        with self._owner_lock:
            if self._client is client:
                self.state.transport = transport
        self._log_event("transport", transport=transport)

        def read() -> mesh_pb2.ToRadio | None:
            if conn is None:
                return _read_toradio(client)
            msg = conn.recv()
            return None if msg is None else _parse_toradio(msg)

        # A worker thread's failed send severs the link and the reader below sees only
        # EOF, so the first reason is kept for the disconnect to report. A later send
        # that goes through means the link recovered, and clears it.
        send_error: list[str | None] = [None]

        def send_raw(fr: mesh_pb2.FromRadio) -> None:
            if conn is not None:
                payload = fr.SerializeToString()
                if self.fuzzer is not None:
                    payload = self.fuzzer.maybe_corrupt_frame(payload, framed=False)
                conn.send(payload)
                return
            data = _frame(fr.SerializeToString())
            if self.fuzzer is not None:
                data = self.fuzzer.maybe_corrupt_frame(data)
            with send_lock:
                client.sendall(data)

        def send(fr: mesh_pb2.FromRadio) -> None:
            try:
                send_raw(fr)
            except (OSError, ConnectionError) as exc:
                if send_error[0] is None and not (cancel is not None and cancel.is_set()):
                    send_error[0] = str(exc)
                if send_error[0] is not None:
                    raise ConnectionAbortedError(send_error[0]) from exc
                raise
            send_error[0] = None

        # injector: drains replay_inject()'d packets onto the live connection,
        # through the same send path (and optional fuzz mutator) as the stream.
        # `cancel` ends it with the connection (see _run_client), so reconnects do
        # not leave a worker per past connection blocked on the queue.
        threading.Thread(
            target=self._inject_loop,
            args=(send, cancel),
            daemon=True,
            name=f"replay-inject-{self.state.id}",
        ).start()
        # same, for raw top-level FromRadio injection (inject_fromradio()).
        threading.Thread(
            target=self._inject_fromradio_loop,
            args=(send, cancel),
            daemon=True,
            name=f"replay-inject-fr-{self.state.id}",
        ).start()
        # periodic local device metrics for the connected/observer node.
        if self.params.local_metrics_interval > 0:
            threading.Thread(
                target=self._local_metrics_loop,
                args=(send, client),
                daemon=True,
                name=f"replay-localmetrics-{self.state.id}",
            ).start()

        while not self.state.stop.is_set():
            tr = read()
            if tr is None:
                if send_error[0] is not None:
                    raise ConnectionAbortedError(send_error[0])
                return
            if tr.HasField("want_config_id"):
                nonce = tr.want_config_id
                nodeless = nonce == NONCE_NODELESS
                self._log_event("want_config", nonce=nonce, nodeless=nodeless)
                self.state.synced = False  # the client is starting over
                # Every want_config restarts the handshake, as in firmware, so a config
                # re-sync on an open socket gets the config again.
                if nonce == NONCE_DB:
                    send(self._observer_nodeinfo())
                else:
                    self._send_config_phase(send)
                if not nodeless:
                    self._send_node_db(send, cancel)
                fr = mesh_pb2.FromRadio()
                fr.config_complete_id = nonce
                send(fr)
                if not nodeless:
                    self.state.synced = True
                    self._log_event("client_synced", nonce=nonce)
                if not nodeless and (stream_thread[0] is None or not stream_thread[0].is_alive()):
                    stream_t = threading.Thread(
                        target=self._stream,
                        args=(send, client),
                        daemon=True,
                        name=f"replay-stream-{self.state.id}",
                    )
                    stream_thread[0] = stream_t
                    stream_t.start()
            elif tr.HasField("packet"):
                self._handle_client_packet(tr.packet, send)
            elif tr.HasField("heartbeat") and tr.heartbeat.nonce != 1:
                # Firmware answers a keepalive with its queue status; Meshtastic-Apple
                # marks a quiet link dead when no reply comes within 5 s.
                fr = mesh_pb2.FromRadio()
                fr.queueStatus.free = 16
                fr.queueStatus.maxlen = 16
                send(fr)
            # other ToRadio: drain and ignore

    # -- handshake phases --
    def _send_config_phase(self, send: Any) -> None:
        """my_info + metadata + observer NodeInfo + channels + config sections.

        Sent for every want_config but 69421, ahead of the node DB. The caller
        sends `config_complete_id` after the DB, if any, so each request closes
        with one completion for its own nonce.
        """
        fr = mesh_pb2.FromRadio()
        mi = fr.my_info
        mi.my_node_num = self.params.observer_num
        mi.reboot_count = 1
        mi.min_app_version = 30200
        mi.nodedb_count = self._live_node_count()
        mi.device_id = struct.pack("<I", self.params.observer_num) * 4  # stable 16-byte id
        mi.pio_env = "replay"
        with contextlib.suppress(ValueError, KeyError):
            mi.firmware_edition = mesh_pb2.FirmwareEdition.Value(self.params.firmware_edition)
        send(fr)

        fr = mesh_pb2.FromRadio()
        md = fr.metadata
        md.firmware_version = firmware_version_for(
            self.params.firmware_edition, self.params.firmware_version
        )
        md.role = config_pb2.Config.DeviceConfig.Role.CLIENT
        md.hw_model = mesh_pb2.HardwareModel.HELTEC_V3
        send(fr)

        send(self._observer_nodeinfo())

        specs = self.capture.channel_specs
        for idx, name in enumerate(self._channels):
            fr = mesh_pb2.FromRadio()
            fr.channel.index = idx
            if specs is not None and idx < len(specs):
                # real keys/roles — lets the app live-decrypt encrypted packets
                s = specs[idx]
                fr.channel.role = (
                    channel_pb2.Channel.Role.PRIMARY
                    if s.primary
                    else channel_pb2.Channel.Role.SECONDARY
                )
                fr.channel.settings.psk = s.psk
                fr.channel.settings.name = s.app_name
            elif idx == 0:
                fr.channel.role = channel_pb2.Channel.Role.PRIMARY
                fr.channel.settings.psk = bytes([0x01])
                fr.channel.settings.name = "" if name == "LongFast" else name
            else:
                fr.channel.role = channel_pb2.Channel.Role.SECONDARY
                fr.channel.settings.psk = bytes([(0x10 + idx) & 0xFF] * 16)
                fr.channel.settings.name = name
            if idx in self._channel_overrides:
                fr.channel.CopyFrom(self._channel_overrides[idx])
            send(fr)
        for idx in range(len(self._channels), MAX_CHANNELS):
            fr = mesh_pb2.FromRadio()
            fr.channel.index = idx
            fr.channel.role = channel_pb2.Channel.Role.DISABLED
            fr.channel.settings.SetInParent()
            if idx in self._channel_overrides:
                fr.channel.CopyFrom(self._channel_overrides[idx])
            send(fr)

        fr = mesh_pb2.FromRadio()
        fr.config.device.role = config_pb2.Config.DeviceConfig.Role.CLIENT
        send(fr)
        fr = mesh_pb2.FromRadio()
        fr.config.lora.use_preset = True
        try:
            fr.config.lora.modem_preset = config_pb2.Config.LoRaConfig.ModemPreset.Value(
                self.params.modem_preset
            )
        except (ValueError, KeyError):
            fr.config.lora.modem_preset = config_pb2.Config.LoRaConfig.ModemPreset.LONG_FAST
        fr.config.lora.region = config_pb2.Config.LoRaConfig.RegionCode.US
        fr.config.lora.hop_limit = 3
        fr.config.lora.tx_enabled = False  # read-only replay
        if self._lora_override is not None:
            fr.config.lora.CopyFrom(self._lora_override)
            fr.config.lora.tx_enabled = False  # still a replay: nothing is transmitted
        send(fr)
        fr = mesh_pb2.FromRadio()
        fr.moduleConfig.mqtt.enabled = False
        send(fr)
        fr = mesh_pb2.FromRadio()
        fr.moduleConfig.external_notification.CopyFrom(self._extnotif)
        fr.moduleConfig.external_notification.SetInParent()
        send(fr)
        if self.params.beacon_listen:
            fr = mesh_pb2.FromRadio()
            fr.moduleConfig.mesh_beacon.flags = (
                module_config_pb2.ModuleConfig.MeshBeaconConfig.FLAG_LISTEN_ENABLED
            )
            send(fr)

    def _send_node_db(self, send: Any, cancel: threading.Event | None = None) -> None:
        """Observer LocalStats, then the bulk node DB.

        The caller has already sent the observer NodeInfo, with the config or on
        its own for 69421. Stats go ahead of the bulk rows so a stats row renders
        before a large download can stall the UI. The caller sends
        `config_complete_id` afterward.
        """

        def pause() -> None:
            delay = self.params.node_delay
            if delay > 0 and (cancel or self.state.stop).wait(delay):
                raise ConnectionError("preempted by a newer client")

        now = int(time.time())
        self._send_observer_stats(send)
        pause()
        for n in self.capture.nodes:
            if n.num & 0xFFFFFFFF in self._removed_nodes:
                continue
            fr = mesh_pb2.FromRadio()
            heard = now
            if self._clock_shift is not None:
                heard = (
                    self._last_rx.get(n.num & 0xFFFFFFFF, self.capture.span[0]) + self._clock_shift
                )
            fr.node_info.CopyFrom(node_to_nodeinfo(n, last_heard=heard))
            send(fr)
            pause()

    def _send_observer_stats(self, send: Any) -> None:
        """Publish LocalStats from the connected observer.

        Called from three sites — once before the bulk node DB (so the app has a
        stats row before a large download can stall rendering), periodically from
        the stream loop, and once at the end of a non-looping replay. The counters
        are real: `num_packets_rx` is what the observer has actually been fed and
        `num_rx_dupe` is the duplicate count `dupe_every` actually produced. Radio
        load is the median of the capture's own DeviceMetrics, not synthetic.
        Does not touch the replay rate counters.
        """
        with self._stats_lock:
            next_tx = self.state.stats_sent + 1
            now = int(time.time())
            telemetry = telemetry_pb2.Telemetry()
            telemetry.time = now
            stats = telemetry.local_stats
            stats.uptime_seconds = max(1, now - int(self.state.started_at))
            stats.channel_utilization = self._channel_utilization
            stats.air_util_tx = self._air_util_tx
            stats.num_packets_tx = next_tx
            stats.num_packets_rx = self.state.packets_sent + self.state.stats_dupes
            stats.num_packets_rx_bad = 0
            stats.num_rx_dupe = self.state.stats_dupes
            stats.num_tx_relay = 0
            # Self-inclusive census, like a real device's own LocalStats.
            stats.num_online_nodes = self._live_node_count() + 1
            stats.num_total_nodes = stats.num_online_nodes
            stats.noise_floor = random.randint(-105, -92)
            send(self._local_telemetry_fr(telemetry))
            self.state.stats_sent = next_tx

    def _live_node_count(self) -> int:
        """Capture nodes still in the node DB: every one the client has not removed."""
        return sum(1 for n in self.capture.nodes if n.num & 0xFFFFFFFF not in self._removed_nodes)

    def _slot(self, ch_name: str) -> int | None:
        """The advertised slot for a channel name, or None when nothing should go out.

        None for a channel past the limit, or one whose slot the client disabled.

        A name the capture never listed keeps the primary slot.
        """
        if ch_name in self._unadvertised:
            return None
        slot = self._ch_index.get(ch_name, 0)
        # A slot the client switched off carries nothing: it would show the packet on a
        # channel it lists as disabled. (A client that renames or re-keys a slot still
        # gets the capture's traffic for that slot on it, as the slot is the identity.)
        override = self._channel_overrides.get(slot)
        if override is not None and override.role == channel_pb2.Channel.Role.DISABLED:
            return None
        return slot

    def _send_unless_removed(self, send: Any, mp: mesh_pb2.MeshPacket) -> bool:
        """Send `mp` unless its sender was removed; True when it went out."""
        fr = mesh_pb2.FromRadio()
        fr.packet.CopyFrom(mp)
        with self._removal_lock:
            if getattr(mp, "from") in self._removed_nodes:
                return False
            send(fr)
        return True

    def _handle_client_packet(self, pkt: mesh_pb2.MeshPacket, send: Any) -> None:
        """Answer admin round-trips and traceroute requests from the connected client.

        Real firmware replies to ``get_owner_request`` with the device owner and
        a session passkey; the replay device emulates that round-trip so strict
        clients (e.g. the Kotlin SDK) can reach a ready state.

        ``TRACEROUTE_APP`` requests addressed to any synthetic node are answered
        with a synthesised ``RouteDiscovery`` response carrying a plausible
        intermediate relay and realistic SNR values (firmware semantics: hops
        only, endpoints implied), so apps can exercise the traceroute UI (hop
        list, SNR colouring, map flyover) without real hardware.
        """
        portnum = pkt.decoded.portnum

        # Every client packet is queued and reported, answered or not.
        pkt_id = pkt.id or (int(time.time() * 1000) & 0x7FFFFFFF)
        self._send_queue_status(send, pkt_id)

        if portnum == _TRACEROUTE_APP:
            self._handle_traceroute(pkt, send)
            return

        if portnum != portnums_pb2.PortNum.ADMIN_APP:
            self._resolve_want_ack(pkt, pkt_id, send)
            return
        try:
            req = admin_pb2.AdminMessage()
            req.ParseFromString(pkt.decoded.payload)
        except Exception:  # malformed admin payload: ignore, like firmware
            return
        variant = req.WhichOneof("payload_variant")
        if variant == "remove_by_nodenum":
            num = req.remove_by_nodenum & 0xFFFFFFFF
            with self._removal_lock:
                self._removed_nodes.add(num)
            self._log_event("node_removed", node=f"!{num:08x}")
            return
        if variant in ("begin_edit_settings", "commit_edit_settings"):
            return  # a batch of settings: each is taken as it comes
        if variant == "set_channel":
            ch = req.set_channel
            if ch.role not in channel_pb2.Channel.Role.values():
                # A role this firmware does not know: refused, as firmware would not
                # store it either, and logged by number (it has no name).
                self._log_event("channel_set_refused", index=ch.index, role=int(ch.role))
                return
            if 0 <= ch.index < MAX_CHANNELS:
                self._channel_overrides[ch.index] = channel_pb2.Channel()
                self._channel_overrides[ch.index].CopyFrom(ch)
                self._log_event(
                    "channel_set",
                    index=ch.index,
                    role=channel_pb2.Channel.Role.Name(ch.role),
                    name=ch.settings.name,
                    psk_bytes=len(ch.settings.psk),
                )
            return
        if variant == "set_config":
            if req.set_config.WhichOneof("payload_variant") == "lora":
                self._lora_override = config_pb2.Config.LoRaConfig()
                self._lora_override.CopyFrom(req.set_config.lora)
            self._log_event("config_set", section=req.set_config.WhichOneof("payload_variant"))
            return
        if variant == "set_fixed_position":
            fp = req.set_fixed_position
            self._log_event(
                "fixed_position_set",
                latitude=fp.latitude_i / 1e7,
                longitude=fp.longitude_i / 1e7,
                altitude=fp.altitude if fp.HasField("altitude") else None,
            )
            return
        if variant == "get_ringtone_request":
            resp = admin_pb2.AdminMessage()
            resp.get_ringtone_response = FIRMWARE_DEFAULT_RINGTONE
            self._send_admin_response(pkt, resp, send)
            return
        if variant == "set_module_config":
            section = req.set_module_config.WhichOneof("payload_variant")
            fields: dict[str, Any] = {"section": section}
            if section == "external_notification":
                self._extnotif.CopyFrom(req.set_module_config.external_notification)
                fields.update(
                    enabled=self._extnotif.enabled,
                    alert_message=self._extnotif.alert_message,
                    alert_bell=self._extnotif.alert_bell,
                )
            self._log_event("module_config_set", **fields)
            return
        if variant == "set_time_only":
            # A client giving the radio the time (a phone does, on connecting). Firmware
            # sets its clock and sends no answer; here it is logged with how far the
            # given time is from this machine's, so a client's clock can be checked.
            self._log_event(
                "time_set",
                epoch=req.set_time_only,
                seconds_from_now=int(req.set_time_only - time.time()),
            )
            return
        if variant == "add_contact":
            # A contact from a link or QR code. Firmware puts it in its NodeDB and sends
            # no answer; here it is logged, so a client's add can be checked.
            contact = req.add_contact
            self._log_event(
                "contact_added",
                node=f"!{contact.node_num & 0xFFFFFFFF:08x}",
                long_name=contact.user.long_name,
                short_name=contact.user.short_name,
                has_public_key=len(contact.user.public_key) == 32,
            )
            return
        if variant == "set_canned_message_module_messages":
            # A client giving the radio a new list: kept, and what it answers from now on.
            self.params.canned_messages = req.set_canned_message_module_messages
            self._log_event("canned_messages_set", messages=self.params.canned_messages)
            return
        if variant == "get_canned_message_module_messages_request":
            resp = admin_pb2.AdminMessage()
            resp.get_canned_message_module_messages_response = self.params.canned_messages
            self._send_admin_response(pkt, resp, send)
            return
        if variant != "get_owner_request":
            return

        resp = admin_pb2.AdminMessage()
        owner = resp.get_owner_response
        owner.id = f"!{self.params.observer_num:08x}"
        owner.long_name = "Replay Observer"
        owner.short_name = "RPLY"
        owner.hw_model = mesh_pb2.HardwareModel.HELTEC_V3
        owner.role = config_pb2.Config.DeviceConfig.Role.CLIENT
        self._send_admin_response(pkt, resp, send)

    def _send_admin_response(
        self, pkt: mesh_pb2.MeshPacket, resp: admin_pb2.AdminMessage, send: Any
    ) -> None:
        """The local node's answer to an admin request, with the session passkey firmware adds."""
        requester = getattr(pkt, "from", 0) or self.params.observer_num
        resp.session_passkey = OWNER_SESSION_PASSKEY

        fr = mesh_pb2.FromRadio()
        mp = fr.packet
        # responder identity; client keys the passkey on this
        setattr(mp, "from", self.params.observer_num)
        mp.to = requester & 0xFFFFFFFF
        mp.id = int(time.time() * 1000) & 0x7FFFFFFF
        mp.rx_time = int(time.time())
        mp.channel = 0
        mp.decoded.portnum = portnums_pb2.PortNum.ADMIN_APP
        if pkt.id:
            mp.decoded.request_id = pkt.id
        mp.decoded.payload = resp.SerializeToString()
        send(fr)

    @staticmethod
    def _send_queue_status(send: Any, mesh_packet_id: int) -> None:
        """The QueueStatus firmware reports for a packet it queued from the client."""
        fr = mesh_pb2.FromRadio()
        fr.queueStatus.res = 0
        fr.queueStatus.free = 16
        fr.queueStatus.maxlen = 16
        fr.queueStatus.mesh_packet_id = mesh_packet_id
        with contextlib.suppress(OSError, ConnectionError):
            send(fr)

    def _resolve_want_ack(self, pkt: mesh_pb2.MeshPacket, pkt_id: int, send: Any) -> None:
        """Resolve a want_ack send with the Routing packet firmware would deliver.

        A broadcast gets the implicit ack from the observer to itself, as when its
        rebroadcast is overheard. A unicast to a node in the capture gets that node's
        ACK. A unicast to any other node runs out its retransmits and gets
        MAX_RETRANSMIT, again from the observer to itself.
        """
        if not pkt.want_ack:
            return
        dest = pkt.to & 0xFFFFFFFF
        observer = self.params.observer_num & 0xFFFFFFFF
        if dest == 0 or dest == observer:
            return
        if dest == 0xFFFFFFFF:
            sender, error = observer, mesh_pb2.Routing.Error.NONE
        elif dest in self._live_node_nums():
            sender, error = dest, mesh_pb2.Routing.Error.NONE
        else:
            sender, error = observer, mesh_pb2.Routing.Error.MAX_RETRANSMIT

        def build(src: int, err: mesh_pb2.Routing.Error.ValueType) -> mesh_pb2.FromRadio:
            routing = mesh_pb2.Routing()
            routing.error_reason = err
            fr = mesh_pb2.FromRadio()
            mp = fr.packet
            setattr(mp, "from", src)
            mp.to = observer
            mp.id = int(time.time() * 1000) & 0x7FFFFFFF
            mp.channel = pkt.channel
            mp.priority = mesh_pb2.MeshPacket.Priority.ACK
            mp.decoded.portnum = portnums_pb2.PortNum.ROUTING_APP
            mp.decoded.request_id = pkt_id
            mp.decoded.payload = routing.SerializeToString()
            mp.rx_time = int(time.time())
            return fr

        def deliver() -> None:
            if self.state.stop.is_set():
                return
            with self._removal_lock, contextlib.suppress(OSError, ConnectionError):
                if sender in self._removed_nodes:
                    # A node removed during the delay never answers; the send still has to end.
                    send(build(observer, mesh_pb2.Routing.Error.MAX_RETRANSMIT))
                else:
                    send(build(sender, error))

        lo, hi = self._ack_delay
        if hi <= 0:
            deliver()
            return
        timer = threading.Timer(random.uniform(lo, hi), deliver)
        timer.daemon = True
        timer.start()

    def _live_node_nums(self) -> set[int]:
        nums = {n.num & 0xFFFFFFFF for n in self.capture.nodes} | self._injected_senders
        return nums - self._removed_nodes

    def _handle_traceroute(self, pkt: mesh_pb2.MeshPacket, send: Any) -> None:
        """Synthesise a RouteDiscovery response to a client traceroute request.

        Firmware `RouteDiscovery` semantics: `route`/`route_back` carry the
        *intermediate* hops only — each relay appends its own num while the
        request (then response) travels; the requester and destination are
        implied by the packet's from/to and must NOT appear in the lists (apps
        add the endpoints when rendering, so including them draws a duplicated
        "You → You → … → Dest → Dest" hop list). SNR lists carry one entry per
        *receiving* hop including the endpoint, so len == len(route) + 1, in
        firmware's SNR×4 int encoding.
        """
        dest = pkt.to & 0xFFFFFFFF
        requester = getattr(pkt, "from", 0) or self.params.observer_num

        # Plausible intermediate relay from the capture node DB (or direct). A
        # NodeRow.role of None (file-backed captures with no role column) counts
        # as "unknown" and stays eligible — `or ""` guards against None never
        # matching the "" arm, which would leave `routers` empty and force every
        # traceroute hop-less.
        routers = [
            n.num
            for n in self.capture.nodes
            if n.num not in (dest, requester, self.params.observer_num)
            and (getattr(n, "role", None) or "") in ("ROUTER", "ROUTER_LATE", "")
        ]
        relays = [random.choice(routers)] if routers else []

        rd = mesh_pb2.RouteDiscovery()
        for nn in relays:
            rd.route.append(nn & 0xFFFFFFFF)
        for _ in range(len(relays) + 1):  # one per receiving hop incl. dest
            rd.snr_towards.append(random.randint(-40, 48))  # -10..+12 dB × 4
        for nn in reversed(relays):
            rd.route_back.append(nn & 0xFFFFFFFF)
        for _ in range(len(relays) + 1):  # one per receiving hop incl. requester
            rd.snr_back.append(random.randint(-40, 48))

        fr = mesh_pb2.FromRadio()
        mp = fr.packet
        setattr(mp, "from", dest)
        mp.to = requester & 0xFFFFFFFF
        mp.id = int(time.time() * 1000) & 0x7FFFFFFF
        mp.rx_time = int(time.time())
        mp.channel = pkt.channel
        # hop_start must be nonzero: apps gate the "route back" rendering on it
        # (a 0 hop_start reads as a legacy/hopless packet and drops the return
        # leg). hop_limit = hop_start - hops actually taken.
        mp.hop_start = 3
        mp.hop_limit = 3 - len(relays)
        mp.decoded.portnum = _TRACEROUTE_APP
        if pkt.id:
            mp.decoded.request_id = pkt.id
        mp.decoded.payload = rd.SerializeToString()
        try:
            send(fr)
        except (OSError, ConnectionError):
            pass

    def _firmware_is_28plus(self) -> bool:
        """True when the reported firmware version is >= 2.8 (has PKC signing)."""
        v = firmware_version_for(self.params.firmware_edition, self.params.firmware_version)
        try:
            major, minor = (int(x) for x in v.split(".")[:2])
        except (ValueError, IndexError):
            return False
        return (major, minor) >= (2, 8)

    def _observer_public_key(self) -> bytes:
        """A stable, synthetic 32-byte PKC public key for the connected node.

        Deterministic in the observer num so the same replay device always
        presents the same key (and distinct instances present distinct keys).
        """
        import hashlib

        return hashlib.sha256(
            b"replay-observer-pubkey" + self.params.observer_num.to_bytes(4, "little")
        ).digest()

    def _observer_nodeinfo(self) -> mesh_pb2.FromRadio:
        fr = mesh_pb2.FromRadio()
        ni = fr.node_info
        ni.num = self.params.observer_num
        ni.user.id = f"!{self.params.observer_num:08x}"
        ni.user.long_name = "Replay Observer"
        ni.user.short_name = "RPLY"
        ni.user.hw_model = mesh_pb2.HardwareModel.HELTEC_V3
        ni.user.role = config_pb2.Config.DeviceConfig.Role.CLIENT
        # On 2.8+ editions (e.g. DEFCON) the connected node runs PKC firmware, so
        # it advertises its own public key — the app shows the local node signed.
        if self._firmware_is_28plus():
            ni.user.public_key = self._observer_public_key()
        # "you are here": params override, else the capture's median position, so
        # the app map centers on the mesh and node distances are sensible.
        pos = None
        if self.params.observer_lat and self.params.observer_lon:
            pos = (self.params.observer_lat, self.params.observer_lon)
        else:
            pos = self.capture.center()
        if pos:
            ni.position.latitude_i, ni.position.longitude_i = pos
        ni.last_heard = int(time.time())
        ni.hops_away = 0
        return fr

    def _announcer_nodeinfo(self) -> mesh_pb2.FromRadio:
        fr = mesh_pb2.FromRadio()
        ni = fr.node_info
        ni.num = ANNOUNCER_NUM
        ni.user.id = f"!{ANNOUNCER_NUM:08x}"
        ni.user.long_name = "Replay Clock"
        ni.user.short_name = "TIME"
        ni.last_heard = int(time.time())
        ni.hops_away = 0
        return fr

    def _announce(self, send: Any, text: str, ch_idx: int) -> None:
        mp = mesh_pb2.MeshPacket()
        setattr(mp, "from", ANNOUNCER_NUM)
        mp.to = 0xFFFFFFFF
        mp.channel = ch_idx
        mp.id = int(time.time() * 1000) & 0x7FFFFFFF
        mp.rx_time = int(time.time())
        mp.hop_limit = 3
        mp.decoded.portnum = TEXT_MESSAGE_APP
        mp.decoded.payload = text.encode("utf-8")
        fr = mesh_pb2.FromRadio()
        fr.packet.CopyFrom(mp)
        send(fr)

    # -- local telemetry (the connected node reports its own stats) --
    def _stream_rate(self) -> float:
        """Current replay-stream packet rate (for chutil), 0 before streaming."""
        st = self.state
        if st.stream_started_at is None:
            return 0.0
        elapsed = time.time() - st.stream_started_at
        streamed = (st.packets_sent - st.injected) - st.stream_base
        return streamed / elapsed if elapsed > 0 and streamed > 0 else 0.0

    def _local_chutil(self) -> float:
        """Channel utilization tracking the live replay load (busy under stress)."""
        rate = self._stream_rate() or (self.params.rate or 0.0)
        # a busy stress stream reads ~50% at 140/s, capped like firmware's own
        # clamp; small jitter so it's not a flat line.
        return round(min(65.0, 5.0 + 0.32 * rate) * random.uniform(0.9, 1.1), 2)

    def _local_telemetry_fr(self, tm: telemetry_pb2.Telemetry) -> mesh_pb2.FromRadio:
        """Wrap a Telemetry message in a FromRadio packet from the observer node.

        The app dispatches TELEMETRY_APP by `packet.from`; the connected node's
        own telemetry (`from == connectedNode`) is treated as local. A random
        packet id keeps successive observer packets (LOCAL_STATS on its own
        cadence, DEVICE_METRICS on another) distinct so none of them is deduped.
        """
        fr = mesh_pb2.FromRadio()
        mp = fr.packet
        setattr(mp, "from", self.params.observer_num)
        mp.to = self.params.observer_num  # a node's own telemetry is addressed to itself
        mp.channel = 0
        mp.id = random.getrandbits(31) or 1
        mp.rx_time = int(time.time())
        mp.decoded.portnum = TELEMETRY_APP
        mp.decoded.payload = tm.SerializeToString()
        return fr

    def _local_device_metrics(self) -> mesh_pb2.FromRadio:
        """DEVICE_METRICS for the observer: battery/voltage/chutil/air-util/uptime.

        Uptime climbs with the session; the battery drifts down slowly (~2%/hr)
        so the value visibly changes across ticks; air-util-tx stays low (the
        observer is a mostly-RX gateway — it only TXes traceroute/admin replies).
        """
        now = int(time.time())
        uptime = max(1, now - int(self.state.started_at))
        batt = max(20, int(100 - uptime / 3600.0 * 2.0))
        tm = telemetry_pb2.Telemetry()
        tm.time = now
        d = tm.device_metrics
        d.battery_level = batt
        d.voltage = round(3.0 + 1.25 * batt / 100.0 + random.uniform(-0.03, 0.03), 3)
        d.channel_utilization = self._local_chutil()
        d.air_util_tx = round(random.uniform(0.0, 1.5), 3)
        d.uptime_seconds = uptime
        return self._local_telemetry_fr(tm)

    def _local_metrics_loop(self, send: Any, client: _Conn) -> None:
        """Emit local DEVICE_METRICS every `local_metrics_interval` seconds.

        LOCAL_STATS is not emitted here — it has its own, much tighter cadence in
        `_send_observer_stats`. First tick fires a few seconds after connect (so
        the handshake's observer NodeInfo lands first), then on the interval —
        matching firmware, which reports its own telemetry shortly after boot and
        periodically thereafter.
        """
        iv = self.params.local_metrics_interval
        if iv <= 0:
            return
        stop = self.state.stop
        # Wait for streaming to actually start before the first tick (a big node
        # DB can take several seconds to download) so the first chutil reading
        # reflects real load instead of an idle line — bounded by the interval so
        # device metrics still emit even if a stream never begins. Then a short
        # grace lets a few packets flow.
        waited = 0.0
        while self.state.stream_started_at is None and waited < iv:
            if stop.wait(0.5):
                return
            waited += 0.5
        if stop.wait(min(2.0, iv)):
            return
        while not stop.is_set():
            try:
                send(self._local_device_metrics())
            except (OSError, ConnectionError):
                self._sever(client)
                return
            self.state.local_metrics_sent += 1
            if stop.wait(iv):
                return

    # -- live injection --
    def inject_fromradio(self, messages: list[mesh_pb2.FromRadio]) -> int:
        """Queue raw top-level FromRadio messages to emit onto the live connection.

        Unlike `inject()` (which wraps a MeshPacket for normal mesh traffic), this sends
        the FromRadio as-is -- for handshake-only oneofs like `fileInfo`, `my_info`,
        `config`, `moduleConfig`, `channel` that have no MeshPacket envelope. Still goes
        through the same `send()` path as everything else, so frame-level fuzz corruption
        (`maybe_corrupt_frame`) still applies if the session has `fuzz` configured.
        """
        for fr in messages:
            if fr.HasField("packet"):
                self._injected_senders.add(getattr(fr.packet, "from") & 0xFFFFFFFF)
            self._inject_fr_q.put(fr)
        return len(messages)

    def _inject_fromradio_loop(self, send: Any, cancel: threading.Event | None = None) -> None:
        stop = self.state.stop
        while not stop.is_set() and (cancel is None or not cancel.is_set()):
            try:
                fr = self._inject_fr_q.get(timeout=0.5)
            except queue.Empty:
                continue
            if cancel is not None and cancel.is_set():
                self._inject_fr_q.put(fr)  # this connection is gone; hand to the next
                return
            try:
                send(fr)
            except (OSError, ConnectionError):
                self._inject_fr_q.put(fr)  # leave it for the live connection
                return
            self.state.packets_sent += 1
            self.state.injected += 1

    def inject(
        self, packets: list[mesh_pb2.MeshPacket], *, channel: str = "LongFast", fuzz: bool = False
    ) -> int:
        """Queue MeshPackets to emit onto the live connection (sent promptly).

        Targeted counterpart to the fuzzer's random campaigns; with ``fuzz=True``
        each packet passes through the active fuzz mutator before send (inject a
        deliberately malformed packet). Packets queued before a client connects
        are delivered on connect.
        """
        for mp in packets:
            self._injected_senders.add(getattr(mp, "from") & 0xFFFFFFFF)
            self._inject_q.put((mp, channel, fuzz))
        return len(packets)

    def _inject_loop(self, send: Any, cancel: threading.Event | None = None) -> None:
        stop = self.state.stop
        while not stop.is_set() and (cancel is None or not cancel.is_set()):
            try:
                mp, ch_name, fuzz = self._inject_q.get(timeout=0.5)
            except queue.Empty:
                continue
            if cancel is not None and cancel.is_set():
                self._inject_q.put((mp, ch_name, fuzz))  # this connection is gone; hand to the next
                return
            slot = self._slot(ch_name)
            if slot is None:
                continue
            mp.rx_time = int(time.time())
            mp.channel = slot
            outs = (
                self.fuzzer.on_packet(mp, ch_name) if (fuzz and self.fuzzer is not None) else [mp]
            )
            for out_mp in outs:
                try:
                    if not self._send_unless_removed(send, out_mp):
                        continue
                except (OSError, ConnectionError):
                    self._inject_q.put((mp, ch_name, fuzz))  # leave it for the live connection
                    return
                self.state.packets_sent += 1
                self.state.injected += 1

    # -- stream loop --
    @staticmethod
    def _sever(client: _Conn) -> None:
        """Sever one client connection after a failed/timed-out send.

        A send failure means *this connection* is dead (peer reset) or wedged (a
        stalled reader tripping SO_SNDTIMEO) — not that the session is done. The
        shutdown() unblocks the reader thread's recv() so `_serve_client` returns
        and the accept loop logs the disconnect and, with `loop`, awaits the next
        client. Setting the session-wide stop here instead (the old behavior)
        killed the listener on any mid-stream client disconnect, making
        `loop=True` unable to survive an app reconnect.
        """
        with contextlib.suppress(OSError):
            client.shutdown(socket.SHUT_RDWR)

    def _close_client(self, client: _Conn, code: int) -> None:
        """Sever `client`, first sending an upgraded one a WebSocket close with `code`."""
        conn = self._ws_conns.get(client)
        if conn is not None:
            conn.close(code, lock_timeout=1.0)
        self._sever(client)

    def _stream(self, send: Any, client: _Conn) -> None:
        p = self.params
        pkts = self.window
        if not pkts:
            if not p.loop:
                self.state.pass_complete = True
                if not p.hold:
                    self.state.ended = True
            return
        mp = mesh_pb2.MeshPacket()
        fixed_delay = (1.0 / p.rate) if p.rate else None
        stop = self.state.stop
        total = len(pkts)
        # Replay Clock: pick the busiest channel so progress lands where the
        # viewer is looking; introduce the node + post a kickoff.
        announce = p.announce_interval and p.announce_interval > 0
        ann_idx = 0
        if announce:
            from collections import Counter

            busiest = Counter(ch for _, _, ch in pkts if ch in self._ch_index).most_common(1)
            ann_idx = self._ch_index.get(busiest[0][0], 0) if busiest else 0
            try:
                send(self._announcer_nodeinfo())
                eta = (total / p.rate) if p.rate else None
                kick = f"🔁 Replay starting — {total} packets"
                if eta:
                    kick += f" — {_format_eta(eta)}"
                self._announce(send, kick, ann_idx)
            except (OSError, ConnectionError):
                self._sever(client)
                return
        # Rate anchor: once per stream thread (i.e. per connection). Loop-mode
        # passes run back-to-back within one thread, so the cumulative rate stays
        # accurate across wraps; a reconnect gets a fresh anchor + baseline so
        # the idle gap between connections doesn't dilute the reading.
        self.state.stream_started_at = time.time()
        self.state.pass_complete = False
        self.state.stream_base = self.state.packets_sent - self.state.injected
        next_stats_at = (
            time.time() + p.stats_interval if p.stats_interval and p.stats_interval > 0 else None
        )
        while not stop.is_set():
            prev: int | None = None
            pass_start = time.time()
            last_ann = pass_start
            done = 0
            # Compressed-timeline offset from `pass_start` at which the next packet
            # is due (speed mode accumulates capped inter-packet gaps here).
            sched = 0.0
            for i, (rxt, raw, ch_name) in enumerate(pkts):
                if stop.is_set():
                    return
                # Drift-free pacing: wait until an *absolute* deadline anchored to
                # `pass_start`, not a fresh `sleep(interval)` each packet. A fixed
                # per-packet sleep re-adds this iteration's protobuf/serialize work
                # AND the OS wait-overshoot (~1-2ms) on top of every interval, so
                # the achieved rate sagged ~15-25% below target and drifted. With a
                # deadline, a slow packet just shortens the next wait, so the mean
                # rate converges to exactly the target (until raw send capacity is
                # the binding limit — thousands/sec, far above any paced replay).
                if fixed_delay is not None:
                    deadline = pass_start + i * fixed_delay
                else:
                    if prev is not None:
                        sched += min((rxt - prev) / p.speed, p.max_gap)
                    deadline = pass_start + sched
                prev = rxt
                wait = deadline - time.time()
                if wait > 0 and stop.wait(wait):
                    return
                mp.Clear()
                try:
                    mp.ParseFromString(raw)
                except Exception:
                    continue
                slot = self._slot(ch_name)
                if slot is None:
                    continue
                # time-travel: stamp as now, or as the capture's own time moved to the anchor
                shift = self._clock_shift
                mp.rx_time = int(time.time()) if shift is None else rxt + shift
                mp.channel = slot
                outs = self.fuzzer.on_packet(mp, ch_name) if self.fuzzer else [mp]
                if self.fuzzer is not None:
                    outs = outs + self.fuzzer.on_tick(time.time())
                for out_mp in outs:
                    try:
                        if not self._send_unless_removed(send, out_mp):
                            continue
                    except (OSError, ConnectionError):
                        self._sever(client)
                        return
                    self.state.packets_sent += 1
                    if p.dupe_every > 0:
                        with self._stats_lock:
                            self.state.dupe_source_packets += 1
                            if self.state.dupe_source_packets % p.dupe_every == 0:
                                self.state.stats_dupes += 1
                done += 1
                if next_stats_at is not None:
                    now = time.time()
                    if now >= next_stats_at:
                        try:
                            self._send_observer_stats(send)
                        except (OSError, ConnectionError):
                            self._sever(client)
                            return
                        next_stats_at = now + p.stats_interval
                if announce:
                    now = time.time()
                    if now - last_ann >= p.announce_interval:
                        eta = (now - pass_start) * (total - done) / done if done else 0
                        try:
                            self._announce(
                                send, f"⏱️ {_format_eta(eta)} — {done}/{total} packets", ann_idx
                            )
                        except (OSError, ConnectionError):
                            self._sever(client)
                            return
                        last_ann = now
            if announce and not stop.is_set():
                with contextlib.suppress(OSError, ConnectionError):
                    self._announce(send, f"✅ Replay complete — {total} packets", ann_idx)
            if not p.loop:
                try:
                    self._send_observer_stats(send)
                except (OSError, ConnectionError):
                    self._sever(client)
                    return
                self.state.pass_complete = True
                if not p.hold:
                    self.state.ended = True
                return


def _anchored_clock(
    history: list[tuple[int, bytes, str]],
    window: list[tuple[int, bytes, str]],
    anchor: int | None,
) -> tuple[int | None, dict[int, int]]:
    """The shift that moves the window's last packet to `anchor`, and each sender's
    last rx_time up to the window's end, read from `history` so nodes quiet during a
    short window still keep their own last-heard time."""
    if anchor is None or not window:
        return None, {}
    last: dict[int, int] = {}
    mp = mesh_pb2.MeshPacket()
    for rxt, raw, _ in history:
        try:
            mp.ParseFromString(raw)
        except Exception:
            continue
        last[getattr(mp, "from")] = rxt
    return anchor - window[-1][0], last


# ── Manager (process-global) ─────────────────────────────────────────────────
class ReplayManager:
    def __init__(self) -> None:
        self._sessions: dict[str, ReplaySession] = {}
        self._lock = threading.Lock()
        self._counter = 0

    def start(self, capture: Capture, params: ReplayParams) -> dict[str, Any]:
        with self._lock:
            self._check_serial_free(params.serial)
            self._counter += 1
            sid = f"replay-{self._counter}"
            sess = ReplaySession(sid, capture, params)
            sess.start()
            self._sessions[sid] = sess
        return self.status(sid)

    def _check_serial_free(self, serial: str | None) -> None:
        """One session per existing tty: two would split one byte stream between them.

        Call with the lock held. The open itself is exclusive too (see
        `serial_link.open_device`); this gives the clearer error, and covers the time a
        looping session has the device closed while it waits for it to come back.
        """
        if not serial or serial == "pty":
            return
        want = os.path.realpath(serial)
        for other in self._sessions.values():
            held = other.params.serial
            if held and held != "pty" and not other.state.ended and os.path.realpath(held) == want:
                raise SerialOpenError(
                    f"serial {serial!r} is already served by {other.state.id}; "
                    "stop that session first"
                )

    def status(self, sid: str | None = None) -> dict[str, Any]:
        with self._lock:
            if sid is not None:
                sess = self._sessions.get(sid)
                return _status_dict(sess) if sess else {"error": f"no session {sid}"}
            return {"sessions": [_status_dict(s) for s in self._sessions.values()]}

    def inject(
        self,
        sid: str,
        packets: list[mesh_pb2.MeshPacket],
        *,
        channel: str = "LongFast",
        fuzz: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            sess = self._sessions.get(sid)
        if sess is None:
            return {"error": f"no session {sid}"}
        n = sess.inject(packets, channel=channel, fuzz=fuzz)
        return {
            "id": sid,
            "queued": n,
            "connected": sess.state.connected,
            "synced": sess.state.synced,
        }

    def inject_fromradio(self, sid: str, messages: list[mesh_pb2.FromRadio]) -> dict[str, Any]:
        with self._lock:
            sess = self._sessions.get(sid)
        if sess is None:
            return {"error": f"no session {sid}"}
        n = sess.inject_fromradio(messages)
        return {
            "id": sid,
            "queued": n,
            "connected": sess.state.connected,
            "synced": sess.state.synced,
        }

    def stop(self, sid: str | None = None) -> dict[str, Any]:
        with self._lock:
            targets = (
                [self._sessions[sid]]
                if sid and sid in self._sessions
                else (list(self._sessions.values()) if sid is None else [])
            )
            for s in targets:
                s.stop()
            stopped = [s.state.id for s in targets]
            for s in targets:
                self._sessions.pop(s.state.id, None)
        return {"stopped": stopped}


def _status_dict(sess: ReplaySession) -> dict[str, Any]:
    st = sess.state
    p = st.params
    span = sess.capture.span
    serial_path = sess._pty.path if sess._pty is not None else p.serial
    if p.duration:
        mode = f"duration {p.duration}s (steady {round(p.rate, 2)}/s)" if p.rate else "duration"
    elif p.rate:
        mode = f"steady {round(p.rate, 2)}/s"
    else:
        mode = f"{p.speed}x"
    # achieved stream rate over the current connection — lets a stress run verify
    # it is actually hitting the requested rate (target vs. reality) directly.
    achieved_rate = None
    if st.stream_started_at is not None:
        elapsed = time.time() - st.stream_started_at
        streamed = (st.packets_sent - st.injected) - st.stream_base
        if elapsed > 0 and streamed > 0:
            achieved_rate = round(streamed / elapsed, 1)
    return {
        "id": st.id,
        "capture": st.capture_label,
        "listen": f"serial:{serial_path}" if p.serial else f"{p.host}:{p.port}",
        # where to point an app (TCP), or the tty a client opens (serial)
        "connect": [serial_path] if p.serial else [f"{ip}:{p.port}" for ip in local_ips()],
        "connect_ws": (
            [] if p.serial else [f"ws://{ip}:{p.port}{_ws.WS_PATH}" for ip in local_ips()]
        ),
        "serial": (
            {
                "mode": "pty" if sess._pty is not None else "device",
                "path": serial_path,
                "baud": p.serial_baud,
            }
            if p.serial
            else None
        ),
        "mode": mode,
        "target_rate": round(p.rate, 2) if p.rate else None,
        "achieved_rate": achieved_rate,
        "loop": p.loop,
        "hold": p.hold,
        "pass_complete": st.pass_complete,
        "nodes": len(sess.capture.nodes),
        "channels": sess.capture.channels,
        "packets_total": st.packets_total,
        "packets_sent": st.packets_sent,
        "injected": st.injected,
        "inject_queued": sess._inject_q.qsize() + sess._inject_fr_q.qsize(),
        "stats_sent": st.stats_sent,
        "duplicates_seen": st.stats_dupes,
        "connected": st.connected,
        "transport": st.transport,
        "synced": st.synced,
        "client": st.client_addr,
        "ended": st.ended,
        "error": st.error,
        "capture_span": {"start": span[0], "end": span[1]},
        "uptime_s": round(time.time() - st.started_at, 1),
        "fuzz": sess.fuzzer.status() if sess.fuzzer is not None else None,
        "mdns": sess._advertiser.status() if sess._advertiser is not None else None,
        "local_metrics": (
            {"interval_s": p.local_metrics_interval, "sent": st.local_metrics_sent}
            if p.local_metrics_interval > 0
            else None
        ),
    }


_MANAGER: ReplayManager | None = None


def get_manager() -> ReplayManager:
    global _MANAGER
    if _MANAGER is None:
        _MANAGER = ReplayManager()
    return _MANAGER
