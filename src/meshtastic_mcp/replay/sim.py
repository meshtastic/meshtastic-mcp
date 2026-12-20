# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Synthetic mesh generator (MeshCon).

Builds a fully synthetic, PII-free :class:`~meshtastic_mcp.replay.capture.Capture`
for a fictional Meshtastic conference — **MeshCon @ the Very Large Array (VLA),
New Mexico** — that the replay engine can stream like a real radio.

The generator is statistics-driven: node-DB size, hardware/role mix, channel
lineup, conference length, and a diurnal activity envelope (quiet overnight →
morning arrival ramp → daytime sessions → evening-social text spike). Every
Meshtastic portnum/flavor is represented (NodeInfo, Position, Telemetry
device+environment+power, Text, Routing ACKs, Traceroute, NeighborInfo,
Waypoint, PaxCounter, StoreForward, Admin).

The ``PROFILE`` dict holds the tunable parameters. When real captures (e.g. the
DEF CON datasets) are available, fit those distributions and drop the values in
here to make the simulation match observed reality. Everything is seeded:
a given ``(seed, nodes, days, start)`` reproduces byte-for-byte.
"""

from __future__ import annotations

import heapq
import itertools
import math
import random
import time
import zlib
from typing import Any

from meshtastic.protobuf import (
    admin_pb2,
    atak_pb2,
    config_pb2,
    mesh_pb2,
    paxcount_pb2,
    storeforward_pb2,
    telemetry_pb2,
)

from .build import MESH_BEACON_APP, beacon_payload
from .capture import SNR_TIERS, SNR_WEIGHTS, Capture, NodeRow

BROADCAST = 0xFFFFFFFF

# ── Tunable profile (fit to real captures as they become available) ──────────
PROFILE: dict = {
    "label_prefix": "meshcon",
    "venue": {"name": "VLA, New Mexico", "lat": 34.0784, "lon": -107.6184},
    # (label, lat, lon, spread_km, weight)
    "clusters": [
        ("Base Camp", 34.0784, -107.6184, 0.25, 46),
        ("North Arm", 34.1300, -107.6184, 0.60, 14),
        ("Southwest Arm", 34.0500, -107.6700, 0.60, 12),
        ("Southeast Arm", 34.0500, -107.5650, 0.60, 12),
        ("Datil Town", 34.1483, -107.8497, 0.40, 9),
        ("South Baldy", 33.9892, -107.1869, 0.30, 3),
        ("Davenport Hill", 34.2600, -107.5200, 0.30, 2),
        ("Rovers", 34.0784, -107.6184, 5.00, 2),
    ],
    # Hardware/role mixes below are the blended distributions observed across two
    # real ~1,600-node captures (Burning Man 2025 + DEF CON 33). Only the
    # aggregate proportions inform the sim — no real node identities are used.
    "hw_weights": [
        ("HELTEC_V3", 72),
        ("TRACKER_T1000_E", 65),
        ("RAK4631", 58),
        ("T_DECK", 28),
        ("T_ECHO", 24),
        ("HELTEC_MESH_NODE_T114", 12),
        ("TBEAM", 6),
        ("SEEED_WIO_TRACKER_L1", 5),
        ("SEEED_XIAO_S3", 3),
        ("STATION_G2", 3),
        ("NANO_G2_ULTRA", 1),
    ],
    # Role mix from the real node DBs: events run ~6-13 routers per 1600 nodes,
    # not dozens — the first 8 sim nodes are always infra, extras stay rare.
    "role_weights": [
        ("CLIENT", 880),
        ("CLIENT_MUTE", 40),
        ("TRACKER", 15),
        ("SENSOR", 10),
        ("ROUTER_CLIENT", 4),
        ("CLIENT_HIDDEN", 4),
        ("ROUTER", 3),
        ("ROUTER_LATE", 3),
    ],
    "channels": ["LongFast", "MeshCon", "Talks", "Swap", "Hax", "Staff"],
    # Where text lands, by channel (name, weight). Names absent from the active
    # channel lineup collapse to LongFast; presets override this to match their
    # own channel names.
    "text_channel_weights": [
        ("LongFast", 34),
        ("MeshCon", 10),
        ("Talks", 16),
        ("Swap", 14),
        ("Hax", 14),
        ("Staff", 6),
    ],
    # periodic intervals (seconds) — Meshtastic firmware-default cadences
    "pos_interval": {"mobile": 300, "router": 1800, "default": 900},
    "telemetry_interval": 1800,
    "nodeinfo_refresh": 10800,
    # NodeInfo economy — real meshes are NODEINFO-dominated (~35% of decoded
    # traffic) because arrivals trigger want_response exchange storms and nodes
    # keep re-requesting unknowns. Pairs per arrival + a background cadence.
    "nodeinfo_exchange_pairs": (2, 6),
    "nodeinfo_background_interval": 2700,
    # Routing ACK economy: acks per ack-eligible event (DM text, traceroute,
    # want_response exchange) plus a per-node background reliable-delivery hum.
    "ack_ratio": 0.8,
    "ack_background_interval": 3600,
    # Traceroute request->response pairs per hour. The app pops a modal for each
    # response addressed to the observer, so UI-driving sessions set this to 0.
    "traceroute_pairs_per_hour": 12,
    # (min, max) relays a traceroute draws; sparse corridors yield fewer.
    "traceroute_hops": (0, 3),
    # NeighborInfo is off by default in real firmware — only infra + a sliver
    # of enthusiasts emit it (BM: 0.04% of traffic).
    "neighborinfo_interval": 21600,
    "neighborinfo_fraction": 0.005,
    # ~3.5% of real nodes carry environment sensors (they are mostly CLIENTs
    # with a BME/lux board attached, not SENSOR-role nodes).
    "env_sensor_fraction": 0.035,
    "env_interval": 10800,
    # Per-node radio config: most run the default 3 hops, a subpopulation
    # cranks it to 7 (observed at DEF CON), infra often uses 4.
    "hop_start_weights": [("3", 80), ("4", 8), ("7", 6), ("2", 4), ("5", 2)],
    # Text DMs are rare on-air (BM ~3.4%; DC DMs are PKI-invisible).
    "text_dm_fraction": 0.03,
    # Scripted traffic spikes (keynote, emergency): each entry multiplies the
    # text budget inside [start_h, start_h + hours) from the capture start.
    "spikes": [],
    # Venue climate for environment telemetry: diurnal temperature sinusoid
    # (peak mid-afternoon), humidity anti-correlated, pressure around the
    # venue-altitude mode. BM measured 8..55 C, humidity with real NaNs.
    "climate": {"t_mean": 22.0, "t_amp": 9.0, "pressure_hpa": 780.0, "nan_fraction": 0.02},
    # Battery population: fraction running on wall/solar power (reports 101);
    # the rest discharge at a per-node %/hour rate and bottom out at 0
    # (real captures show both a 101 mode and a 0 spike). Infra is always
    # plugged and emits disproportionately, so the client fraction stays low.
    "plugged_fraction": 0.12,
    # ATAK squad (opt-in): when team_nodes > 0, a squad emits TAKPacket PLI +
    # GeoChat + status (portnum 72). Off by default — no TAK traffic appeared
    # in the real captures. See WS-A in docs/sim-realism-plan.md.
    # ``wire``: "v1" (default) emits the legacy uncompressed TAKPacket; "v2"
    # emits real zstd-dictionary-compressed TAKPacketV2 payloads and requires
    # the meshtastic-tak SDK (the `tak` dependency group) — see replay/tak.py.
    "tak": {
        "team_nodes": 0,
        "pli_interval": 45,
        "chat_per_hour": 2.0,
        "team": "Cyan",
        "channel": "LongFast",
        "wire": "v1",
    },
    # BBS/bot plane (opt-in, off by default): `count` auto-reply bots in the
    # meshing-around style (ping→pong pile-ons, cmd/motd/wx/joke/games menus),
    # egged on by attendee nodes, with tapback (emoji-reaction) storms — one
    # "legendary" broadcast collects `tapback_storm` reactions — periodic bot
    # advertisement beacons, and attendee→bot traceroute request/response
    # pairs. Modeled on real conference meshes where multiple BBS bots share a
    # channel (e.g. SpudGunMan/meshing-around deployments at DEF CON); a
    # scenario knob like `tak`, not fitted to a capture. The scene is emitted
    # after the RF-observer stage: bots cluster within earshot of the gateway,
    # and the exchanges are the app-facing content a stress test needs intact.
    "bots": {
        "count": 0,
        "storms_per_day": 200,
        "tapback_storm": 150,
        "beacon_interval": 7200,
        "traceroutes_per_day": 50,
        "channels": [],  # default: primary + second channel of the lineup
    },
    # Observed text volume across the real captures was ~2.2 msgs/hr per 150
    # nodes (gateway-observed, an undercount); 4 keeps conference channels lively
    # while staying close to reality.
    "text_base_msgs_per_hour": 4,
    # share of traffic that is encrypted/foreign (channels the viewer lacks keys
    # for) — real captures ran ~40%; a moderate default keeps it visible.
    "encrypted_fraction": 0.25,
    # Beacons (MESH_BEACON_APP): fraction of routers/infra that emit periodic
    # MESH_BEACON_APP packets, and the broadcast interval in seconds.
    "beacon_fraction": 0.4,
    "beacon_interval": 1800,
    # ModemPreset names a beacon may offer (Config.LoRaConfig.ModemPreset).
    "beacon_presets": ["LONG_FAST"],
    # Node identity flavor: fraction of (non-router) nodes whose short name is a
    # single emoji (hugely common on real meshes); fraction of nodes running
    # 2.8+ firmware that advertise a PKC public key (signed node data); and of
    # those, the fraction the connected device has manually key-verified (rare —
    # most users never verify).
    "emoji_short_fraction": 0.5,
    "pki_fraction": 0.33,
    "key_verified_fraction": 0.05,
    # Fraction of nodes the connected device has pinned as favorites (NodeInfo.is_favorite).
    "favorite_fraction": 0.0,
    # Alerts, for clients' alarm / external-notification paths:
    # - Detection sensors (DETECTION_SENSOR_APP = 10), as the firmware's
    #   DetectionSensorModule sends them: "<name> detected" on each trigger
    #   (with a trailing BEL, 0x07, when the module's send_bell is set) and
    #   "<name> state: <0|1>" on its state-broadcast interval.
    # - Alert bells: a text message with BEL in it, as the phone apps' bell
    #   button sends ("🔔 Alert Bell Character! \a").
    "detection_sensors": 2,
    "detection_events_per_hour": 0.2,  # per sensor, at peak activity
    "detection_bell_fraction": 0.5,  # sensors with send_bell on
    "detection_state_interval": 12 * 3600,  # seconds; 0 = no state broadcasts
    "alert_bells_per_day": 4,
    # Observer / RF gateway model (see replay/observer.py): when enabled, the
    # generated "all traffic that exists" stream is filtered + duplicated into
    # what a single gateway at the venue would have heard — RF loss with
    # distance, rebroadcast copies with decremented hop_limit and their own
    # SNR/RSSI, relay_node stamps, optional via_mqtt bridging. Keys mirror
    # ObserverParams (lat/lon/seed default to the venue/generate seed).
    "observer": {"enabled": False},
}

# ── Scenario presets ─────────────────────────────────────────────────────────
# Partial PROFILE overrides for whole-event scenarios, deep-merged over the
# defaults. Tunables are reviewed constants informed by the real captures
# (Burning Man 2025, DEF CON 33) — no dataset files are shipped. Geo uses public
# venue coordinates; channel names are the events' published public channels.
PRESETS: dict[str, dict] = {
    # The default synthetic conference (VLA / MeshCon) — PROFILE as-is.
    "meshcon": {},
    # Burning Man: Black Rock City playa. Sparse/open terrain (high path-loss
    # exponent), mild talker skew, a 10-day arc, the Aug-26 flood emergency +
    # subsequent shitposting spike. Observer at centre camp.
    "burningman": {
        "label_prefix": "burningman",
        "venue": {"name": "Black Rock City, NV", "lat": 40.7864, "lon": -119.2065},
        "clusters": [
            ("Center Camp", 40.7864, -119.2065, 0.6, 40),
            ("2 o'clock", 40.7920, -119.2000, 0.8, 12),
            ("10 o'clock", 40.7930, -119.2140, 0.8, 12),
            ("4 o'clock", 40.7800, -119.1980, 0.8, 11),
            ("8 o'clock", 40.7800, -119.2150, 0.8, 11),
            ("Deep Playa", 40.8000, -119.2060, 2.5, 8),
            ("The Man", 40.7864, -119.2065, 0.3, 4),
            ("Gate/Greeters", 40.7550, -119.2330, 1.0, 2),
        ],
        "channels": ["LongFast", "Everyone", "BRC", "Playa", "Rangers"],
        "text_channel_weights": [
            ("LongFast", 30),
            ("Everyone", 34),
            ("BRC", 14),
            ("Playa", 14),
            ("Rangers", 8),
        ],
        "encrypted_fraction": 0.15,
        "climate": {"t_mean": 26.0, "t_amp": 16.0, "pressure_hpa": 858.0, "nan_fraction": 0.03},
        "observer": {
            "enabled": True,
            "path_loss_exp": 3.1,
            "sigma_db": 9.0,
            "loss_floor": 0.45,
            "mqtt_fraction": 0.03,
            "fade_good_s": 240.0,
            "fade_bad_s": 90.0,
        },
        # day-2 evening: dust-storm flood emergency, then late-night shitposting
        "spikes": [
            {"start_h": 42, "hours": 3, "text_x": 6.0},
            {"start_h": 45, "hours": 4, "text_x": 2.5},
        ],
    },
    # DEF CON: dense indoor convention. Lower path-loss but heavy collisions
    # (high loss floor), ~45% foreign/encrypted, ~40% via MQTT bridge, a
    # ShortTurbo-flavoured second plane, con-hours envelope, hop-7 crankers.
    "defcon": {
        "label_prefix": "defcon",
        "venue": {"name": "Las Vegas Convention Center", "lat": 36.1312, "lon": -115.1516},
        "clusters": [
            ("Contest Area", 36.1312, -115.1516, 0.15, 44),
            ("Village Halls", 36.1330, -115.1500, 0.20, 22),
            ("Talks", 36.1300, -115.1530, 0.20, 14),
            ("Chillout", 36.1290, -115.1510, 0.20, 8),
            ("Vendor", 36.1320, -115.1490, 0.20, 6),
            ("Hotels", 36.1250, -115.1600, 1.2, 4),
            ("Hallway", 36.1312, -115.1516, 0.10, 2),
        ],
        "channels": ["LongFast", "DEFCONnect", "HackerComms", "NodeChat", "MeshCon"],
        "text_channel_weights": [
            ("LongFast", 20),
            ("DEFCONnect", 34),
            ("HackerComms", 20),
            ("NodeChat", 18),
            ("MeshCon", 8),
        ],
        "encrypted_fraction": 0.45,
        "hop_start_weights": [("3", 68), ("7", 18), ("4", 6), ("2", 5), ("5", 3)],
        "climate": {"t_mean": 22.0, "t_amp": 2.0, "pressure_hpa": 940.0, "nan_fraction": 0.02},
        "observer": {
            "enabled": True,
            "path_loss_exp": 2.6,
            "sigma_db": 8.0,
            "loss_floor": 0.62,
            "mqtt_fraction": 0.40,
            "fade_good_s": 150.0,
            "fade_bad_s": 70.0,
        },
        "spikes": [{"start_h": 33, "hours": 6, "text_x": 2.0}],
    },
}

# Config keys whose values are themselves dicts and should deep-merge (rather
# than wholesale-replace) when a profile override is applied.
_MERGE_DICT_KEYS = frozenset({"venue", "observer", "climate", "pos_interval", "tak", "bots"})


def _deep_merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in over.items():
        if k in _MERGE_DICT_KEYS and isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = {**out[k], **v}
        else:
            out[k] = v
    return out


# "conference-stress": the dense-convention scenario tuned for app stress
# replays — the defcon geometry/channels/RF model at *gateway-observed*
# density (per-node cadences throttled so 1600 nodes ≈ the real capture's
# ~18-20k packets, not the omniscient firehose) with the BBS/bot plane on:
# ping storms, tapback threads (147-reaction legendary message), bot beacons,
# and traceroute pairs. Pair with `rate`/`duration` pacing for a stress run,
# e.g. `meshtastic-mcp replay conference-stress --nodes 1600 --rate 140 --loop`.
PRESETS["conference-stress"] = _deep_merge(
    PRESETS["defcon"],
    {
        "label_prefix": "conference-stress",
        "pos_interval": {"mobile": 4800, "router": 28800, "default": 14400},
        "telemetry_interval": 28800,
        "nodeinfo_refresh": 86400,
        "nodeinfo_exchange_pairs": (0, 0),
        "nodeinfo_background_interval": 86400,
        "ack_ratio": 0.2,
        "ack_background_interval": 86400,
        "beacon_interval": 28800,
        "beacon_fraction": 0.2,
        "env_interval": 86400,
        "text_base_msgs_per_hour": 2,
        "bots": {
            "count": 17,
            "storms_per_day": 200,
            "tapback_storm": 147,
            "traceroutes_per_day": 55,
            "beacon_interval": 7200,
        },
    },
)


def _resolve_profile(profile: dict | str | None) -> dict:
    """Merge a profile override (dict / preset name / JSON path) over PROFILE."""
    if profile is None:
        return dict(PROFILE)
    if isinstance(profile, str):
        if profile in PRESETS:
            return _deep_merge(PROFILE, PRESETS[profile])
        # Non-preset strings are only ever treated as JSON files (e.g. a
        # fit_profile() dump) and must be an explicit .json path — this keeps
        # a mistyped preset name from silently opening some other file, and
        # gives a clear error. Note the MCP replay_start tool only ever passes
        # a validated preset name here, never caller-controlled paths.
        if not profile.endswith(".json"):
            raise ValueError(
                f"unknown profile {profile!r}: expected one of {sorted(PRESETS)} "
                "or a path to a .json profile file"
            )
        import json

        with open(profile) as fh:
            profile = json.load(fh)
    if not isinstance(profile, dict):
        raise TypeError(f"unsupported profile: {type(profile).__name__}")
    return _deep_merge(PROFILE, profile)


def preset_profile(name: str, override: dict | None = None) -> dict:
    """Resolve a preset name to a full profile dict, optionally deep-merging an
    override on top.

    The public, path-free entry point the ``replay_start`` MCP tool uses to
    expose scenario tunables (observer/tak/spikes/climate/…) without accepting
    a filesystem path from an untrusted caller. ``name`` must be a known preset
    (see :data:`PRESETS`); ``override`` is a partial profile dict merged with the
    same nested-dict rules as :func:`generate`'s ``profile=`` argument.
    """
    if name not in PRESETS:
        raise ValueError(f"unknown preset {name!r}: expected one of {sorted(PRESETS)}")
    base = _resolve_profile(name)
    return _deep_merge(base, override) if override else base


# Real text is short: median ~18 chars, p90 ~79. About half of messages are
# terse one-liners / acks / emoji, so the generator mixes these in with the
# themed lines below to match the observed length distribution (synthetic only).
_SHORT = [
    "here",
    "ack",
    "ttyl",
    "on my way",
    "👍",
    "🔥",
    "🫡",
    "copy",
    "anyone on?",
    "test",
    "hello mesh",
    "gm",
    "o/",
    "nice",
    "lol",
    "+1",
    "thanks!",
    "where you at",
    "radio check",
    "73",
    # medium one-liners — real short messages skew a bit longer (p50 ~18-25)
    "on my way back to camp",
    "meet at the coffee truck?",
    "anyone got a spare battery pack",
    "heading to the north arm now",
    "signal is great from up here",
    "save me a seat at the talk",
    "who else is hearing this hop",
    "back online, swapped batteries",
]

KM_PER_DEG_LAT = 110.574
_ROUTER_NAMES = [
    "VLA-Hub",
    "NorthArm-RTR",
    "SWArm-RTR",
    "SEArm-RTR",
    "Datil-Gate",
    "SouthBaldy-HI",
    "Davenport-HI",
    "BaseCamp",
]
_ADJ = [
    "Solar",
    "Dusty",
    "Quartz",
    "Coyote",
    "Mesa",
    "Radio",
    "Photon",
    "Yagi",
    "Helix",
    "Lora",
    "Packet",
    "Sage",
    "Mojave",
    "Cactus",
    "Beacon",
    "Drift",
    "Static",
    "Cosmic",
    "Array",
    "Dipole",
]
_NOUN = [
    "Hopper",
    "Relay",
    "Pinger",
    "Nomad",
    "Scout",
    "Hauler",
    "Whip",
    "Node",
    "Wanderer",
    "Owl",
    "Jackrabbit",
    "Roadrunner",
    "Antenna",
    "Gremlin",
    "Spark",
    "Burro",
    "Tumbleweed",
    "Hawk",
]

# Emoji short-names — Meshtastic short names are ≤4 UTF-8 bytes, and a single
# emoji is a hugely popular choice on real meshes. Big pool so `--nodes 1600`
# shows real variety, not the same 4 faces.
_EMOJI_SHORT = [
    "🥔",
    "🔥",
    "⚡",
    "📡",
    "🛰",
    "🗼",
    "🌵",
    "🏜",
    "🌄",
    "🦅",
    "🦉",
    "🐇",
    "🐢",
    "🦎",
    "🐍",
    "🦂",
    "🐝",
    "🐺",
    "🦊",
    "🐉",
    "👽",
    "🤖",
    "💀",
    "🎃",
    "👾",
    "🕹",
    "🎛",
    "🔋",
    "🔌",
    "📶",
    "🛜",
    "🧭",
    "⛺",
    "🚐",
    "🚙",
    "🏔",
    "🌲",
    "☀",
    "🌙",
    "⭐",
    "✨",
    "☄",
    "🌈",
    "❄",
    "🌊",
    "🎯",
    "🚀",
    "🛸",
    "🔭",
    "🧲",
    "💡",
    "🔦",
    "🗝",
    "🦄",
    "🐙",
    "🦖",
    "🦕",
    "🐧",
    "🍄",
    "🌮",
]

# Infrastructure short-names lean into role puns — routers/relays/hubs get a
# tower/antenna/relay-themed emoji instead of a terse abbreviation, because even
# the backbone deserves a little personality.
_INFRA_EMOJI = [
    "🗼",  # tower
    "📡",  # dish / relay
    "🛰",  # satellite
    "🛜",  # wireless
    "🕸",  # the mesh itself
    "🔀",  # a router, routing
    "🚦",  # traffic control
    "🏃",  # relay runner
    "🧭",  # always points the way
    "🗄",  # the server rack
    "🌐",  # the network
    "📶",  # full bars, always
    "⚡",  # mains-powered, never sleeps
    "🎛",  # the mixing board
]


def _get_faker():
    """Return a cached Faker instance if the optional [sim] extra is installed,
    else None. Names fall back to the built-in adjective+noun pools when absent,
    so Faker only *improves* names and nothing depends on it."""
    if _get_faker._cache is not _UNSET:  # type: ignore[attr-defined]
        return _get_faker._cache  # type: ignore[attr-defined]
    try:
        from faker import Faker

        _get_faker._cache = Faker()  # type: ignore[attr-defined]
    except Exception:
        _get_faker._cache = None  # type: ignore[attr-defined]
    return _get_faker._cache  # type: ignore[attr-defined]


_UNSET = object()
_get_faker._cache = _UNSET  # type: ignore[attr-defined]

# Ham-style callsign parts for a callsign-flavored subset (no Faker needed).
_CALL_PREFIX = ["K", "W", "N", "A", "KJ", "KD", "KC", "WA", "AB", "AC", "AD", "AA"]


def _gen_node_name(name_seed: int, fake) -> str:
    """A synthetic, human-ish node long-name from a per-node seed.

    Deterministic in `name_seed` (its own RNG) so the outer sim RNG stream is
    unaffected by whether Faker is installed. With Faker: a mix of person names,
    handles, "<name>'s <device>", and callsigns. Without: the adjective+noun
    pools. Every value is generated — no real capture identity is used.
    """
    r = random.Random(name_seed)
    if fake is not None:
        fake.seed_instance(name_seed)
        style = r.random()
        if style < 0.40:
            return fake.name()
        if style < 0.62:
            return f"{fake.first_name()}'s {r.choice(_NOUN)}"
        if style < 0.80:
            return fake.user_name()
        if style < 0.92:
            return _callsign(r)
        return f"{fake.city()} {r.choice(_NOUN)}"
    return f"{r.choice(_ADJ)} {r.choice(_NOUN)}"


def _callsign(r: random.Random) -> str:
    """A ham-style callsign, e.g. `KJ7ABC` (synthetic — not a real license)."""
    suffix = "".join(r.choice("ABCDEFGHIJKLMNOPQRSTUVWXYZ") for _ in range(3))
    return f"{r.choice(_CALL_PREFIX)}{r.randint(0, 9)}{suffix}"


def _short_from_long(long: str) -> str:
    """A ≤4-char alnum short name derived from a long name (initials/prefix)."""
    words = [w for w in "".join(c if c.isalnum() or c == " " else " " for c in long).split() if w]
    if len(words) >= 2:
        return (words[0][:2] + words[1][:2]).title()[:4]
    alnum = "".join(c for c in long if c.isalnum())
    return (alnum[:4] or "NODE").title()


_CHATTER = {
    "LongFast": [
        "good morning MeshCon ☀️ coffee truck is at base camp",
        "anyone else seeing the VLA hub at -118? insane range out here",
        "hop count to Datil is 2 from base camp, who's relaying?",
        "7000ft and the sunset is unreal tonight 🌄",
        "mesh is solid across the whole array, nice work routers",
        "battery at 14% gonna drop off for a bit, ttyl",
        "first contact from the South Baldy router! 41km 🎉",
        "{h} you copy? trying to range test toward Davenport",
    ],
    "MeshCon": [
        "📣 Keynote starts 10:00 in the Dish Dome",
        "📣 Lightning talks at 14:00, signup on the mesh waypoint",
        "📣 Evening social + antenna shootout at 19:00, BYO node",
        "📣 Bus to Datil dinner leaves 18:30 sharp from the lot",
        "📣 CTF scoreboard is live on the Hax channel",
    ],
    "Talks": [
        "great talk on RF propagation, slides on the swap channel?",
        "question about hop_limit tuning for dense meshes — anyone?",
        "the neighbor-info deep dive was 🔥",
        "loved the store&forward demo, did it survive the gap test",
    ],
    "Swap": [
        "WTS: RAK4631 w/ enclosure, $35, at table 7",
        "ISO a spare 915MHz antenna, will trade stickers",
        "trading a Heltec V3 for a Station G2, hmu",
        "spare LiPo 18650s, 4 for $10, find {h} at the SW arm",
    ],
    "Hax": [
        "CTF flag 3 is hidden in a waypoint description 👀",
        "decoded the paxcounter beacon, neat little payload",
        "scoreboard: {h} just took the lead, gg",
        "managed to traceroute the whole array in one shot, 5 hops",
    ],
    "Staff": [
        "router on the north arm dropped, sending someone up",
        "chutil on primary hit 38%, throttling beacons",
        "swapped the South Baldy battery, voltage healthy again",
    ],
}

# ── BBS/bot plane pools (all synthetic; see PROFILE["bots"]) ─────────────────
# Bot identities in the meshing-around style: (long_name, short_name, hw).
_BOT_IDENTITIES = [
    ("SpudBot BBS", "SPUD", "RAK4631"),
    ("PongMaster 9000", "PONG", "HELTEC_V3"),
    ("MOTD-Bot", "MOTD", "HELTEC_V3"),
    ("JokeBot", "HAHA", "T_DECK"),
    ("WX-Bot", "WX", "RAK4631"),
    ("DopeWars Dealer", "DOPE", "T_DECK"),
    ("Lemonade Stand", "LMND", "HELTEC_V3"),
    ("Blackjack Table", "BJ21", "T_ECHO"),
    ("MailRoom BBS", "MAIL", "RAK4631"),
    ("Solar Oracle", "SOLR", "HELTEC_V3"),
    ("TideBot", "TIDE", "T_ECHO"),
    ("WikiGnome", "WIKI", "HELTEC_V3"),
    ("AskAI Gremlin", "AI", "T_DECK"),
    ("SysInfo Snitch", "SYS", "RAK4631"),
    ("AlertBot", "ALRT", "HELTEC_V3"),
    ("HamTest Elmer", "HAM", "T_ECHO"),
    ("LastHeard Lurker", "LHRD", "HELTEC_V3"),
]
# Above the attendee draw range (`_build_nodes` uses 0x10000000..0xEFFFFFFF) and
# below broadcast (0xFFFFFFFF), so bot nums never collide with a generated
# attendee and merge in the node DB. Room for tens of thousands of bots.
_BOT_BASE_NUM = 0xF0000001

# attendee trigger -> ((min, max) bots that pile on, reply templates)
_BOT_TRIGGERS: dict[str, tuple[tuple[int, int], list[str]]] = {
    "ping": ((5, 17), ["🏓PONG", "🏓PONG @ SNR {snr}dB {hops} hops", "PONG! 🥔", "pong."]),
    "cmd": ((1, 3), ["CMD: ping motd wx joke bbs mail games lheard whereami wiki: askai"]),
    "motd": ((1, 2), ["MOTD: welcome to the con mesh! text 'cmd' for menu. be kind, mesh on 🥔"]),
    "wx": ((1, 2), ["☀️ 104F clear, wind S 5mph, UV 11 — hydrate!", "🌡️ 40C. it's a dry heat."]),
    "joke": (
        (1, 3),
        [
            "why did the packet cross the mesh? to get 7 hops away 😂",
            "I'd tell you a UDP joke but you might not get it",
            "my other node is a potato 🥔",
        ],
    ),
    "dopewars": ((1, 1), ["💊 DopeWars: cash $2000, 0 units. 'buy'/'sell'/'jet' to play"]),
    "lemonstand": ((1, 1), ["🍋 Lemonade: day 1, 72F. cups 25c. how many pitchers?"]),
    "blackjack": ((1, 1), ["🃏 Blackjack: you drew K♠ 7♦ (17). hit or stand?"]),
    "bbslist": ((1, 2), ["📬 BBS: 3 unread. 'bbsread' to read, 'bbspost' to post"]),
    "lheard": ((1, 2), ["Last heard: SPUD(1m) PONG(2m) HAHA(4m) WX(7m) DOPE(9m)"]),
    "whereami": ((1, 1), ["📍 you are ~0.4mi from the Contest Area gateway"]),
    "sysinfo": ((1, 1), ["⚙️ up 2d7h, batt 101%, ch util 41%, airtime 9.8%"]),
    "hfcond": ((1, 1), ["📡 solar: SFI 142 A 8 K 2 — 20m open, 40m fair"]),
    "askai": ((1, 1), ["🤖 pondering...", "🤖 42. next question."]),
    "wiki: mesh": ((1, 1), ["📖 mesh: a network topology where nodes relay data..."]),
}
_BOT_EGGING = [
    "PSA: all the bots reply to ping. do NOT ping",
    "ping it. PING IT.",
    "lmaooo the bots are talking to each other again",
    "who let this many BBS bots on one channel",
    "someone said ping and my phone had a seizure",
    "bot fight! bot fight!",
    "🥔🥔🥔",
    "stop egging the bots (do it again)",
    "channel util is 60% thanks to the pong storm",
    "petition to rename this channel #botherd",
    "the bots have achieved consciousness. they choose violence",
    "I muted this channel and I can still hear the pongs",
]
# The one broadcast the whole con reacts to (PROFILE["bots"]["tapback_storm"]
# reactions). Contains the word "tapback" on purpose — searchable in an app.
_BOT_LEGENDARY = "PSA: all the bots reply to ping. do NOT ping. tapback this so people see it"
_TAPBACK_EMOJI = ["👍", "😂", "🤣", "💀", "🔥", "❤️", "🏓", "🥔", "👀", "😮", "💯", "🫡"]


def _weighted(rng: random.Random, pairs: list[tuple[str, int]]) -> str:
    total = sum(w for _, w in pairs)
    r = rng.uniform(0, total)
    upto = 0.0
    for v, w in pairs:
        upto += w
        if r <= upto:
            return v
    return pairs[-1][0]


def _enum(enum_type, name, default=0):
    try:
        return enum_type.Value(name)
    except Exception:
        return default


def _jitter(rng, lat, lon, spread_km):
    kmlon = 111.320 * math.cos(math.radians(lat))
    return (
        lat + rng.gauss(0, spread_km / 2) / KM_PER_DEG_LAT,
        lon + rng.gauss(0, spread_km / 2) / max(kmlon, 1e-6),
    )


def _activity(hod: float) -> float:
    if hod < 6:
        return 0.06
    if hod < 8:
        return 0.06 + 0.5 * (hod - 6) / 2
    if hod < 12:
        return 0.7
    if hod < 13:
        return 0.55
    if hod < 18:
        return 0.75
    if hod < 23:
        return 1.0
    return 0.3


def _text_env(hod: float) -> float:
    base = _activity(hod)
    if 18 <= hod < 23:
        return base * 1.6
    if 9 <= hod < 18:
        return base * 0.7
    return base * 0.25


# How many hops a packet has already taken when the observer hears it (drives
# hop_limit = hop_start - taken); matches the observed remaining-hop spread.
_HOPS_TAKEN_WEIGHTS = [(0, 30), (1, 28), (2, 22), (3, 14), (4, 5), (5, 1)]

# Per-portnum MeshPacket.priority (matches firmware behaviour: periodic beacons
# are BACKGROUND, text is DEFAULT, ACKs are ACK, admin/traceroute RELIABLE).
_PRIORITY = {1: 64, 5: 120, 6: 70, 70: 70}
_PRIORITY_DEFAULT = 10  # BACKGROUND


def _hops_taken(rng: random.Random, hop_start: int) -> int:
    return min(hop_start, int(_weighted(rng, [(str(h), w) for h, w in _HOPS_TAKEN_WEIGHTS])))


def _mp(
    pid,
    frm,
    to,
    portnum,
    payload,
    hop_limit,
    hop_start,
    ch_idx,
    *,
    priority: int = 0,
    want_response: bool = False,
    request_id: int = 0,
    reply_id: int = 0,
    emoji: bool = False,
) -> bytes:
    mp = mesh_pb2.MeshPacket()
    setattr(mp, "from", frm & 0xFFFFFFFF)
    mp.to = to & 0xFFFFFFFF
    mp.id = pid & 0xFFFFFFFF
    mp.hop_start = max(0, hop_start)
    mp.hop_limit = max(0, min(hop_limit, mp.hop_start))
    mp.channel = ch_idx
    if priority:
        mp.priority = priority
    mp.decoded.portnum = portnum
    mp.decoded.payload = payload
    if want_response:
        mp.decoded.want_response = True
    if request_id:  # nonzero => this packet is a response to that request
        mp.decoded.request_id = request_id & 0xFFFFFFFF
    if reply_id:  # nonzero + emoji => a tapback (emoji reaction) on that message
        mp.decoded.reply_id = reply_id & 0xFFFFFFFF
    if emoji:
        mp.decoded.emoji = 1
    return mp.SerializeToString()


# Encrypted-payload sizes mirror the underlying portnum mix (position ~24-32 B,
# nodeinfo ~64-80 B, telemetry ~32 B, text variable with a long tail).
_ENC_LEN_WEIGHTS = [
    ("24", 30),
    ("32", 25),
    ("48", 15),
    ("64", 10),
    ("80", 8),
    ("120", 6),
    ("180", 4),
    ("232", 2),
]


def _mp_enc(rng, pid, frm, hop_start, ch_hash) -> bytes:
    """An encrypted (undecodable) packet — models traffic on a channel/key the
    viewer lacks (DEF CON ran ~45% such 'foreign' traffic). ``ch_hash`` is the
    OTA channel-hash byte a real radio would report (not a settings index)."""
    mp = mesh_pb2.MeshPacket()
    setattr(mp, "from", frm & 0xFFFFFFFF)
    mp.to = 0xFFFFFFFF
    mp.id = pid & 0xFFFFFFFF
    mp.hop_start = max(0, hop_start)
    mp.hop_limit = max(0, hop_start - _hops_taken(rng, hop_start))
    mp.channel = ch_hash & 0xFF
    base = int(_weighted(rng, _ENC_LEN_WEIGHTS))
    mp.encrypted = bytes(rng.randint(0, 255) for _ in range(max(16, base + rng.randint(-6, 6))))
    return mp.SerializeToString()


def _emit_encrypted(
    rng: random.Random,
    P: dict,
    packets: list[tuple[int, bytes, str]],
    pid_counter: itertools.count,
    *,
    nodes: int,
    start_epoch: int,
    end_epoch: int,
    hod,
) -> None:
    """Append encrypted/foreign traffic: packets on channels the viewer can't
    decode, from "heard but unknown" neighbour nodes (no NodeInfo). The count is
    sized so encrypted packets are ``encrypted_fraction`` of the *final* stream
    (DEF CON ran ~45%). Foreign traffic is largely independent of the event's
    diurnal rhythm. Mutates ``packets`` in place.
    """
    frac = P.get("encrypted_fraction", 0.0)
    if frac <= 0 or not packets:
        return
    n_enc = int(len(packets) * frac / max(1e-6, 1.0 - frac))
    foreign = [rng.randint(0x10000000, 0xEFFFFFFF) for _ in range(max(5, nodes // 8))]
    foreign_hs = {f: int(_weighted(rng, P["hop_start_weights"])) for f in foreign}
    # a handful of foreign channels, each with a realistic OTA hash byte
    foreign_hashes = [rng.randint(1, 255) for _ in range(rng.randint(2, 4))]
    added = attempts = 0
    while added < n_enc and attempts < n_enc * 10:
        attempts += 1
        t = rng.randint(start_epoch, end_epoch - 1)
        if rng.random() > _activity(hod(t)) * 0.4 + 0.6:
            continue
        f = rng.choice(foreign)
        packets.append(
            (
                t,
                _mp_enc(rng, next(pid_counter), f, foreign_hs[f], rng.choice(foreign_hashes)),
                "LongFast",
            )
        )
        added += 1


def _emit_bots(
    rng: random.Random,
    P: dict,
    node_rows: list[NodeRow],
    ch_index: dict[str, int],
    chans: list[str],
    *,
    start_epoch: int,
    end_epoch: int,
    pid_counter: itertools.count,
) -> tuple[list[NodeRow], list[tuple[int, bytes, str]]]:
    """The BBS/bot plane (see ``PROFILE["bots"]``): returns ``(bot_rows, packets)``.

    Emits, across the capture span: attendee-trigger storms (``ping`` draws a
    multi-bot pong pile-on plus bot-to-bot chain reactions; menu commands draw
    1-3 replies), attendee egging commentary, tapback (emoji-reaction) storms —
    a power-law long tail plus one legendary broadcast (:data:`_BOT_LEGENDARY`)
    collecting ``tapback_storm`` reactions — per-bot advertisement beacons, and
    attendee→bot traceroute request/response pairs. Everything references real
    packet ids (tapbacks via ``reply_id``, traceroute responses via
    ``request_id``) so apps thread the scene correctly.
    """
    cfg = dict(P.get("bots") or {})
    n_bots = int(cfg.get("count", 0))
    if n_bots <= 0 or not node_rows:
        return [], []
    span = end_epoch - start_epoch
    days = max(1.0, span / 86400.0)
    venue = P.get("venue") or {}
    vlat, vlon = float(venue.get("lat", 0.0)), float(venue.get("lon", 0.0))

    bot_rows: list[NodeRow] = []
    for i in range(n_bots):
        ln, sn, hw = _BOT_IDENTITIES[i % len(_BOT_IDENTITIES)]
        if i >= len(_BOT_IDENTITIES):  # cycle the pool with a numeric suffix
            ln, sn = f"{ln} {i + 1}", f"{sn[:2]}{i + 1}"
        num = _BOT_BASE_NUM + i
        bot_rows.append(
            NodeRow(
                num=num,
                node_id=f"!{num:08x}",
                long_name=ln,
                short_name=sn,
                hw_model=hw,
                role="CLIENT",
                lat_i=int((vlat + rng.uniform(-0.004, 0.004)) * 1e7) if vlat else None,
                lon_i=int((vlon + rng.uniform(-0.005, 0.005)) * 1e7) if vlon else None,
            )
        )
    bot_nums = [b.num for b in bot_rows]
    attendees = [nr.num for nr in rng.sample(node_rows, min(250, len(node_rows)))]
    routers = [nr.num for nr in node_rows if (nr.role or "").startswith("ROUTER")][:8]

    scene_chans = [c for c in (cfg.get("channels") or []) if c in ch_index] or chans[:2]
    out: list[tuple[int, bytes, str]] = []
    # famous messages awaiting tapback storms: (pkt_id, t, ch, fame)
    famous: list[tuple[int, int, str, float]] = []

    def say(frm: int, t: int, body: str, ch: str, fame: float = 0.0) -> int:
        pid = next(pid_counter)
        out.append((t, _mp(pid, frm, BROADCAST, 1, body.encode("utf-8"), 3, 3, ch_index[ch]), ch))
        if fame > 0:
            famous.append((pid, t, ch, fame))
        return pid

    def tapback(frm: int, t: int, target_id: int, ch: str) -> None:
        out.append(
            (
                t,
                _mp(
                    next(pid_counter),
                    frm,
                    BROADCAST,
                    1,
                    rng.choice(_TAPBACK_EMOJI).encode("utf-8"),
                    3,
                    3,
                    ch_index[ch],
                    reply_id=target_id,
                    emoji=True,
                ),
                ch,
            )
        )

    # bots introduce themselves once (apps that build the DB off-stream see them)
    for b in bot_rows:
        out.append(
            (
                start_epoch + rng.randint(0, 300),
                _mp(next(pid_counter), b.num, BROADCAST, 4, _pl_nodeinfo(b), 3, 3, 0),
                chans[0],
            )
        )

    # ── con-hours storm timeline: trigger -> bot pile-on -> bot-to-bot chains ──
    trig_names = list(_BOT_TRIGGERS)
    for _ in range(int(float(cfg.get("storms_per_day", 200)) * days)):
        day = rng.randrange(max(1, int(days)))
        hour = rng.choice([*range(10, 24), 0, 1])  # con hours: 10:00..02:00
        # clamp into [start_epoch, end_epoch): a sub-hour span (tiny test caps)
        # would otherwise push `end_epoch - 3600` below start and emit
        # out-of-window / negative-offset packets.
        t = max(
            start_epoch,
            min(start_epoch + day * 86400 + hour * 3600 + rng.randrange(3600), end_epoch - 1),
        )
        ch = rng.choice(scene_chans)
        trig = rng.choice(trig_names)
        say(rng.choice(attendees), t, trig, ch, fame=0.15 if trig == "ping" else 0.05)
        lo, hi = _BOT_TRIGGERS[trig][0]
        tt = t
        for bot_num in rng.sample(bot_nums, rng.randint(min(lo, n_bots), min(hi, n_bots))):
            tt += rng.randint(1, 6)
            tpl = rng.choice(_BOT_TRIGGERS[trig][1])
            body = tpl.format(snr=round(rng.uniform(-12, 8), 1), hops=rng.randint(0, 3))
            say(bot_num, tt, body, ch, fame=0.10 if trig in ("ping", "joke") else 0.03)
        # bot-to-bot chain: pong storms re-trigger other bots
        if trig == "ping" and rng.random() < 0.55:
            pongs = ["🏓PONG", "pong?", "PONG 🏓 (again)"]
            for _ in range(rng.randint(2, 8)):
                tt += rng.randint(1, 5)
                say(rng.choice(bot_nums), tt, rng.choice(pongs), ch)
        if rng.random() < 0.65:  # attendee egging commentary
            tt += rng.randint(3, 30)
            say(rng.choice(attendees), tt, rng.choice(_BOT_EGGING), ch, fame=0.25)

    # ── the legendary broadcast the whole con tapbacks ──
    n_legendary = min(int(cfg.get("tapback_storm", 150)), len(attendees))
    if n_legendary > 0:
        t_leg = start_epoch + (span * 2) // 3  # evening, two-thirds through
        leg_id = say(rng.choice(attendees), t_leg, _BOT_LEGENDARY, scene_chans[0])
        tt = t_leg
        for who in rng.sample(attendees, n_legendary):
            tt += rng.randint(1, 25)
            tapback(who, tt, leg_id, scene_chans[0])

    # ── tapback long tail on famous messages (power-law-ish) ──
    for pkt_id, t, ch, fame in famous:
        if rng.random() < fame * 0.3:
            n_react = rng.randint(8, 40)  # hot message
        elif rng.random() < 0.35:
            n_react = rng.randint(1, 5)  # ordinary reactions
        else:
            continue
        tt = t
        for who in rng.sample(attendees, min(n_react, len(attendees))):
            tt += rng.randint(1, 40)
            tapback(who, tt, pkt_id, ch)

    # ── bot advertisement beacons (MESH_BEACON_APP) ──
    beacon_iv = int(cfg.get("beacon_interval", 7200))
    if beacon_iv > 0:
        for b in bot_rows:
            pl = beacon_payload(
                f"{b.long_name} here — text 'cmd' for menu",
                offer_region="US",
                offer_preset="LONG_FAST",
            )
            t = start_epoch + rng.randrange(beacon_iv)
            while t < end_epoch:
                raw = _mp(next(pid_counter), b.num, BROADCAST, MESH_BEACON_APP, pl, 3, 3, 0)
                out.append((t, raw, chans[0]))
                t += beacon_iv + rng.randint(-beacon_iv // 10, beacon_iv // 10)

    # ── attendees tracerouting bots (request -> response pairs) ──
    for _ in range(int(float(cfg.get("traceroutes_per_day", 50)) * days)):
        t = start_epoch + rng.randrange(span)
        who, bot = rng.choice(attendees), rng.choice(bot_nums)
        ch = rng.choice(scene_chans)
        req_pid = next(pid_counter)
        out.append((t, _mp(req_pid, who, bot, 70, b"", 3, 3, ch_index[ch], want_response=True), ch))
        relay_pool = [r for r in routers if r != who]
        relays = [rng.choice(relay_pool)] if relay_pool and rng.random() < 0.7 else []
        out.append(
            (
                t + rng.randint(1, 8),
                _mp(
                    next(pid_counter),
                    bot,
                    who,
                    70,
                    _pl_traceroute(rng, relays),
                    3 - len(relays),
                    3,
                    ch_index[ch],
                    request_id=req_pid,
                ),
                ch,
            )
        )

    return bot_rows, out


def _build_nodes(
    rng: random.Random, P: dict, *, nodes: int, days: int, start_epoch: int
) -> tuple[list[NodeRow], list[dict]]:
    """Construct the node DB: ``(node_rows, meta)``.

    The first 8 nodes are always infrastructure (4 ROUTER + 4 ROUTER_LATE) named
    from :data:`_ROUTER_NAMES`; the rest draw role/cluster/hardware from the
    profile weights. ``meta`` carries the per-node simulation state the emitters
    need (position, talkativeness, hop_start, battery persona, chutil gain, and
    presence window). All draws come from ``rng`` in a fixed order so the
    capture stays byte-for-byte reproducible.
    """
    node_rows: list[NodeRow] = []
    meta: list[dict] = []
    used: set[int] = set()
    cl_w = [(c, c[4]) for c in P["clusters"]]
    ridx = 0
    fake = _get_faker()  # None unless the [sim] extra is installed
    emoji_frac = P.get("emoji_short_fraction", 0.5)
    pki_frac = P.get("pki_fraction", 0.33)
    verified_frac = P.get("key_verified_fraction", 0.05)
    # Node identity (names, emoji shorts, PKC keys) draws from a *child* RNG so
    # tuning these cosmetic fractions never perturbs the simulation stream
    # (positions, traffic, text) — otherwise a fraction tweak shifts every
    # downstream packet and drifts the calibrated realism bands.
    id_rng = random.Random(rng.getrandbits(64))
    for i in range(nodes):
        while True:
            num = rng.randint(0x10000000, 0xEFFFFFFF)
            if num not in used:
                used.add(num)
                break
        if i < 8:
            role = "ROUTER" if i < 4 else "ROUTER_LATE"
            cl = P["clusters"][i % 7]
        else:
            role = _weighted(rng, P["role_weights"])
            cl = _weighted_cluster(rng, cl_w)
        if role in ("ROUTER", "ROUTER_LATE") and ridx < len(_ROUTER_NAMES):
            long = _ROUTER_NAMES[ridx]
            # infra nodes get a role-pun emoji short (cycled so the backbone
            # shows distinct icons), not a terse abbreviation.
            short = _INFRA_EMOJI[ridx % len(_INFRA_EMOJI)]
            ridx += 1
        else:
            # per-node name seed keeps names deterministic whether or not Faker
            # is installed (only the name string differs).
            long = _gen_node_name(id_rng.getrandbits(32), fake)
            short = (
                id_rng.choice(_EMOJI_SHORT)
                if id_rng.random() < emoji_frac
                else _short_from_long(long)
            )
        # 2.8 signed node data: a public key on ~pki_frac of nodes running 2.8+
        # firmware, a slice of which the connected device has verified.
        if id_rng.random() < pki_frac:
            pubkey = bytes(id_rng.getrandbits(8) for _ in range(32))
            verified = id_rng.random() < verified_frac
        else:
            pubkey, verified = None, False
        lat, lon = _jitter(rng, cl[1], cl[2], cl[3])
        mobile = role == "TRACKER" or cl[0] == "Rovers"
        # Talkativeness: real meshes are heavily skewed (top ~1% of nodes carry a
        # third of all traffic). A lognormal tail + an infra boost reproduces it;
        # the factor scales a node's beacon cadence below.
        talk = min(25.0, max(0.25, rng.lognormvariate(0.0, 0.9)))
        infra = role.startswith("ROUTER") or role == "SENSOR"
        # Battery persona: plugged nodes report 101; the rest discharge at a
        # per-node rate and bottom out at 0 (both modes appear in real data).
        if infra or rng.random() < P["plugged_fraction"]:
            batt = (101.0, 0.0)
        else:
            batt = (rng.uniform(40.0, 100.0), rng.uniform(2.0, 10.0))
        if role.startswith("ROUTER"):
            talk *= 8.0
        elif role == "SENSOR":
            talk *= 5.0
        # Presence/churn drives the real heavy skew: infrastructure persists the
        # whole event, but most attendees are transient (arrive any time, stay a
        # while, leave) so they emit only a handful of packets. join anytime;
        # presence is lognormal (median ~2h) clamped to the event length.
        event_h = days * 24
        if infra:
            join_h, stay_h = 0.0, float(event_h)
        else:
            join_h = rng.uniform(0, max(0.1, event_h - 0.5))
            stay_h = min(event_h - join_h, max(0.2, rng.lognormvariate(0.7, 1.0)))
        node_rows.append(
            NodeRow(
                num,
                f"!{num:08x}",
                long,
                short,
                _weighted(rng, P["hw_weights"]),
                role,
                int(lat * 1e7),
                int(lon * 1e7),
                public_key=pubkey,
                key_verified=verified,
            )
        )
        meta.append(
            {
                "num": num,
                "lat_i": int(lat * 1e7),
                "lon_i": int(lon * 1e7),
                "role": role,
                "mobile": mobile,
                "talk": talk,
                "hop_start": int(_weighted(rng, P["hop_start_weights"])),
                "batt": batt,
                # per-node chutil gain: what fraction of the mesh's airtime this
                # node's radio actually hears (distance/terrain dependent)
                "ch_gain": rng.uniform(0.1, 0.9),
                "join_t": start_epoch + int(join_h * 3600),
                "leave_t": start_epoch + int((join_h + stay_h) * 3600),
            }
        )
    return node_rows, meta


def _is_favorite(num: int, fraction: float) -> bool:
    """Whether the connected device pins `num`, from a hash of the node number.

    Draws no RNG, so turning favorites on leaves every name, key and packet unchanged.
    """
    return zlib.crc32(num.to_bytes(4, "little")) / 2**32 < fraction


def _beacon_presets(P: dict) -> list[str]:
    """The profile's `beacon_presets` as ModemPreset names; raises on an unknown one."""
    presets = P.get("beacon_presets") or ["LONG_FAST"]
    if not isinstance(presets, (list, tuple)):
        raise ValueError(f"beacon_presets must be a list of ModemPreset names, got {presets!r}")
    known = config_pb2.Config.LoRaConfig.ModemPreset.keys()
    names = [str(p).strip().upper() for p in presets]
    bad = [p for p, name in zip(presets, names, strict=True) if name not in known]
    if bad:
        raise ValueError(f"unknown beacon_presets {bad}: expected ModemPreset names {known}")
    return names


def generate(
    *,
    nodes: int = 800,
    days: int = 3,
    start: int | None = None,
    seed: int = 1337,
    channels: list[str] | None = None,
    text_scale: float = 1.0,
    profile: dict | str | None = None,
) -> Capture:
    """Generate a synthetic capture in memory.

    ``profile`` is a partial :data:`PROFILE` override: a dict, a path to a JSON
    file (e.g. one produced by :func:`fit_profile`), or a preset name from
    :data:`PRESETS` (``meshcon`` / ``burningman`` / ``defcon``). Nested config
    dicts (venue/observer/climate/pos_interval) deep-merge over the defaults.
    """
    P = _resolve_profile(profile)
    beacon_presets = _beacon_presets(P)
    rng = random.Random(seed)
    chans = channels or list(P["channels"])
    ch_index = {c: i for i, c in enumerate(chans)}
    start_epoch = int(start if start is not None else time.time())
    end_epoch = start_epoch + days * 86400

    def hod(t):
        return ((t - start_epoch) / 3600.0) % 24

    node_rows, meta = _build_nodes(rng, P, nodes=nodes, days=days, start_epoch=start_epoch)

    packets: list[tuple[int, bytes, str]] = []
    routers = [m for m in meta if m["role"].startswith("ROUTER")]
    sensors = [m for m, nr in zip(meta, node_rows, strict=False) if nr.role == "SENSOR"]
    by_num = {nr.num: nr for nr in node_rows}
    hop_starts = {m["num"]: m["hop_start"] for m in meta}
    # packet-id counter is local so a given (seed, nodes, days, start) is
    # byte-for-byte reproducible across calls in the same process
    pid_counter = itertools.count(0x10000001)

    tel_pending: list[tuple[int, dict]] = []

    def add(t, frm, to, pn, payload, ch="LongFast", hop=None, want_response=False, request_id=0):
        # hop_limit derives from the sender's configured hop_start minus a
        # realistic hops-already-taken draw; callers pass an explicit remaining
        # `hop` for DMs/ACKs/traceroute (clamped to the sender's hop_start).
        # Returns the packet id so a later packet can respond to this one
        # (decoded.request_id — how a traceroute response references its request).
        hs = hop_starts.get(frm & 0xFFFFFFFF, 3)
        hl = (hs - _hops_taken(rng, hs)) if hop is None else min(hop, hs)
        pid = next(pid_counter)
        packets.append(
            (
                t,
                _mp(
                    pid,
                    frm,
                    to,
                    pn,
                    payload,
                    max(0, hl),
                    hs,
                    ch_index.get(ch, 0),
                    priority=_PRIORITY.get(pn, _PRIORITY_DEFAULT),
                    want_response=want_response,
                    request_id=request_id,
                ),
                ch,
            )
        )
        return pid

    # -- periodic per-node traffic (only while the node is present) --
    for m, nr in zip(meta, node_rows, strict=False):
        jt = m["join_t"]
        node_end = min(end_epoch, m["leave_t"])
        if jt < node_end:
            add(jt, m["num"], BROADCAST, 4, _pl_nodeinfo(nr))
            # arrival exchange storm: peers swap NodeInfo with the newcomer
            # (want_response request -> reply, sometimes a routing ACK). This
            # is what makes real meshes NODEINFO-dominated.
            k = rng.randint(*P["nodeinfo_exchange_pairs"])
            for peer in rng.sample(meta, min(len(meta), k + 1)):
                if peer["num"] == m["num"]:
                    continue
                t0 = jt + rng.randint(2, 90)
                peer_info = _pl_nodeinfo(by_num[peer["num"]])
                add(t0, peer["num"], m["num"], 4, peer_info, want_response=True)
                if rng.random() < 0.85:
                    add(t0 + rng.randint(1, 6), m["num"], peer["num"], 4, _pl_nodeinfo(nr))
                if rng.random() < P["ack_ratio"] * 0.4:
                    add(t0 + rng.randint(2, 9), m["num"], peer["num"], 5, _pl_routing_ack(), hop=0)
        talk = m["talk"]
        pos_iv = (
            P["pos_interval"]["mobile"]
            if m["mobile"]
            else P["pos_interval"]["router"]
            if m["role"].startswith("ROUTER")
            else P["pos_interval"]["default"]
        )
        # Talkativeness skews *social* traffic hard, but position beacons only
        # mildly, and telemetry not at all — telemetry cadence is a fixed
        # firmware default for every role (infra dominance in real captures
        # comes from persistent presence, not a faster clock).
        pos_iv = max(30, pos_iv / talk**0.35)
        tel_iv = P["telemetry_interval"]
        t = jt + rng.randint(0, 300)
        while t < node_end:
            if rng.random() < _activity(hod(t)) + 0.1:
                add(t, m["num"], BROADCAST, 3, _pl_position(rng, m, t))
            t += int(pos_iv * rng.uniform(0.8, 1.2))
        t = jt + rng.randint(0, 600)
        while t < node_end:
            if rng.random() < _activity(hod(t)) + 0.15:
                # deferred: chutil is derived from the *actual* generated
                # airtime, so device telemetry is emitted in a second pass
                tel_pending.append((t, m))
            t += int(tel_iv * rng.uniform(0.8, 1.2))
        t = jt + P["nodeinfo_refresh"]
        while t < node_end:
            add(t, m["num"], BROADCAST, 4, _pl_nodeinfo(nr))
            t += int(P["nodeinfo_refresh"] * rng.uniform(0.8, 1.2))
        # background NodeInfo exchanges: nodes keep requesting identities they
        # don't know (churn means there is always someone unknown around)
        t = jt + rng.randint(60, P["nodeinfo_background_interval"])
        while t < node_end:
            if rng.random() < _activity(hod(t)) + 0.2:
                peer = rng.choice(meta)
                if peer["num"] != m["num"]:
                    add(t, m["num"], peer["num"], 4, _pl_nodeinfo(nr), want_response=True)
                    if rng.random() < 0.8:
                        add(
                            t + rng.randint(1, 6),
                            peer["num"],
                            m["num"],
                            4,
                            _pl_nodeinfo(by_num[peer["num"]]),
                        )
            t += int(P["nodeinfo_background_interval"] * rng.uniform(0.7, 1.3))
        # background reliable-delivery ACK hum (routing traffic tracks want_ack
        # usage — BM ran ~12% ROUTING)
        t = jt + rng.randint(0, P["ack_background_interval"])
        while t < node_end:
            if rng.random() < _activity(hod(t)):
                other = rng.choice(meta)
                if other["num"] != m["num"]:
                    add(t, m["num"], other["num"], 5, _pl_routing_ack(), hop=0)
            t += int(P["ack_background_interval"] * rng.uniform(0.7, 1.3))

    # -- environment + power telemetry: sensors, a few routers, plus the ~3.5%
    # of ordinary nodes that carry an attached sensor board --
    env_extra = [m for m in meta if rng.random() < P["env_sensor_fraction"]]
    env_nodes = list({m["num"]: m for m in sensors + routers[:3] + env_extra}.values())
    for m in env_nodes:
        # sensor persona: which fields this board reports, fixed per node
        persona = _weighted(rng, _ENV_PERSONAS)
        t = start_epoch + rng.randint(0, P["env_interval"])
        while t < end_epoch:
            add(t, m["num"], BROADCAST, 67, _pl_tel_env(rng, P["climate"], persona, hod(t), t))
            if rng.random() < 0.9:
                add(t + 5, m["num"], BROADCAST, 67, _pl_tel_power(rng, t))
            t += int(P["env_interval"] * rng.uniform(0.8, 1.2))

    # -- neighborinfo (off by default in real firmware: infra + a sliver) --
    nbr = routers + [m for m in meta if rng.random() < P["neighborinfo_fraction"]]
    for m in nbr:
        t = start_epoch + rng.randint(0, 7200)
        while t < end_epoch:
            others = [x for x in meta if x["num"] != m["num"]]
            k = min(len(others), rng.randint(2, 6))
            add(
                t,
                m["num"],
                BROADCAST,
                71,
                _pl_neighborinfo(rng, m["num"], rng.sample(others, k)),
                hop=4,
            )
            t += int(P["neighborinfo_interval"] * rng.uniform(0.85, 1.15))

    # -- traceroutes (request -> response pairs) + routing ACKs --
    # Real traceroutes are two packets: an in-flight request (empty
    # RouteDiscovery, want_response, request_id 0) and — usually — a response
    # from the destination whose decoded.request_id references the request.
    # Apps only surface *responses* (their traceroute logs gate on a nonzero
    # request_id), so a capture without pairs shows an empty traceroute log.
    # Child RNG: this block's draw count depends on route shapes, so isolating
    # it keeps later sections' draws (text chatter etc.) stable when it evolves.
    tr_rng = random.Random(rng.getrandbits(64))
    for _ in range(max(0, int(float(P.get("traceroute_pairs_per_hour", 12)) * days * 24))):
        t = tr_rng.randint(start_epoch, end_epoch - 1)
        if tr_rng.random() > _activity(hod(t)):
            continue
        na, nb = tr_rng.sample(meta, 2)
        # Relays along the na->nb line, evenly spaced and ordered by progress, so
        # the route traces a believable geographic path on the map instead of
        # zig-zagging through random nodes. `traceroute_hops` (min, max) caps the
        # relay count; sparse corridors naturally yield shorter routes.
        hop_min, hop_max = P["traceroute_hops"]
        want = tr_rng.randint(int(hop_min), int(hop_max))
        relays = _path_relays(tr_rng, na, nb, meta, want, routers, t)
        relay_nums = [r["num"] for r in relays]
        req_id = add(t, na["num"], nb["num"], 70, b"", hop=len(relay_nums) + 1, want_response=True)
        if tr_rng.random() < 0.75:  # most requests draw a response off-air
            add(
                t + tr_rng.randint(1, 8),
                nb["num"],
                na["num"],
                70,
                _pl_traceroute(tr_rng, relay_nums),
                hop=len(relay_nums) + 1,
                request_id=req_id,
            )
        if tr_rng.random() < 0.7:
            add(t + tr_rng.randint(1, 4), nb["num"], na["num"], 5, _pl_routing_ack(), hop=0)

    # -- text chatter: conversation bursts, not a uniform smear. A burst is a
    # few nodes trading messages ~45 s apart on one channel (real inter-arrival
    # is heavy-tailed: replies cluster within minutes, then silence). Scripted
    # spikes (keynote / emergency) multiply the hourly budget. --
    base = P["text_base_msgs_per_hour"] * (nodes / 150.0) * text_scale
    spikes = P.get("spikes") or []
    for hour in range(days * 24):
        t0 = start_epoch + hour * 3600
        mult = 1.0
        for sp in spikes:
            if sp["start_h"] <= hour < sp["start_h"] + sp["hours"]:
                mult *= sp.get("text_x", 1.0)
        budget = int(rng.gauss(base * _text_env(hod(t0)) * mult, base * 0.25))
        while budget > 0:
            ch = _weighted(rng, P["text_channel_weights"])
            if ch not in ch_index:
                ch = "LongFast"
            burst = min(budget, max(1, int(rng.lognormvariate(0.9, 0.8))))
            budget -= burst
            t = t0 + rng.randint(0, 3599)
            party = rng.sample(node_rows, min(len(node_rows), rng.randint(2, 4)))
            for _ in range(burst):
                sender = rng.choice(party)
                text = _pick_text(rng, ch, node_rows)
                dm = rng.random() < P["text_dm_fraction"]
                to = rng.choice(node_rows).num if dm else BROADCAST
                add(t, sender.num, to, 1, text.encode("utf-8"), ch=ch)
                if dm and rng.random() < P["ack_ratio"]:
                    add(t + rng.randint(1, 5), to, sender.num, 5, _pl_routing_ack(), ch=ch, hop=0)
                t += 2 + int(rng.expovariate(1 / 45.0))

    # -- waypoints (some with geofence fields for client enter/exit alert testing) --
    pois = [
        ("Coffee Truck", "☕ best brew at base camp", 9749, False),
        ("Registration", "Badge pickup + swag", 128221, False),
        ("Dish Dome", "Main stage / keynotes", 127963, True),  # geofenced
        ("Antenna Shootout", "Range contest 19:00", 128225, True),  # geofenced
        ("Afterparty", "🔥 fire pit + RF stories", 128293, False),
        ("Datil Dinner", "Bus loads here 18:30", 127858, False),
    ]
    for day in range(days):
        for name, desc, icon, geofenced in rng.sample(pois, min(len(pois), rng.randint(3, 6))):
            t = start_epoch + day * 86400 + rng.randint(7 * 3600, 20 * 3600)
            host = rng.choice(routers) if routers else rng.choice(meta)
            add(
                t,
                host["num"],
                BROADCAST,
                8,
                _pl_waypoint(rng, host, t, name, desc, icon, geofenced=geofenced),
                ch="MeshCon" if "MeshCon" in ch_index else "LongFast",
                hop=4,
            )

    # -- range test: a couple of nodes beacon sequence numbers (DEF CON had ~4%) --
    for m in rng.sample(meta, min(len(meta), 2)):
        seq = 0
        t = start_epoch + rng.randint(0, 600)
        while t < end_epoch:
            if rng.random() < _activity(hod(t)):
                seq += 1
                add(t, m["num"], BROADCAST, 66, f"seq {seq}".encode())
            t += int(rng.uniform(150, 420))

    # -- paxcounter + storeforward + admin --
    for m in sensors[:3] or routers[:2]:
        t = start_epoch + rng.randint(0, 1800)
        while t < end_epoch:
            add(t, m["num"], BROADCAST, 34, _pl_pax(rng), hop=2)
            t += int(1800 * rng.uniform(0.8, 1.2))
    for m in routers[:2]:
        t = start_epoch + rng.randint(0, 900)
        while t < end_epoch:
            add(t, m["num"], BROADCAST, 65, _pl_sf(), hop=2)
            t += int(900 * rng.uniform(0.85, 1.15))
    if routers:
        op = routers[0]
        for _ in range(max(1, days * 3)):
            t = rng.randint(start_epoch, end_epoch - 1)
            tgt = rng.choice(routers)
            if tgt["num"] != op["num"]:
                add(
                    t,
                    op["num"],
                    tgt["num"],
                    6,
                    _pl_admin(),
                    ch="Staff" if "Staff" in ch_index else "LongFast",
                )

    # -- beacons (MESH_BEACON_APP = 37): a fraction of infra nodes periodically
    # broadcast MeshBeacon packets so clients can exercise the "discover and
    # join a beaconed mesh" flow without real hardware. --
    beacon_iv = P.get("beacon_interval", 1800)
    beacon_frac = P.get("beacon_fraction", 0.4)
    beacon_nodes = [m for m in routers if rng.random() < beacon_frac]
    if not beacon_nodes and routers:  # always keep at least one beacon emitter
        beacon_nodes = [routers[0]]  # so MESH_BEACON_APP is never absent
    for m in beacon_nodes:
        t = start_epoch + rng.randint(0, beacon_iv)
        while t < end_epoch:
            add(
                t,
                m["num"],
                BROADCAST,
                MESH_BEACON_APP,
                _pl_beacon(rng, chans, beacon_presets),
                ch="LongFast",
                hop=3,
            )
            t += int(beacon_iv * rng.uniform(0.85, 1.15))

    # -- ATAK squad (opt-in, off by default): a team of nodes emitting TAK PLI +
    # GeoChat + status, for exercising an app's TAK plane (the Meshtastic app's
    # in-app TAK server bridges these to ATAK/iTAK over CoT). Legacy v1 rides
    # ATAK_PLUGIN (72); v2 wire rides ATAK_PLUGIN_V2 (78). No TAK traffic
    # appeared in the real captures, so this is a scenario knob, not fitted. --
    tak_cfg = P.get("tak") or {}
    tak_n = int(tak_cfg.get("team_nodes", 0))
    if tak_n > 0 and meta:
        team_val = _enum(atak_pb2.Team, tak_cfg.get("team", "Cyan"), 0)
        tak_ch = tak_cfg.get("channel", "LongFast")
        if tak_ch not in ch_index:
            tak_ch = chans[0]
        pli_iv = int(tak_cfg.get("pli_interval", 45))
        chat_iv = 3600.0 / max(float(tak_cfg.get("chat_per_hour", 2.0)), 0.01)
        v2_wire = tak_cfg.get("wire", "v1") == "v2"
        # Firmware >= 2.8 carries compressed TAKPacketV2 on ATAK_PLUGIN_V2 (78);
        # legacy uncompressed TAKPacket stays on ATAK_PLUGIN (72).
        tak_port = 78 if v2_wire else 72
        if v2_wire:
            from . import tak as _tak

            _tak._require()  # fail fast with an install hint if the extra is absent
        squad = rng.sample(meta, min(len(meta), tak_n))
        for i, m in enumerate(squad):
            role_name = "TeamLead" if i == 0 else "Medic" if i == 1 else "TeamMember"
            role_val = _enum(atak_pb2.MemberRole, role_name, 1)
            callsign = f"{rng.choice(_ADJ)}-{i + 1}"
            uid = f"MESH-{m['num']:08x}"
            node_end = min(end_epoch, m["leave_t"])
            t = m["join_t"] + rng.randint(0, pli_iv)
            while t < node_end:
                lat_i = m["lat_i"] + rng.randint(-4000, 4000)
                lon_i = m["lon_i"] + rng.randint(-4000, 4000)
                batt_lvl = _batt_level(m, t)
                if v2_wire:
                    pkt = _tak.build_pli(
                        callsign=callsign,
                        uid=uid,
                        team=team_val,
                        role=role_val,
                        lat_i=lat_i,
                        lon_i=lon_i,
                        altitude=rng.randint(2000, 2500),
                        speed=rng.randint(0, 8),
                        course=rng.randint(0, 359),
                        battery=min(100, batt_lvl),
                    )
                    pl = _tak.compress(pkt)
                else:
                    pl = _pl_tak_pli(rng, callsign, team_val, role_val, lat_i, lon_i, batt_lvl)
                add(t, m["num"], BROADCAST, tak_port, pl, ch=tak_ch)
                t += int(pli_iv * rng.uniform(0.8, 1.2))
            t = m["join_t"] + rng.randint(0, int(chat_iv))
            while t < node_end:
                if rng.random() < _activity(hod(t)) + 0.2:
                    batt_lvl = _batt_level(m, t)
                    if v2_wire:
                        pkt = _tak.build_chat(
                            callsign=callsign,
                            uid=uid,
                            team=team_val,
                            role=role_val,
                            battery=min(100, batt_lvl),
                            message=rng.choice(_TAK_CHAT),
                        )
                        pl = _tak.compress(pkt)
                    else:
                        pl = _pl_tak_chat(rng, callsign, team_val, role_val, batt_lvl)
                    add(t, m["num"], BROADCAST, tak_port, pl, ch=tak_ch)
                t += int(chat_iv * rng.uniform(0.7, 1.3))

    # -- device telemetry second pass: chutil tracks the actual per-hour
    # generated load (real chutil follows the diurnal traffic envelope) --
    hour_hist: dict[int, int] = {}
    for t, _raw, _ch in packets:
        hour_hist[(t - start_epoch) // 3600] = hour_hist.get((t - start_epoch) // 3600, 0) + 1
    peak_rate = max(hour_hist.values()) if hour_hist else 1
    for t, m in tel_pending:
        load = hour_hist.get((t - start_epoch) // 3600, 0) / peak_rate
        add(t, m["num"], BROADCAST, 67, _pl_tel_device(rng, m, t, load))

    _emit_encrypted(
        rng,
        P,
        packets,
        pid_counter,
        nodes=nodes,
        start_epoch=start_epoch,
        end_epoch=end_epoch,
        hod=hod,
    )

    packets.sort(key=lambda p: p[0])

    # -- observer stage: collapse the omniscient stream into a gateway view --
    obs_cfg = dict(P.get("observer") or {})
    if obs_cfg.pop("enabled", False):
        from .observer import ObserverParams, observe

        obs_cfg.setdefault("lat", P["venue"]["lat"])
        obs_cfg.setdefault("lon", P["venue"]["lon"])
        obs_cfg.setdefault("seed", seed)
        if "dup_weights" in obs_cfg:
            obs_cfg["dup_weights"] = tuple(tuple(x) for x in obs_cfg["dup_weights"])
        positions = {m["num"]: (m["lat_i"] / 1e7, m["lon_i"] / 1e7) for m in meta}
        packets = observe(packets, positions, ObserverParams(**obs_cfg))

    # -- BBS/bot plane (opt-in, off by default): emitted after the observer
    # stage — bots cluster within earshot of the gateway, and the scene (pong
    # storms, tapback threads, traceroute pairs) is app-facing content a stress
    # test needs intact, not RF-thinned. Child RNG for stream stability. --
    bot_rows, bot_packets = _emit_bots(
        random.Random(rng.getrandbits(64)),
        P,
        node_rows,
        ch_index,
        chans,
        start_epoch=start_epoch,
        end_epoch=end_epoch,
        pid_counter=pid_counter,
    )
    if bot_packets:
        node_rows = node_rows + bot_rows
        packets = sorted(packets + bot_packets, key=lambda p: p[0])

    # -- alerts: detection sensors and alert bells. Like the bot plane, after
    # the observer stage (an alert is app-facing content a client's alarm path
    # needs intact, not RF-thinned), and on a stream of its own, so a seeded
    # capture's other packets stay as they were. --
    alert_rng = random.Random(f"alerts-{seed}")
    alerts = _alerts(alert_rng, P, meta, sensors, start_epoch, end_epoch, hod)
    if alerts:
        heard = packets
        packets = []  # (add() appends to this; merged in below, the others' order kept)
        for t, frm, port, payload in sorted(alerts, key=lambda a: a[0]):
            hs = hop_starts.get(frm & 0xFFFFFFFF, 3)
            add(t, frm, BROADCAST, port, payload, hop=hs - _hops_taken(alert_rng, hs))
        packets = list(heapq.merge(heard, packets, key=lambda p: p[0]))

    favorite_fraction = float(P["favorite_fraction"])
    if favorite_fraction > 0:
        for nr in node_rows:
            nr.is_favorite = _is_favorite(nr.num, favorite_fraction)

    cap = Capture(
        nodes=node_rows,
        channels=chans,
        packets=packets,
        label=f"{P.get('label_prefix', 'meshcon')}-{nodes}n-{days}d",
    )
    return cap


def fit_profile(capture, *, base: dict | None = None) -> dict:
    """Derive a sim PROFILE from a real capture, to make synthetic output match.

    Returns a dict mergeable into :data:`PROFILE` / passable as ``generate(
    profile=...)``: hardware + role mixes and channels from the node DB, text
    rate + DM fraction, per-node POSITION/TELEMETRY intervals, hop_start
    distribution, encrypted fraction, and the channel-hash text weighting, all
    derived from observed traffic. Geo (venue/clusters/climate) is left to the
    base profile. Pass the result straight to
    ``sim.generate(profile=fit_profile(cap))`` to synthesize a comparable mesh.
    """
    import itertools
    import statistics
    from collections import Counter, defaultdict

    prof = dict(base or PROFILE)
    nodes = capture.nodes
    # hardware / role mixes from the real node DB
    hw = Counter(n.hw_model for n in nodes if n.hw_model)
    role = Counter((n.role or "CLIENT") for n in nodes)
    if hw:
        prof["hw_weights"] = hw.most_common()
    if role:
        prof["role_weights"] = role.most_common()
    if capture.channels:
        prof["channels"] = list(capture.channels)

    # walk packets once: portnum mix, hop starts, per-(node,portnum) times,
    # per-channel text volume, DM fraction, encrypted fraction
    times: dict[tuple[int, int], list[int]] = defaultdict(list)
    portnums: Counter = Counter()
    hop_starts: Counter = Counter()
    text_by_ch: Counter = Counter()
    text_n = text_dm = total = encrypted = 0
    for rxt, raw, ch in capture.packets:
        mp = mesh_pb2.MeshPacket()
        try:
            mp.ParseFromString(raw)
        except Exception:
            continue
        total += 1
        if mp.hop_start:
            hop_starts[mp.hop_start] += 1
        if mp.WhichOneof("payload_variant") != "decoded":
            encrypted += 1
            continue
        pn = mp.decoded.portnum
        portnums[pn] += 1
        if pn == 1:
            text_n += 1
            text_by_ch[ch] += 1
            if mp.to != BROADCAST:
                text_dm += 1
        if pn in (3, 67):
            times[(getattr(mp, "from"), pn)].append(rxt)

    span = capture.span
    hours = max((span[1] - span[0]) / 3600.0, 1e-6)
    n_nodes = max(len(nodes), 1)
    # text messages/hour normalised to the generator's 150-node baseline
    prof["text_base_msgs_per_hour"] = round(text_n / hours * (150.0 / n_nodes), 2)
    if text_n:
        prof["text_dm_fraction"] = round(text_dm / text_n, 3)
    if total:
        prof["encrypted_fraction"] = round(encrypted / total, 3)
    if hop_starts:
        prof["hop_start_weights"] = [(str(h), c) for h, c in hop_starts.most_common()]
    if text_by_ch:
        prof["text_channel_weights"] = [(ch, c) for ch, c in text_by_ch.most_common()]

    def _median_interval(portnum: int, default: int) -> int:
        deltas = []
        for (_node, pn), ts in times.items():
            if pn != portnum or len(ts) < 2:
                continue
            ts.sort()
            deltas += [b - a for a, b in itertools.pairwise(ts) if b > a]
        return int(statistics.median(deltas)) if deltas else default

    pos_iv = _median_interval(3, prof["pos_interval"]["default"])
    prof["pos_interval"] = {"mobile": max(pos_iv // 3, 30), "router": pos_iv * 2, "default": pos_iv}
    prof["telemetry_interval"] = _median_interval(67, prof["telemetry_interval"])
    prof["portnum_mix"] = dict(portnums.most_common())  # informational
    return prof


def _weighted_cluster(rng, pairs):
    total = sum(w for _, w in pairs)
    r = rng.uniform(0, total)
    upto = 0.0
    for c, w in pairs:
        upto += w
        if r <= upto:
            return c
    return pairs[-1][0]


_DETECTION_NAMES = ["Front door", "Gate", "Motion", "Tent", "Mailbox", "Back door", "Garage"]
ALERT_BELL_TEXT = "\U0001f514 Alert Bell Character! \a"


def _alerts(rng, P, meta, sensors, start_epoch, end_epoch, hod):
    """(t, from, portnum, payload) for detection-sensor triggers and state
    broadcasts, and alert-bell texts, over [start_epoch, end_epoch)."""
    out: list[tuple[int, int, int, bytes]] = []
    if not meta:
        return out
    count = int(P.get("detection_sensors", 0))
    pool = list(sensors) + [
        m for m in meta if m not in sensors and not m["role"].startswith("ROUTER")
    ]
    chosen = pool[:count]
    # One name per selected node. Past the fixed pool, reuse names with a numeric
    # suffix so a `detection_sensors` above seven still names every sensor instead
    # of silently dropping the extras when the two lists are zipped.
    order = list(_DETECTION_NAMES)
    rng.shuffle(order)
    names = [
        order[i % len(order)] + ("" if i < len(order) else f" {i // len(order) + 1}")
        for i in range(len(chosen))
    ]
    per_hour = float(P.get("detection_events_per_hour", 0.0))
    state_iv = int(P.get("detection_state_interval", 0))
    for m, name in zip(chosen, names, strict=True):
        # A node only transmits while it is on the mesh — clamp to its presence
        # window, as the periodic traffic loop does.
        win_start = max(start_epoch, m["join_t"])
        win_end = min(end_epoch, m["leave_t"])
        if win_start >= win_end:
            continue
        bell = rng.random() < float(P.get("detection_bell_fraction", 0.0))
        if per_hour > 0:
            t = win_start + int(rng.expovariate(per_hour / 3600))
            while t < win_end:
                # people trip sensors when they are about
                if rng.random() < max(0.15, _activity(hod(t))):
                    out.append(
                        (t, m["num"], 10, f"{name} detected".encode() + (b"\x07" if bell else b""))
                    )
                t += max(60, int(rng.expovariate(per_hour / 3600)))
        if state_iv > 0:
            t = win_start + rng.randint(0, state_iv)
            while t < win_end:
                out.append((t, m["num"], 10, f"{name} state: {rng.randint(0, 1)}".encode()))
                t += state_iv
    bells = float(P.get("alert_bells_per_day", 0.0))
    if bells > 0:
        t = start_epoch + int(rng.expovariate(bells / 86400))
        while t < end_epoch:
            online = [m for m in meta if m["join_t"] <= t < m["leave_t"]]
            if online:
                out.append((t, rng.choice(online)["num"], 1, ALERT_BELL_TEXT.encode("utf-8")))
            t += max(60, int(rng.expovariate(bells / 86400)))
    return out


def _pick_text(rng, ch, node_rows):
    # ~55% short one-liners (observed median ~18 chars), mostly themed lines,
    # plus a long tail of "wall of text" messages (real captures: p90 ~80,
    # max ~230-246 — chunked rants, pasted scripts). Long texts are composed
    # from the synthetic pools only.
    r = rng.random()
    pool = _CHATTER.get(ch, _CHATTER["LongFast"])
    if r < 0.55:
        return rng.choice(_SHORT)
    if r < 0.95:
        t = rng.choice(pool)
    else:
        t = " ".join(rng.choice(pool) for _ in range(rng.randint(2, 4)))
    if "{h}" in t:
        t = t.replace("{h}", rng.choice(node_rows).long_name)
    return t[:236]


# ── payload builders ─────────────────────────────────────────────────────────
# Value distributions below mirror the aggregate telemetry/position stats from
# the real Burning Man + DEF CON captures (battery mostly "plugged" 101, low
# air-util, a fat channel-utilisation tail, position precision clustering at
# 32/13/14/17 bits). Synthetic values only.
_PRECISION_WEIGHTS = [
    ("32", 34),
    ("13", 29),
    ("17", 3),
    ("0", 2),
    ("15", 2),
    ("14", 1),
    ("19", 1),
    ("12", 1),
]


# Env-sensor personas: which fields a given board reports, with weights fit to
# the observed field-presence ratios (BM: temperature 100%, lux 63%, humidity
# 36%, pressure 17%, gas/IAQ 3.4%). T=temp L=lux H=humidity P=pressure G=gas+IAQ.
_ENV_PERSONAS = [
    ("TL", 40),
    ("T", 20),
    ("TLH", 15),
    ("THP", 12),
    ("TLHP", 8),
    ("THPG", 4),
]


def _pl_position(rng, m, t):
    p = mesh_pb2.Position()
    p.latitude_i = m["lat_i"] + (rng.randint(-3000, 3000) if m["mobile"] else 0)
    p.longitude_i = m["lon_i"] + (rng.randint(-3000, 3000) if m["mobile"] else 0)
    p.altitude = rng.randint(2100, 2400)
    p.time = t
    p.sats_in_view = rng.randint(5, 11)
    p.precision_bits = int(_weighted(rng, _PRECISION_WEIGHTS))
    p.PDOP = rng.randint(90, 250)
    return p.SerializeToString()


def _pl_nodeinfo(nr: NodeRow):
    u = mesh_pb2.User()
    u.id = nr.node_id
    u.long_name = nr.long_name or nr.node_id
    u.short_name = nr.short_name or nr.node_id[-4:]
    u.hw_model = _enum(mesh_pb2.HardwareModel, nr.hw_model)
    u.role = _enum(config_pb2.Config.DeviceConfig.Role, nr.role)
    if nr.public_key:  # 2.8 nodes advertise their PKC public key in NodeInfo
        u.public_key = nr.public_key
    return u.SerializeToString()


def _batt_level(m, t) -> int:
    """Battery % for node ``m`` at time ``t``: 101 if plugged, else a linear
    discharge from its start level bottoming out at 0."""
    start, rate = m["batt"]
    if start >= 101:
        return 101
    hours = max(0.0, (t - m["join_t"]) / 3600.0)
    return max(0, int(start - rate * hours))


def _pl_tak_pli(rng, callsign, team_val, role_val, lat_i, lon_i, batt) -> bytes:
    """A TAKPacket (portnum 72) position/location-information report."""
    tp = atak_pb2.TAKPacket()
    tp.is_compressed = False
    tp.contact.callsign = callsign
    tp.contact.device_callsign = callsign
    tp.group.team = team_val
    tp.group.role = role_val
    tp.status.battery = min(100, batt)
    p = tp.pli
    p.latitude_i = lat_i
    p.longitude_i = lon_i
    p.altitude = rng.randint(2000, 2500)
    p.speed = rng.randint(0, 8)
    p.course = rng.randint(0, 359)
    return tp.SerializeToString()


_TAK_CHAT = [
    "moving to OP",
    "eyes on objective",
    "hold position",
    "copy all",
    "rally at CP1",
    "requesting sitrep",
    "green light",
    "RTB",
    "checkpoint clear",
    "need a medic",
]


def _pl_tak_chat(rng, callsign, team_val, role_val, batt) -> bytes:
    """A TAKPacket (portnum 72) GeoChat message to the team room."""
    tp = atak_pb2.TAKPacket()
    tp.is_compressed = False
    tp.contact.callsign = callsign
    tp.contact.device_callsign = callsign
    tp.group.team = team_val
    tp.group.role = role_val
    tp.status.battery = min(100, batt)
    tp.chat.message = rng.choice(_TAK_CHAT)
    tp.chat.to = "All Chat Rooms"
    return tp.SerializeToString()


def _pl_tel_device(rng, m, t, load):
    """Device metrics with per-node battery state and load-derived chutil.

    ``load`` is this hour's generated traffic normalised to the busiest hour,
    so channel utilisation tracks the actual diurnal envelope (BM observed
    p50 ~7, p90 ~23, max ~39). Battery follows the node's persona: plugged
    nodes report 101; discharging nodes drain linearly and bottom out at 0.
    """
    tm = telemetry_pb2.Telemetry()
    tm.time = t
    d = tm.device_metrics
    lvl = _batt_level(m, t)
    d.battery_level = lvl
    if lvl >= 101:
        d.voltage = 0.0 if rng.random() < 0.4 else round(rng.uniform(3.9, 4.25), 3)
    else:
        d.voltage = round(3.0 + 1.25 * lvl / 100.0 + rng.uniform(-0.05, 0.05), 3)
    gain = m.get("ch_gain", 0.5)
    d.channel_utilization = round(
        min(60.0, 0.8 + 36.0 * load**1.6 * gain * rng.uniform(0.8, 1.2)), 3
    )
    # air-util skews very low; occasional busy node
    d.air_util_tx = round(
        rng.uniform(0.0, 0.2) if rng.random() < 0.85 else rng.uniform(0.2, 6.0), 4
    )
    d.uptime_seconds = max(60, t - m["join_t"] + rng.randint(0, 900))
    return tm.SerializeToString()


def _pl_tel_env(rng, climate, persona, hod_f, t):
    """Environment metrics from the venue climate model + the node's persona.

    Temperature is a diurnal sinusoid (peak mid-afternoon), humidity is
    anti-correlated with temperature and occasionally NaN (real sensors emit
    NaN — clients must cope), lux follows solar elevation, pressure random-
    walks around the venue-altitude mode.
    """
    tm = telemetry_pb2.Telemetry()
    tm.time = t
    e = tm.environment_metrics
    temp = (
        climate["t_mean"]
        + climate["t_amp"] * math.cos(2.0 * math.pi * (hod_f - 15.0) / 24.0)
        + rng.gauss(0.0, 0.8)
    )
    e.temperature = round(temp, 2)
    if "H" in persona:
        if rng.random() < climate.get("nan_fraction", 0.0):
            e.relative_humidity = float("nan")
        else:
            hum = 75.0 - 1.8 * (temp - 10.0) + rng.gauss(0.0, 6.0)
            e.relative_humidity = round(min(96.0, max(4.0, hum)), 2)
    if "P" in persona:
        e.barometric_pressure = round(climate["pressure_hpa"] + rng.gauss(0.0, 2.5), 2)
    if "L" in persona:
        sun = math.sin(math.pi * (hod_f - 6.0) / 12.0) if 6.0 <= hod_f <= 18.0 else 0.0
        e.lux = round(max(0.0, sun) * rng.uniform(20000.0, 90000.0) + rng.uniform(0.0, 40.0), 2)
    if "G" in persona:
        e.gas_resistance = round(rng.uniform(10000.0, 200000.0), 1)
        e.iaq = rng.randint(10, 150)
    return tm.SerializeToString()


def _pl_tel_power(rng, t):
    tm = telemetry_pb2.Telemetry()
    tm.time = t
    p = tm.power_metrics
    p.ch1_voltage = round(rng.uniform(3.7, 4.2), 3)
    p.ch1_current = round(rng.uniform(20, 300), 2)
    return tm.SerializeToString()


def _pl_routing_ack():
    r = mesh_pb2.Routing()
    r.error_reason = mesh_pb2.Routing.Error.NONE
    return r.SerializeToString()


# Relay corridor half-width: a fraction of the endpoint distance, floored (degrees,
# ~2 km) so short hops across a dense cluster still find relays.
_RELAY_CORRIDOR_FRAC = 0.3
_RELAY_CORRIDOR_MIN_DEG = 0.02


def _path_relays(
    rng: random.Random,
    na: dict[str, Any],
    nb: dict[str, Any],
    meta: list[dict[str, Any]],
    want: int,
    routers: list[dict[str, Any]],
    t: int,
) -> list[dict[str, Any]]:
    """Relays along the na->nb line, evenly spaced and ordered by progress.

    Bins the source->destination segment into `want` slices and takes the best
    (nearest the line, routers preferred) node in each, so a traceroute advances
    geographically from source to destination instead of zig-zagging through
    random nodes. Only nodes on the mesh at time `t` and inside a corridor around
    the line qualify, so sparse corridors naturally yield fewer relays — a
    realistically shorter route. Positions come from each node's lat_i/lon_i;
    longitude is scaled by cos(lat) for a local planar approximation.
    """
    if want <= 0:
        return []
    endpoints = (na["num"], nb["num"])
    meta = [m for m in meta if m["join_t"] <= t < m["leave_t"]]  # online at t
    clat = math.cos(math.radians((na["lat_i"] + nb["lat_i"]) / 2e7)) or 1e-6
    ax, ay = na["lon_i"] / 1e7 * clat, na["lat_i"] / 1e7
    bx, by = nb["lon_i"] / 1e7 * clat, nb["lat_i"] / 1e7
    dx, dy = bx - ax, by - ay
    seg2 = dx * dx + dy * dy
    if seg2 <= 0:  # endpoints coincide — fall back to random non-endpoints
        pool = [m for m in meta if m["num"] not in endpoints]
        rng.shuffle(pool)
        return pool[:want]
    corridor = max(_RELAY_CORRIDOR_FRAC * math.sqrt(seg2), _RELAY_CORRIDOR_MIN_DEG)
    router_nums = {r["num"] for r in routers}
    best: dict[int, tuple[float, float, dict[str, Any]]] = {}
    for m in meta:
        if m["num"] in endpoints:
            continue
        mx, my = m["lon_i"] / 1e7 * clat, m["lat_i"] / 1e7
        u = ((mx - ax) * dx + (my - ay) * dy) / seg2
        if u <= 0.0 or u >= 1.0:  # only nodes that fall between the endpoints
            continue
        px, py = ax + u * dx, ay + u * dy
        d = math.hypot(mx - px, my - py)  # perpendicular distance from the line
        if d > corridor:  # a distant node would be the detour this avoids
            continue
        b = min(want - 1, int(u * want))  # which slice of the path this node sits in
        score = d - (0.02 if m["num"] in router_nums else 0.0)  # prefer routers near the line
        if b not in best or score < best[b][0]:
            best[b] = (score, u, m)
    return [c[2] for c in sorted(best.values(), key=lambda c: c[1])]


def _weak_snr(rng):
    """One SNR value (dB) from the low-skewed tier model — mostly weak/poor."""
    lo, hi = rng.choices(SNR_TIERS, weights=SNR_WEIGHTS)[0]
    return rng.uniform(lo, hi)


def _traceroute_snrs(rng, n):
    """`n` per-hop SNR values (dB×4 ints) for one RouteDiscovery direction.

    A believable per-link profile for the traceroute map, skewed toward
    low-quality links (most hops weak/poor, a minority strong for contrast) and
    trending weaker with distance. Spans +11 dB down to −20 dB. Called once per
    direction, so `towards`/`back` differ (asymmetric links).
    """
    snrs = []
    for i in range(n):
        db = _weak_snr(rng) - i * 0.8  # mild distance penalty: later hops weaker
        db = max(-20.0, min(11.0, db))
        snrs.append(round(db * 4.0))
    return snrs


def _pl_traceroute(rng, relays):
    """A RouteDiscovery *response* payload, firmware semantics.

    ``route``/``route_back`` list the intermediate relays only — requester and
    destination are implied by the enclosing packet's from/to (apps render the
    endpoints themselves, so including them draws a duplicated hop list). SNR
    lists carry one entry per *receiving* hop including the endpoint, so
    ``len == len(route) + 1``, encoded as SNR×4 ints.
    """
    rd = mesh_pb2.RouteDiscovery()
    for nn in relays:
        rd.route.append(nn & 0xFFFFFFFF)
    for v in _traceroute_snrs(rng, len(relays) + 1):
        rd.snr_towards.append(v)
    for nn in reversed(relays):
        rd.route_back.append(nn & 0xFFFFFFFF)
    for v in _traceroute_snrs(rng, len(relays) + 1):
        rd.snr_back.append(v)
    return rd.SerializeToString()


def _pl_neighborinfo(rng, num, neighbors):
    ni = mesh_pb2.NeighborInfo()
    ni.node_id = num
    ni.last_sent_by_id = num
    ni.node_broadcast_interval_secs = 14400
    for nb in neighbors:
        e = ni.neighbors.add()
        e.node_id = nb["num"]
        e.snr = round(_weak_snr(rng), 1)  # low-skewed: most neighbor links are weak/poor
    return ni.SerializeToString()


def _pl_waypoint(rng, m, t, name, desc, icon, *, geofenced: bool = False):
    from .build import append_fields

    w = mesh_pb2.Waypoint()
    w.id = rng.randint(1, 0x7FFFFFFF)
    w.latitude_i = m["lat_i"] + rng.randint(-2000, 2000)
    w.longitude_i = m["lon_i"] + rng.randint(-2000, 2000)
    w.expire = t + rng.randint(3600, 86400)
    w.name = name
    w.description = desc
    w.icon = icon
    base = w.SerializeToString()
    if geofenced:
        radius = rng.randint(50, 500)
        base += append_fields({9: radius, 11: True, 12: True})
    return base


def _pl_pax(rng):
    px = paxcount_pb2.Paxcount()
    px.wifi = rng.randint(5, 250)
    px.ble = rng.randint(5, 400)
    px.uptime = rng.randint(60, 200000)
    return px.SerializeToString()


# Synthetic beacon messages for MESH_BEACON_APP packets — short, conference-
# flavoured texts that a beaconing node would broadcast to advertise its mesh.
_BEACON_MESSAGES = [
    "MeshCon mesh — join us!",
    "VLA mesh active — connect on LongFast",
    "Mesh beacon — conference channel available",
    "Open mesh at base camp",
    "Join the MeshCon network",
]


def _pl_beacon(rng: random.Random, chans: list[str], presets: list[str]) -> bytes:
    """A synthetic MeshBeacon payload (MESH_BEACON_APP = 37)."""
    msg = rng.choice(_BEACON_MESSAGES)
    # Optionally advertise one of the conference channels
    offer_name = rng.choice(chans) if rng.random() < 0.6 else ""
    offer_psk = b"\x01" if offer_name == "LongFast" else b""
    return beacon_payload(
        msg,
        offer_channel_name=offer_name,
        offer_channel_psk=offer_psk,
        offer_region="US",
        offer_preset=rng.choice(presets),
    )


def _pl_sf():
    sf = storeforward_pb2.StoreAndForward()
    sf.rr = storeforward_pb2.StoreAndForward.RequestResponse.ROUTER_HEARTBEAT
    sf.heartbeat.period = 900
    sf.heartbeat.secondary = 0
    return sf.SerializeToString()


def _pl_admin():
    a = admin_pb2.AdminMessage()
    a.get_device_metadata_request = True
    return a.SerializeToString()
