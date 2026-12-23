# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Result shapes tools advertise as their MCP `outputSchema`.

Clients validate a tool's result against this schema, so a field's type must hold for every value
the tool can return. A `total=False` shape leaves every key optional; the others require the keys
every return path carries and mark the rest `NotRequired`. Unlisted keys are allowed, and a field
whose type varies stays `Any`. Claude Code does not show the model an outputSchema, so each tool's
description also names its result fields.
"""

from __future__ import annotations

import sys
from typing import Annotated, Any, Literal, NotRequired

from pydantic import Field

# pydantic builds the output schemas from these, and before Python 3.12 it accepts only the
# typing_extensions TypedDict.
if sys.version_info >= (3, 12):
    from typing import TypedDict
else:
    from typing_extensions import TypedDict


class DeviceEntry(TypedDict, total=False):
    port: str
    vid: str | None
    pid: str | None
    description: str | None
    manufacturer: str | None
    product: str | None
    serial_number: str | None
    likely_meshtastic: bool
    blacklisted: bool


class DeviceInfo(TypedDict, total=False):
    port: str | None
    my_node_num: int | None
    long_name: str | None
    short_name: str | None
    firmware_version: str | None
    hw_model: Any
    region: str | None
    num_nodes: int
    primary_channel: str | None
    modem_preset: str | None
    channel_num: int | None
    display: Any


class NodeUser(TypedDict, total=False):
    long_name: str | None
    short_name: str | None
    hw_model: Any
    role: Any


class NodePosition(TypedDict, total=False):
    latitude: float | None
    longitude: float | None
    altitude: float | None
    time: int | None


class NodeEntry(TypedDict, total=False):
    node_num: int | None
    user: NodeUser
    position: NodePosition | None
    snr: float | None
    rssi: float | None
    last_heard: int | None
    battery_level: float | None
    is_favorite: bool


class QueryWindow(TypedDict, total=False):
    start: Any
    end: Any


class LogsWindow(TypedDict, total=False):
    lines: list[dict[str, Any]]
    total_matched: int
    dropped: int
    window: QueryWindow


class PacketsWindow(TypedDict, total=False):
    packets: list[dict[str, Any]]
    total_matched: int
    dropped: int
    window: QueryWindow


class EventsWindow(TypedDict, total=False):
    events: list[dict[str, Any]]
    total_matched: int
    dropped: int
    window: QueryWindow


class DoctorReport(TypedDict, total=False):
    platform: Any
    capabilities: Any
    ok: bool
    checks: list[dict[str, Any]]
    missing: list[str]
    degraded: list[str]
    fix_commands: list[str]


# ---------- device writes ---------------------------------------------------


class SetOwnerResult(TypedDict):
    """`set_owner` result."""

    ok: bool
    long_name: str
    short_name: Annotated[str | None, Field(description="null when the call passed none")]


class SetConfigResult(TypedDict):
    """`set_config` result."""

    ok: bool
    path: str
    section: str
    parent: Annotated[str, Field(description="`localConfig` or `moduleConfig`")]
    old_value: Annotated[Any, Field(description="enum fields by name")]
    new_value: Annotated[Any, Field(description="enum fields by name")]


class SetChannelUrlResult(TypedDict):
    """`set_channel_url` result."""

    ok: bool
    channels_imported: Annotated[int, Field(description="channels not DISABLED after the import")]


class SendTextResult(TypedDict):
    """`send_text` result; the `tx_*` keys come only with `wait_for_tx=True`."""

    ok: bool
    packet_id: int | None
    destination: Annotated[str | int, Field(description="`^all` for a broadcast")]
    tx_confirmed: NotRequired[
        Annotated[
            bool | None,
            Field(
                description=(
                    "true: TX seen; false: logs flowed and showed no TX; null: not observable, "
                    "usually because firmware logs are not captured, which is not a failure"
                )
            ),
        ]
    ]
    tx_latency_s: NotRequired[float | None]
    tx_unconfirmed_reason: NotRequired[
        Annotated[str, Field(description="why `tx_confirmed` is false or null")]
    ]


class RebootResult(TypedDict):
    """`reboot` result."""

    ok: bool
    rebooting_in_s: int


class ShutdownResult(TypedDict):
    """`shutdown` result."""

    ok: bool
    shutting_down_in_s: int


class FactoryResetResult(TypedDict):
    """`factory_reset` result."""

    ok: bool
    full: Annotated[bool, Field(description="identity and keys wiped too")]


class SendInputEventResult(TypedDict):
    """`send_input_event` result."""

    ok: bool
    event_code: Annotated[int, Field(description="the numeric code a name resolved to")]
    kb_char: int


# ---------- config snapshots ------------------------------------------------


class ConfigSnapshotResult(TypedDict):
    """`config_snapshot` result."""

    ok: bool
    name: str
    path: str
    local_sections: list[str]
    module_sections: list[str]


ConfigChange = TypedDict("ConfigChange", {"from": Any, "to": Any})

ConfigDiffResult = TypedDict(
    "ConfigDiffResult",
    {
        "from": Annotated[str, Field(description="`name_a`")],
        "to": Annotated[str, Field(description="`name_b`, or `live` for the device")],
        "changed": Annotated[
            dict[str, ConfigChange], Field(description="dot-path to `{from, to}`")
        ],
        "added": Annotated[dict[str, Any], Field(description="dot-path to value")],
        "removed": Annotated[dict[str, Any], Field(description="dot-path to value")],
        "identical": bool,
    },
)
ConfigDiffResult.__doc__ = "`config_diff` result, keyed by dot-path (`localConfig.lora.region`)."


# ---------- screen, flash, serial -------------------------------------------


class CaptureDisplayResult(TypedDict):
    """`capture_display` result."""

    path: str
    bytes: Annotated[int, Field(description="PNG size")]
    width: Annotated[int, Field(description="PNG width, after `scale`")]
    height: Annotated[int, Field(description="PNG height, after `scale`")]
    panel_width: int
    panel_height: int
    scale: int
    format: Literal["RGB565", "MONO_VLSB"]
    frames: int
    rects: int
    colorized: bool
    blank: Annotated[
        bool, Field(description="a single color; almost always the panel had timed out")
    ]
    screen_on_secs: Annotated[int | None, Field(description="the panel's blank timeout")]
    panel_class: Annotated[str | None, Field(description="from the handshake, e.g. `EINK`")]


class FlashStartResult(TypedDict):
    """`flash_start` result; poll `flash_poll` with `job_id`."""

    job_id: str
    status: Literal["running"]
    log_path: str


class SerialCloseResult(TypedDict):
    """`serial_close` result."""

    ok: Annotated[bool, Field(description="false when `session_id` is unknown")]
    reason: NotRequired[str]


# ---------- PA bench (ImmersionRC RF Power Meter v2) ------------------------


class PaMeterStatus(TypedDict):
    """`pa_meter_status` result: a reading, `detail` when no meter is attached, or `error`."""

    present: bool
    detail: NotRequired[str]
    error: NotRequired[Annotated[str, Field(description="the attached meter did not answer")]]
    port: NotRequired[str]
    version: NotRequired[str]
    stored_freq_mhz: NotRequired[int]
    current_avg_dbm: NotRequired[float]
    current_peak_dbm: NotRequired[float]


class PaMeasureResult(TypedDict):
    """`pa_measure` result, corrected for `attenuator_db`."""

    band: str
    requested_center_mhz: float
    meter_cal_mhz: Annotated[int, Field(description="the calibration point the band snapped to")]
    kind: Literal["peak", "average"]
    attenuator_db: float
    samples: int
    min_dbm: float
    mean_dbm: float
    max_dbm: float


class PaSweepStep(TypedDict):
    """One configured power; the measured fields are null for a silent step."""

    configured_dbm: int
    measured_avg_dbm: float | None
    measured_peak_dbm: float | None
    delta_db: float | None
    active_samples: int
    total_samples: int
    rf_observed: bool


class PaCurve(TypedDict):
    """The gain-curve analysis over the measured steps."""

    points: int
    saturation_dbm: Annotated[
        int | None, Field(description="first step where gain per configured dB falls below 0.5")
    ]
    max_measured_dbm: float | None
    max_measured_at_configured_dbm: NotRequired[int]
    offset_at_min_db: float | None
    monotonic: bool
    note: NotRequired[Annotated[str, Field(description="set when under 2 steps were measured")]]


class PaSweepResult(TypedDict):
    """`pa_sweep` result."""

    band: str
    region: str | int
    requested_center_mhz: float
    meter_cal_mhz: int
    attenuator_db: float
    tx_linger_s: Annotated[float, Field(description="the per-burst linger used")]
    floor_dbm: float
    floor_margin_db: float
    table: list[PaSweepStep]
    curve: PaCurve
    silent_steps_dbm: Annotated[
        list[int], Field(description="a dead PA or a late TX; rerun spaced out")
    ]
    config_restored: bool
    restore_errors: list[str]
    caveat: str


# ---------- BLE sniffer -----------------------------------------------------


class BleSnifferDongle(TypedDict):
    port: str
    vid: int
    pid: int
    serial_number: str | None


class BleActiveCapture(TypedDict):
    job_id: str
    port: str | None
    pcap_path: str | None


class BleSniffStatus(TypedDict):
    """`ble_sniff_status` result."""

    ready: bool
    sniffers: list[BleSnifferDongle]
    sniffer_bin: str | None
    missing: list[str]
    hint: Annotated[str | None, Field(description="how to get what is missing")]
    capture_dir: str
    transmit_supported: Annotated[bool, Field(description="always false")]
    active_captures: list[BleActiveCapture]


# ---------- MeshMap ---------------------------------------------------------


class MeshmapStats(TypedDict):
    n: int
    mean: float
    median: float
    min: float
    max: float


class MeshmapSnrCluster(TypedDict):
    count: int
    mean: float
    min: float
    max: float


class MeshmapCandidate(TypedDict):
    nodenum: int
    node_id: str
    role: Annotated[int | None, Field(description="Config.DeviceConfig.Role")]
    role_name: str | None
    traceroute_evidence: Annotated[
        int, Field(description="traceroute copies this node relayed to us, by full nodenum")
    ]
    direct_evidence: Annotated[int, Field(description="frames we heard from it with 0 hops used")]
    hops_away: Annotated[int | None, Field(description="from the nodedb table; null unknown")]
    heard_rf: Annotated[bool | None, Field(description="nodedb: heard over radio; null without")]


_RESOLUTION_METHOD = Literal[
    "traceroute",
    "direct_sender",
    "nodedb_direct",
    "sole_candidate",
    "snr_anchor",
    "snr_split_by_elimination",
    "traceroute_copy",
    "snr_nearest",
    "ambiguous",
    "no_candidate",
]


class MeshmapSplitNode(TypedDict):
    cluster: Annotated[int, Field(description="index into snr_clusters")]
    nodenum: int
    node_id: str
    evidence: Annotated[
        Literal["traceroute_copy", "direct_snr", "elimination"],
        Field(
            description="traceroute_copy: traceroute copies it sent us; direct_snr: its direct"
            " frames; elimination: the other candidate's SNR matched the other cluster"
        ),
    ]
    evidence_snr: Annotated[
        float | None, Field(description="dB: how we hear this node ourselves; null by elimination")
    ]
    copies: Annotated[int, Field(description="copies in its cluster")]
    snr: Annotated[dict[str, float], Field(description="its cluster's mean, min and max, dB")]


class MeshmapOwnSnr(TypedDict):
    nodenum: int
    node_id: str
    evidence: Annotated[
        Literal["traceroute_copy", "direct_snr"],
        Field(description="traceroute copies it sent us, else its direct frames"),
    ]
    evidence_snr: Annotated[float, Field(description="dB: how we hear this node ourselves")]


_ANCHOR = Annotated[
    MeshmapOwnSnr | None,
    Field(
        description="the candidate whose own SNR is within 3 dB of the main cluster's mean (of"
        " every copy when unclustered): it sent that cluster; null when none"
    ),
]
_NEAREST = Annotated[
    list[MeshmapOwnSnr] | None,
    Field(
        description="each candidate's own SNR when at least two have one and all lie at least"
        " 10 dB apart: a copy outside the anchored cluster goes to the nearest within 3 dB"
    ),
]

_SPLIT = Annotated[
    str | None,
    Field(
        description="how two SNR clusters were given to two nodes (traceroute_copy,"
        " direct_snr, elimination, joined by +); null when not split"
    ),
]
_LAST_HEARD_NODEDB = Annotated[
    int | None,
    Field(description="epoch ms from the nodedb table; null without a row or never stamped"),
]


class MeshmapRepeatExample(TypedDict):
    sender: int
    sender_id: str
    packet_id: int
    packet_id_hex: str
    snr: Annotated[
        list[float | None], Field(description="dB, each copy via the byte, oldest first")
    ]
    hop_limit: list[int]
    dt_ms: Annotated[int, Field(description="last copy behind the first")]


class MeshmapRepeat(TypedDict):
    packets: Annotated[int, Field(description="packets this byte relayed more than once")]
    examples: list[MeshmapRepeatExample]


_REPEAT = Annotated[
    MeshmapRepeat | None,
    Field(
        description="the byte relayed one packet twice: two nodes share it (proof, not who);"
        " null when never seen"
    ),
]
_PROVEN = Annotated[bool, Field(description="repeat_in_packet is set: a collision for certain")]


class MeshmapRelayRef(TypedDict):
    relay_byte: int
    resolved: Annotated[int | None, Field(description="the node behind the byte; null unresolved")]
    resolved_id: str | None
    method: _RESOLUTION_METHOD
    our_byte: Annotated[
        bool, Field(description="equals our own node's low byte: another node sharing it")
    ]


class MeshmapSession(TypedDict):
    started_at: Annotated[int, Field(description="epoch s: daemon start or radio change")]
    our_nodenum: int
    our_node_id: str
    firmware: str
    region: int
    region_name: str | None
    modem_preset: Annotated[int | None, Field(description="null with custom modem settings")]
    modem_preset_name: str | None
    frequency_mhz: float | None
    bandwidth_khz: float
    spread_factor: int
    coding_rate: Annotated[int, Field(description="the x in 4/x")]
    preamble_symbols: int


class _MeshmapHeader(TypedDict):
    db: str
    schema_version: int
    since: Annotated[str | int | None, Field(description="as given")]
    until: Annotated[str | int | None, Field(description="as given")]
    window_start_ms: Annotated[int | None, Field(description="epoch ms, inclusive; null open")]
    window_end_ms: Annotated[int | None, Field(description="epoch ms, inclusive; null open")]
    window_start_iso: str | None
    window_end_iso: str | None
    notes: list[str]


class _MeshmapWindow(_MeshmapHeader):
    total: int
    truncated: bool


class MeshmapSummary(TypedDict):
    """`meshmap_summary` result."""

    db: str
    schema_version: int
    sessions: list[MeshmapSession]
    our_nodenums: list[int]
    first_rx_ms: int | None
    last_rx_ms: int | None
    first_rx_iso: str | None
    last_rx_iso: str | None
    span_hours: float | None
    tables: Annotated[dict[str, int], Field(description="row count per table")]
    frames_by_decoded: Annotated[
        dict[str, int], Field(description="no_channel / decoded / decode_failed")
    ]
    senders: Annotated[int, Field(description="distinct senders other than our node")]
    self_frames: Annotated[
        int | None, Field(description="our own echoes; null without a session row")
    ]
    notes: list[str]


class MeshmapPosition(TypedDict):
    source: Annotated[
        Literal["position", "nodedb"],
        Field(description="its newest position packet in the window, else NodeDB's stored one"),
    ]
    latitude: Annotated[float | None, Field(description="degrees; null when withheld")]
    longitude: Annotated[float | None, Field(description="degrees; null when withheld")]
    altitude: Annotated[
        int | None, Field(description="m MSL; NodeDB's reads 1 where the sender sent 0")
    ]
    withheld: NotRequired[
        Annotated[
            bool,
            Field(
                description="our own position in topology without precise_distances: the"
                " coordinates are null so they cannot locate the rounded distances"
            ),
        ]
    ]
    precision_bits: Annotated[int | None, Field(description="null or 32: full precision")]
    uncertainty_m: Annotated[
        float,
        Field(
            description="how far the true position can be: half the diagonal of the"
            " 2^(32-p) x 1e-7 degree cell the firmware truncates to; 0 at full precision"
        ),
    ]
    location_source: int | None
    location_source_name: Annotated[
        str | None, Field(description="LOC_MANUAL, LOC_INTERNAL, LOC_EXTERNAL; null unset")
    ]
    ground_speed: Annotated[int | None, Field(description="m/s; position packets only")]
    rx_time_ms: Annotated[int | None, Field(description="when we heard it; null from NodeDB")]
    fix_time_ms: Annotated[int | None, Field(description="the sender's own fix time")]
    clock_ahead: Annotated[
        bool,
        Field(
            description="fix_time_ms is more than 10 min after rx_time_ms (NodeDB: after the"
            " snapshot's updated_at): the sender's clock is ahead"
        ),
    ]
    age_s: Annotated[
        float | None,
        Field(
            description="seconds before the window's end, from rx_time_ms; NodeDB's from"
            " fix_time_ms, or from the snapshot's updated_at when clock_ahead"
        ),
    ]


_VIA_MQTT_COPIES = Annotated[
    int,
    Field(
        description="of these, LoRa copies carrying via_mqtt: downlinked from MQTT by a gateway"
        " and put on air; last-hop RF facts, not facts about the origin"
    ),
]


_MQTT_GATEWAYS = Annotated[
    list[str],
    Field(
        description="entry points its via-MQTT packets came through (see meshmap_mqtt gateways),"
        " most packets first; empty if none"
    ),
]


_MQTT_ENTRY_NOTE = Literal[
    "the gateway",
    "the gateway, or upstream of it",
    "no hops used: a gateway that doesn't decrement, or non-standard firmware",
]


_DISTANCE = Annotated[
    float | None,
    Field(description="m, great-circle between the two positions; null without both"),
]
_DISTANCE_UNCERTAINTY = Annotated[
    float | None, Field(description="m, the two positions' uncertainty_m added")
]
_DISTANCE_NOTE = Annotated[
    Literal["same or adjacent precision cell"] | None,
    Field(
        description="set when distance_uncertainty_m >= distance_m: the two are only known to"
        " be within the uncertainty of each other"
    ),
]


class MeshmapDirect(TypedDict):
    count: int
    snr: MeshmapStats | None
    rssi: MeshmapStats | None


class MeshmapNode(TypedDict):
    nodenum: int
    node_id: str
    role: int | None
    role_name: str | None
    hw_model: int | None
    hw_model_name: str | None
    long_name: Annotated[str | None, Field(description="from the nodedb table")]
    short_name: str | None
    nodedb_last_heard_ms: _LAST_HEARD_NODEDB
    first_heard_ms: int
    last_heard_ms: int
    frames_originated: Annotated[
        int, Field(description="frames it sent, every copy heard, via-MQTT copies left out")
    ]
    via_mqtt_frames: Annotated[
        int,
        Field(description="LoRa copies of its packets that came via MQTT (a gateway downlink)"),
    ]
    mqtt_only: Annotated[
        bool,
        Field(
            description="heard only via MQTT: no LoRa frame of its own without via_mqtt, nothing"
            " it transmitted to us, and NodeDB never heard it over RF"
        ),
    ]
    mqtt_gateways: _MQTT_GATEWAYS
    direct: Annotated[MeshmapDirect, Field(description="frames heard with no hops taken")]
    decode_failures: int
    packets: Annotated[int, Field(description="distinct packets it sent")]
    undecoded_packets: Annotated[int, Field(description="packets no copy of which decoded")]
    all_undecoded: Annotated[
        bool, Field(description="no packet decoded: a channel or key we lack, not a weak link")
    ]
    hop_starts: Annotated[list[int | None], Field(description="null: a pre-2.3 sender")]
    pre_2_3: bool
    neighbour: Annotated[
        bool,
        Field(
            description="we decoded a frame it transmitted: its own with no hops used, or a"
            " relayed copy attributed to it"
        ),
    ]
    transmitted: Annotated[
        dict[str, int],
        Field(
            description="frames it transmitted to us by how we know: direct, or the relay-byte"
            " method that named it (traceroute_copy, snr_anchor, ...); outliers left out"
        ),
    ]
    relayed_copies: Annotated[
        int,
        Field(description="copies it relayed to us, a via-MQTT gateway's rebroadcasts included"),
    ]
    via_mqtt_copies: _VIA_MQTT_COPIES
    origin_hops: Annotated[
        list[int],
        Field(description="hops its own packets took to reach us (0: heard direct); empty if none"),
    ]
    position: Annotated[MeshmapPosition | None, Field(description="latest known; null if none")]


class MeshmapNodes(_MeshmapWindow):
    """`meshmap_nodes` result."""

    nodes: list[MeshmapNode]


class MeshmapLink(TypedDict):
    evidence: Literal["direct", "relay", "traceroute"]
    src: Annotated[int | None, Field(description="null when a relay byte is unresolved")]
    src_id: str | None
    src_self: bool
    dst: Annotated[int | None, Field(description="null when our node is unknown (no session row)")]
    dst_id: str | None
    dst_self: bool
    relay_byte: NotRequired[int]
    method: NotRequired[_RESOLUTION_METHOD]
    candidates: NotRequired[list[MeshmapCandidate]]
    possible_collision: NotRequired[bool]
    collision_proven: NotRequired[_PROVEN]
    repeat_in_packet: NotRequired[_REPEAT]
    snr_clusters: NotRequired[list[MeshmapSnrCluster] | None]
    anchor: NotRequired[_ANCHOR]
    nearest_evidence: NotRequired[_NEAREST]
    split: NotRequired[_SPLIT]
    split_nodes: NotRequired[list[MeshmapSplitNode] | None]
    our_byte: NotRequired[bool]
    samples: int
    via_mqtt_copies: _VIA_MQTT_COPIES
    snr: Annotated[MeshmapStats | None, Field(description="dB, measured by dst")]
    first_seen_ms: int
    last_seen_ms: int


class MeshmapLinks(_MeshmapWindow):
    """`meshmap_links` result."""

    links: list[MeshmapLink]


class MeshmapRelay(TypedDict):
    relay_byte: int
    resolved: int | None
    resolved_id: str | None
    method: _RESOLUTION_METHOD
    candidates: list[MeshmapCandidate]
    possible_collision: Annotated[
        bool,
        Field(
            description="two SNR clusters, two candidates with direct/traceroute evidence, or"
            " repeat_in_packet"
        ),
    ]
    collision_proven: _PROVEN
    repeat_in_packet: _REPEAT
    snr_clusters: list[MeshmapSnrCluster] | None
    main_cluster: Annotated[int | None, Field(description="index of the larger SNR cluster")]
    anchor: _ANCHOR
    nearest_evidence: _NEAREST
    split: _SPLIT
    split_nodes: list[MeshmapSplitNode] | None
    outlier_copies: Annotated[
        int, Field(description="copies outside the main cluster when the byte could not be split")
    ]
    our_byte: bool
    copies: int
    first_copies: Annotated[int, Field(description="the first copy of a packet we heard")]
    sole_copies: Annotated[int, Field(description="the only copy of a packet we heard")]
    redundant_copies: Annotated[int, Field(description="copies of a packet we already had")]
    redundant_after_strong: Annotated[
        int, Field(description="redundant copies after one at 0 dB SNR or better")
    ]
    self_echoes: Annotated[int, Field(description="copies of our own packets")]
    via_mqtt_copies: _VIA_MQTT_COPIES
    corrupt_copies: Annotated[
        int,
        Field(description="CRC-failed relayed copies via this byte that a good copy matched"),
    ]
    redundant_fraction: float | None
    median_delay_ms: Annotated[
        float | None, Field(description="redundant copies, behind the first")
    ]
    snr: MeshmapStats | None
    hop_limit_left: dict[str, int]
    airtime_ms: Annotated[
        float | None,
        Field(description="rx_frame.airtime_ms, else computed from the session; null unknown"),
    ]
    redundant_airtime_ms: float | None
    via_mqtt_airtime_ms: Annotated[
        float | None, Field(description="the part of airtime_ms spent on via-MQTT copies")
    ]
    traceroutes_appended: Annotated[
        int, Field(description="relayed traceroute copies whose route holds a node with this byte")
    ]
    traceroutes_appended_by: Annotated[
        list[str], Field(description="the nodes with this byte that traceroute routes named")
    ]
    traceroutes_not_appended: Annotated[
        int, Field(description="relayed traceroute copies whose route ends in an unknown hop")
    ]
    route_append: Annotated[
        Literal["appends", "never", "mixed"] | None,
        Field(
            description="whether this relay adds itself to traceroutes it forwards; never hints"
            " at older firmware or no channel key; null with no traceroute copies to judge"
        ),
    ]


class MeshmapRelays(_MeshmapWindow):
    """`meshmap_relays` result."""

    airtime_available: bool
    unknown_relay_copies: Annotated[int, Field(description="relayed copies with relay byte 0")]
    corrupt_copies_unlisted: Annotated[
        int, Field(description="matched CRC-failed copies via bytes with no good relayed copy")
    ]
    relays: list[MeshmapRelay]


class MeshmapHop(TypedDict):
    nodenum: int | None
    node_id: str | None
    snr_db: Annotated[float | None, Field(description="measured by this hop's node")]
    unknown: Annotated[bool, Field(description="a relay that did not add itself")]
    self: bool
    source: Annotated[
        Literal["route", "rx_frame"],
        Field(
            description="route: recorded in the traceroute; rx_frame: our node as the last hop"
            " of a reply addressed to us, snr_db the SNR we heard that copy at"
        ),
    ]
    relay_byte: NotRequired[
        Annotated[
            int,
            Field(
                description="on an unknown hop left by the relay that sent us the copy: that"
                " relay's byte"
            ),
        ]
    ]


class MeshmapRoute(TypedDict):
    origin: int
    origin_id: str
    origin_self: bool
    hops: list[MeshmapHop]


class MeshmapTraceroute(TypedDict):
    rx_time_ms: int
    sender: int
    sender_id: str
    sender_self: bool
    destination: int
    destination_id: str
    destination_self: bool
    packet_id: int
    request_id: int
    is_reply: bool
    relay_byte: Annotated[int | None, Field(description="the relay that sent us this copy")]
    relay_appended: Annotated[
        bool | None,
        Field(
            description="that relay added itself to the route the copy travels; null direct,"
            " or the route cannot tell"
        ),
    ]
    towards: MeshmapRoute | None
    back: MeshmapRoute | None
    unknown_hops: int


class MeshmapTrip(TypedDict):
    origin: Annotated[int, Field(description="the requester")]
    origin_id: str
    origin_self: bool
    destination: Annotated[int, Field(description="the node traced")]
    destination_id: str
    destination_self: bool
    request_id: Annotated[int, Field(description="the request's packet id")]
    answered: Annotated[bool, Field(description="a reply copy was heard")]
    copies: Annotated[int, Field(description="copies heard: request_copies + reply_copies")]
    request_copies: int
    reply_copies: int
    first_ms: int
    last_ms: int
    forward: Annotated[
        list[MeshmapHop] | None,
        Field(
            description="origin -> destination, the fullest seen (a reply's, else a request"
            " copy's); each hop's snr_db was measured by that hop; null when none recorded"
        ),
    ]
    back: Annotated[
        list[MeshmapHop] | None,
        Field(
            description="destination -> origin, from the replies; ends with our node"
            " (source rx_frame) when we are the origin and heard a reply; null when none recorded"
        ),
    ]
    partial: Annotated[
        bool,
        Field(
            description="forward came from a request copy only: it ends at the last relay we"
            " overheard, not at the destination"
        ),
    ]
    unknown_hops: Annotated[int, Field(description="unknown hops in forward and back")]


class MeshmapTraceroutes(_MeshmapWindow):
    """`meshmap_traceroutes` result."""

    unknown_only: bool
    trips: list[MeshmapTrip]
    copies_total: NotRequired[Annotated[int, Field(description="with per_copy")]]
    copies: NotRequired[
        Annotated[list[MeshmapTraceroute], Field(description="with per_copy: each copy heard")]
    ]


class MeshmapNeighbourEvidence(TypedDict):
    own_packets: Annotated[
        int, Field(description="its own packets heard over LoRa in the window, not via MQTT")
    ]
    own_packets_direct: Annotated[
        int, Field(description="of those, heard directly: no hops used, relay byte its own")
    ]
    relayed_copies: Annotated[int, Field(description="copies of others' packets it relayed to us")]
    traceroute_copies: Annotated[
        int,
        Field(description="traceroute copies in the window whose route ends with it: it sent them"),
    ]
    relay_byte: int
    shares_relay_byte_with: Annotated[
        list[str], Field(description="other known nodes with the same low byte")
    ]
    relay_byte_method: Annotated[
        _RESOLUTION_METHOD, Field(description="detail: how copies with the relay byte were named")
    ]
    relay_byte_resolved_id: Annotated[
        str | None, Field(description="detail: the node the relay byte resolved to")
    ]
    relay_byte_split: Annotated[
        str | None,
        Field(description="detail: the evidence that split the byte's copies between two nodes"),
    ]


class MeshmapGraphNode(TypedDict):
    id: Annotated[
        str, Field(description="!xxxxxxxx, relay:0xNN (unresolved) or self (our node unknown)")
    ]
    nodenum: int | None
    node_id: str | None
    kind: Annotated[
        Literal["self", "neighbour", "ambiguous_neighbour", "origin", "mqtt_only", "route_only"],
        Field(
            description="mqtt_only: heard only through an MQTT gateway, drawn behind it;"
            " route_only: known only from traceroute routes we overheard"
        ),
    ]
    self: bool
    role: int | None
    role_name: str | None
    hw_model: int | None
    hw_model_name: str | None
    long_name: str | None
    short_name: str | None
    nodedb_last_heard_ms: _LAST_HEARD_NODEDB
    frames_originated: Annotated[int, Field(description="frames it sent in the window")]
    pre_2_3: bool
    origin_hops: Annotated[
        list[int],
        Field(description="hops its own packets took to reach us (0: heard direct); empty if none"),
    ]
    position: Annotated[MeshmapPosition | None, Field(description="latest known; null if none")]
    mqtt_gateways: _MQTT_GATEWAYS
    relay_byte: NotRequired[int]
    method: NotRequired[_RESOLUTION_METHOD]
    candidates: NotRequired[list[str]]
    neighbour_evidence: NotRequired[
        Annotated[
            MeshmapNeighbourEvidence,
            Field(description="neighbour and ambiguous_neighbour only: why, as counts"),
        ]
    ]


class MeshmapLinkEnds(TypedDict):
    source: Literal["position", "nodedb"] | None
    target: Literal["position", "nodedb"] | None


class MeshmapGraphLink(TypedDict):
    source: str
    target: str
    kind: Annotated[
        Literal["neighbour", "path", "mqtt", "observed"],
        Field(
            description="mqtt: an mqtt_only origin to the gateway entry point it came through;"
            " observed: the target heard the source in a traceroute we overheard, neither ours"
        ),
    ]
    frames: NotRequired[
        Annotated[
            int,
            Field(description="frames heard from this neighbour: its own direct ones plus relays"),
        ]
    ]
    direct_frames: NotRequired[int]
    relayed_frames: NotRequired[int]
    self_echoes: NotRequired[int]
    via_mqtt_copies: NotRequired[_VIA_MQTT_COPIES]
    outlier_frames: NotRequired[
        Annotated[int, Field(description="relayed frames outside the main SNR cluster")]
    ]
    possible_collision: NotRequired[bool]
    collision_proven: NotRequired[_PROVEN]
    relay_byte: NotRequired[int]
    candidates: NotRequired[list[str]]
    repeat_in_packet: NotRequired[_REPEAT]
    snr_clusters: NotRequired[list[MeshmapSnrCluster] | None]
    split: NotRequired[_SPLIT]
    snr: NotRequired[
        Annotated[
            MeshmapStats | None,
            Field(
                description="neighbour: inbound at our radio, main SNR cluster only when not"
                " split; observed: as the target measured it in the routes, null if unknown"
            ),
        ]
    ]
    reverse_snr: NotRequired[
        Annotated[
            MeshmapStats | None,
            Field(description="observed: the opposite direction's snr, null when not observed"),
        ]
    ]
    first_seen_ms: NotRequired[int]
    last_seen_ms: NotRequired[int]
    outbound_snr: NotRequired[
        Annotated[MeshmapStats | None, Field(description="how the neighbour heard us")]
    ]
    count: NotRequired[
        Annotated[
            int,
            Field(description="path, mqtt: packets; observed: measurements, one per trip way"),
        ]
    ]
    gateway: NotRequired[
        Annotated[
            bool,
            Field(
                description="mqtt: some packet entered at the target with one hop used, so it"
                " is the gateway; false: the gateway, or upstream of it"
            ),
        ]
    ]
    note: NotRequired[Annotated[_MQTT_ENTRY_NOTE, Field(description="mqtt: the target's note")]]
    hops_used: NotRequired[list[int]]
    distance_m: _DISTANCE
    distance_uncertainty_m: _DISTANCE_UNCERTAINTY
    distance_note: _DISTANCE_NOTE
    position_source: Annotated[
        MeshmapLinkEnds, Field(description="where each end's position came from; null: none")
    ]


_PRECISE_DISTANCES = Annotated[
    bool,
    Field(
        description="false: distances from us rounded to 0.5 km or mi, uncertainty at least"
        " that (fspl from those); true: full precision"
    ),
]


class MeshmapTopology(_MeshmapHeader):
    """`meshmap_topology` result."""

    node_counts: dict[str, int]
    precise_distances: _PRECISE_DISTANCES
    nodes: list[MeshmapGraphNode]
    links: list[MeshmapGraphLink]


class MeshmapDirectDelivery(TypedDict):
    origin_packets: Annotated[int, Field(description="packets it originated, heard by any path")]
    direct_packets: Annotated[int, Field(description="of those, heard directly from it")]
    ratio: Annotated[
        float,
        Field(description="direct_packets / origin_packets: a lower bound on the link's delivery"),
    ]


class MeshmapOurEnds(TypedDict):
    ours: Literal["position", "nodedb"] | None
    theirs: Literal["position", "nodedb"] | None


class MeshmapCodingRate(TypedDict):
    cr: Annotated[int, Field(description="the x of coding rate 4/x, 5-8")]
    frames: int


class MeshmapLinkQualityEntry(TypedDict):
    id: Annotated[str, Field(description="!xxxxxxxx, or relay:0xNN for an unresolved byte")]
    nodenum: int | None
    node_id: str | None
    kind: Literal["neighbour", "ambiguous_neighbour"]
    role: int | None
    role_name: str | None
    hw_model: int | None
    hw_model_name: str | None
    long_name: str | None
    short_name: str | None
    nodedb_last_heard_ms: _LAST_HEARD_NODEDB
    relay_byte: int
    outbound_only: Annotated[
        bool,
        Field(description="heard us in traceroutes but sent nothing we heard: inbound fields null"),
    ]
    frames: Annotated[int, Field(description="copies it transmitted: its own direct ones + relays")]
    direct_frames: int
    relayed_frames: int
    self_echoes: int
    via_mqtt_copies: _VIA_MQTT_COPIES
    outlier_frames: Annotated[int, Field(description="outside the main SNR cluster; left out")]
    possible_collision: bool
    collision_proven: bool
    snr: Annotated[MeshmapStats | None, Field(description="dB at our radio, outliers left out")]
    snr_stddev: float | None
    rssi: Annotated[MeshmapStats | None, Field(description="dBm at our radio")]
    saturated: Annotated[
        bool, Field(description="median SNR above saturation_db: SNR stops tracking strength")
    ]
    rank_by: Literal["rssi", "snr"]
    margin_db: Annotated[
        float | None, Field(description="median SNR above floor_db; a lower bound if saturated")
    ]
    below_nominal_floor: Annotated[
        int | None,
        Field(description="copies below nominal_floor_db; null without a session or frames"),
    ]
    direct_delivery: Annotated[
        MeshmapDirectDelivery | None, Field(description="null unless it sent packets of its own")
    ]
    neighbour_evidence: Annotated[
        MeshmapNeighbourEvidence, Field(description="why it is a neighbour, as counts")
    ]
    coding_rates: Annotated[
        list[MeshmapCodingRate],
        Field(
            description="the LoRa coding rates (4/cr) its frames' headers carried, outliers left"
            " out; empty when rx_frame.cr is unknown"
        ),
    ]
    outbound_snr: Annotated[
        MeshmapStats | None, Field(description="dB: how it heard us, from traceroutes")
    ]
    asymmetry_db: Annotated[
        float | None,
        Field(
            description="dB: median inbound SNR (snr) minus median outbound SNR (outbound_snr);"
            " positive means we hear it better than it hears us"
        ),
    ]
    origin_hops: Annotated[
        list[int],
        Field(description="hops its own packets took to reach us (0: heard direct); empty if none"),
    ]
    position: Annotated[MeshmapPosition | None, Field(description="its latest; null if none")]
    distance_m: _DISTANCE
    distance_uncertainty_m: _DISTANCE_UNCERTAINTY
    distance_note: _DISTANCE_NOTE
    position_source: Annotated[
        MeshmapOurEnds,
        Field(description="ours is our NodeDB row; theirs the latest position, else NodeDB"),
    ]
    frequency_mhz: Annotated[float | None, Field(description="the session's, for fspl_db")]
    fspl_db: Annotated[
        float | None,
        Field(
            description="free-space path loss over distance_m at frequency_mhz, only when"
            " distance_uncertainty_m < distance_m / 2; compare with transmit power + antenna"
            " gains - rssi_median, which this does not assume"
        ),
    ]
    fspl_db_range: Annotated[
        list[float] | None,
        Field(
            description="[at max(distance_m - distance_uncertainty_m, 1 m), at distance_m +"
            " distance_uncertainty_m] in place of fspl_db when the uncertainty is at least half"
            " the distance but under it"
        ),
    ]
    fspl_note: Annotated[
        Literal["distance within its uncertainty"] | None,
        Field(
            description="set, with fspl_db and fspl_db_range null, when distance_uncertainty_m"
            " >= distance_m: no path loss can be given"
        ),
    ]
    rssi_median: Annotated[float | None, Field(description="dBm, median RSSI of its frames")]


class MeshmapLinkQuality(_MeshmapWindow):
    """`meshmap_link_quality` result."""

    spread_factor: Annotated[int | None, Field(description="from the newest session row")]
    nominal_floor_db: Annotated[float | None, Field(description="datasheet floor for the SF")]
    observed_floor_db: Annotated[float | None, Field(description="lowest SNR heard in the window")]
    floor_db: float | None
    floor_source: Annotated[
        Literal["observed", "nominal"] | None,
        Field(description="observed when below the nominal floor, else nominal"),
    ]
    saturation_db: float
    precise_distances: _PRECISE_DISTANCES
    links: list[MeshmapLinkQualityEntry]


class MeshmapNoiseBucket(TypedDict):
    start_ms: int
    start_iso: str
    noise_dbm: MeshmapStats


class MeshmapNoiseFloor(_MeshmapHeader):
    """`meshmap_noise_floor` result."""

    snr_below: float
    bucket_s: int
    copies: Annotated[int, Field(description="weak copies used")]
    via_mqtt_copies: _VIA_MQTT_COPIES
    strong_copies: Annotated[int, Field(description="copies at or above snr_below, left out")]
    noise_dbm: Annotated[MeshmapStats | None, Field(description="rssi - snr; null without copies")]
    buckets: list[MeshmapNoiseBucket]


class MeshmapMobilityBucket(TypedDict):
    start_ms: int
    start_iso: str
    n: Annotated[int, Field(description="frames it transmitted in the bucket")]
    median: Annotated[float, Field(description="dB (SNR) or dBm (RSSI), per `metric`")]
    counted: Annotated[bool, Field(description="enough frames (min_frames_per_bucket) to count")]


class MeshmapHopsUsed(TypedDict):
    packets: Annotated[int, Field(description="packets it originated that we heard over LoRa")]
    values: Annotated[list[int], Field(description="the fewest hops each packet took, distinct")]
    variance: Annotated[float | None, Field(description="of the fewest hops per packet")]
    fewest_per_bucket: Annotated[
        list[int],
        Field(
            description="the fewest hops in each bucket holding at least min_frames_per_bucket"
            " of its packets"
        ),
    ]


class MeshmapRelayVia(TypedDict):
    via: Annotated[
        str, Field(description="`direct`, the relay's !xxxxxxxx, or relay:0xNN when unresolved")
    ]
    copies: int


class MeshmapHeardUs(TypedDict):
    rx_time_ms: int
    snr_db: float


class MeshmapMobilityThresholds(TypedDict):
    min_frames_per_bucket: int
    min_buckets: int
    stationary_spread_db: Annotated[float, Field(description="drift_db up to this: stationary")]
    mobile_spread_db: Annotated[float, Field(description="drift_db above this: mobile")]
    uncertain_band_db: Annotated[
        list[float],
        Field(description="[low, high]: drift_db above low, up to high, is medium confidence"),
    ]
    thin_below_buckets: Annotated[
        int, Field(description="fewer counted buckets than this: low confidence")
    ]
    trend_min_buckets: Annotated[
        int, Field(description="counted buckets a consistent trend needs to make drifting")
    ]
    trend_min_db: Annotated[float, Field(description="trend_change_db a consistent trend needs")]
    trend_min_r2: Annotated[float, Field(description="trend_r2 a consistent trend needs")]
    saturation_db: float
    silent_after_s: int
    fixed_roles: list[str]
    position_slack_m: Annotated[
        float, Field(description="added to two fixes' uncertainties before calling it movement")
    ]
    flat_min_buckets: Annotated[int, Field(description="counted buckets a flat signal needs")]
    flat_max_r2: Annotated[float, Field(description="trend_r2 below this: flat, with the rest")]
    flat_max_db: Annotated[float, Field(description="drift_db up to this: flat, with the rest")]
    speed_min_fixes: Annotated[
        int, Field(description="fixes reporting a ground speed that a sustained speed needs")
    ]
    speed_sustained_m_s: Annotated[
        float, Field(description="median ground speed above this, over those fixes: sustained")
    ]
    coarse_precision_bits: Annotated[
        int, Field(description="precision_bits up to this: a cell of hundreds of m or more")
    ]
    propagation_min_r: Annotated[
        float, Field(description="Pearson r with a declared-fixed node's medians: moves with it")
    ]
    propagation_min_shared_buckets: Annotated[
        int, Field(description="counted buckets both need for moves_with")
    ]


class MeshmapMobilityPosition(TypedDict):
    fixes: Annotated[int, Field(description="position packets in the window")]
    latest: Annotated[MeshmapPosition, Field(description="its newest fix, else NodeDB's")]
    moved_m: Annotated[
        float | None, Field(description="m between the two fixes furthest beyond allowed_m")
    ]
    allowed_m: Annotated[
        float | None,
        Field(description="m: those fixes' uncertainty_m added, plus position_slack_m"),
    ]
    max_ground_speed: Annotated[int | None, Field(description="m/s over its fixes")]
    median_ground_speed: Annotated[
        float | None, Field(description="m/s over its fixes that report a ground speed")
    ]
    speed_fixes: Annotated[int, Field(description="its fixes that report a ground speed")]


class MeshmapMovesWith(TypedDict):
    id: str
    r: Annotated[float, Field(description="Pearson r of the shared counted bucket medians")]
    shared_buckets: int


class MeshmapDeclared(TypedDict):
    note: Annotated[str | None, Field(description="the file's free-text note")]
    source: Annotated[
        Literal["file", "parameter", "file+parameter"], Field(description="where it was declared")
    ]


class MeshmapMobilityNode(TypedDict):
    id: str
    nodenum: int
    node_id: str
    role: int | None
    role_name: str | None
    hw_model: int | None
    hw_model_name: str | None
    long_name: str | None
    short_name: str | None
    nodedb_last_heard_ms: _LAST_HEARD_NODEDB
    role_hint: Annotated[
        Literal["fixed"] | None, Field(description="fixed for ROUTER, ROUTER_LATE, CLIENT_BASE")
    ]
    verdict: Annotated[
        Literal[
            "stationary", "signal varying", "drifting", "mobile", "unknown", "fixed (declared)"
        ],
        Field(
            description="signal_verdict as positions overrule it (see basis); drifting and"
            " mobile need a position, a hop change or a sustained ground speed behind them: a"
            " signal change alone is signal varying"
        ),
    ]
    signal_confidence: Annotated[
        Literal["high", "medium", "low"] | None,
        Field(
            description="of signal_verdict: low under thin_below_buckets counted buckets;"
            " medium with drift_db inside uncertain_band_db or on a change of hops alone; else"
            " high; null when unknown"
        ),
    ]
    caveat: Annotated[str | None, Field(description="why the verdict may be wrong")]
    evidence: list[str]
    metric: Annotated[
        Literal["snr", "rssi"], Field(description="rssi when saturated and RSSI was recorded")
    ]
    saturated: Annotated[bool, Field(description="median SNR above saturation_db")]
    frames: Annotated[int, Field(description="frames it transmitted: its own direct + relays")]
    via_mqtt_copies: _VIA_MQTT_COPIES
    first_ms: int
    last_ms: int
    covered_h: Annotated[float, Field(description="hours from its first to its last frame")]
    silent_h: Annotated[
        float | None, Field(description="hours from its last frame to the window's last")
    ]
    buckets: list[MeshmapMobilityBucket]
    spread_db: Annotated[
        float | None, Field(description="max - min of counted bucket medians; null if under 2")
    ]
    trend_db_per_h: Annotated[
        float | None, Field(description="least-squares slope of the counted bucket medians")
    ]
    trend_change_db: Annotated[
        float | None,
        Field(description="|slope| x hours from the first counted bucket to the last"),
    ]
    trend_r2: Annotated[
        float | None,
        Field(description="R² of the linear fit to the counted bucket medians; 0 when flat"),
    ]
    drift_db: Annotated[
        float | None,
        Field(description="the larger of spread_db and trend_change_db; the verdict's input"),
    ]
    signal_flat: Annotated[
        bool,
        Field(
            description="flat_min_buckets counted buckets, trend_r2 under flat_max_r2 and"
            " drift_db at most flat_max_db: outweighs reported ground speeds"
        ),
    ]
    hops_used: MeshmapHopsUsed
    relays: Annotated[
        list[MeshmapRelayVia], Field(description="how its own packets' copies reached us")
    ]
    heard_us_after: Annotated[
        MeshmapHeardUs | None,
        Field(description="the latest traceroute hop where it heard us, if after its last frame"),
    ]
    signal_verdict: Annotated[
        Literal["stationary", "drifting", "mobile", "unknown"],
        Field(
            description="the verdict from SNR / RSSI and hops alone: drift_db <="
            " stationary_spread_db stationary; above mobile_spread_db mobile; between, a"
            " consistent trend (trend_min_*), or the fewest hops changed: drifting; fewer than"
            " min_buckets counted buckets: unknown"
        ),
    ]
    basis: Annotated[
        Literal[
            "position",
            "speed",
            "location_source",
            "signal",
            "signal+speed",
            "signal+hops",
            "signal+speed+hops",
            "declared",
        ],
        Field(
            description="what decided `verdict`: position (fixes apart, or agreeing fixes finer"
            " than coarse_precision_bits); speed (a sustained ground speed); location_source"
            " (LOC_MANUAL); signal (speeds set aside as jitter or not sustained included);"
            " signal+speed (a sustained ground speed backs a mobile signal); +hops: a change in"
            " the fewest hops backs a drifting or mobile signal"
        ),
    ]
    confidence: Annotated[
        Literal["high", "medium", "low"] | None,
        Field(
            description="of verdict: by signal alone (basis signal), signal_confidence at"
            " most medium; +hops: signal_confidence; signal+speed: at most medium; fixes apart:"
            " high; a sustained ground speed: medium (low on a low or unknown signal); fixes"
            " that agree: high, medium when the signal disagrees; LOC_MANUAL: medium (low on a"
            " low signal)"
        ),
    ]
    position: Annotated[
        MeshmapMobilityPosition | None, Field(description="null with no known position")
    ]
    declared_fixed: Annotated[
        MeshmapDeclared | None, Field(description="the operator declared it fixed; else null")
    ]
    moves_with: Annotated[
        list[MeshmapMovesWith],
        Field(
            description="declared-fixed nodes whose bucket medians it rises and falls with"
            " (propagation_min_r over propagation_min_shared_buckets), strongest first"
        ),
    ]


class MeshmapKnownFixed(MeshmapDeclared):
    id: str
    nodenum: int
    heard: Annotated[bool, Field(description="among the nodes judged in this window")]


class MeshmapMobility(_MeshmapWindow):
    """`meshmap_mobility` result."""

    bucket_s: int
    thresholds: MeshmapMobilityThresholds
    known_file: Annotated[str, Field(description="meshmap-known.json beside the database")]
    known_file_found: bool
    known_fixed: Annotated[
        list[MeshmapKnownFixed], Field(description="known_fixed merged with known_file")
    ]
    nodes: list[MeshmapMobilityNode]


class MeshmapCorruptCandidate(TypedDict):
    sender: int
    sender_id: str
    packet_id: int
    packet_id_hex: str
    error_bits: Annotated[int, Field(description="bits that differ from its closest good copy")]
    compared_bits: Annotated[int, Field(description="all but hop_limit, next_hop, relay_node")]


class MeshmapCorruptBlock(TypedDict):
    block: Annotated[int, Field(description="LoRa interleaver block; 0 holds the LoRa header")]
    start_ms: Annotated[float, Field(description="from the start of the frame's preamble")]
    end_ms: float
    error_bits: int


class MeshmapCollider(TypedDict):
    kind: Literal["frame", "corrupt"]
    rx_time_ms: int
    start_ms: Annotated[int, Field(description="epoch ms: rx_time_ms minus its airtime")]
    offset_ms: Annotated[float, Field(description="start minus the first error")]
    overlaps: Annotated[bool, Field(description="on air during the errored blocks")]
    sender: int | None
    sender_id: str | None
    packet_id: int | None
    packet_id_hex: str | None
    relay_byte: int | None
    verified: Annotated[
        bool, Field(description="identity from a good frame or a match; else as read")
    ]
    same_packet: bool
    snr: float | None


class MeshmapCorruptChecks(TypedDict):
    from_in_nodedb: Annotated[bool | None, Field(description="null: no header to read")]
    hops: Annotated[bool | None, Field(description="hop_limit <= hop_start <= 7")]
    channel_hash_seen: Annotated[bool | None, Field(description="in a good rx_frame row")]
    size: Annotated[bool, Field(description="at least the 16-byte header")]


# `from` is a Python keyword, so the header as read uses the functional form.
MeshmapHeaderAsRead = TypedDict(
    "MeshmapHeaderAsRead",
    {
        "to": int,
        "to_id": str,
        "from": int,
        "from_id": str,
        "packet_id": int,
        "packet_id_hex": str,
        "hop_start": int,
        "hop_limit": int,
        "want_ack": bool,
        "via_mqtt": bool,
        "channel_hash": int,
        "next_hop_byte": int,
        "relay_byte": int,
    },
)


class MeshmapRelayCandidateSnr(TypedDict):
    id: str
    own_snr_db: Annotated[float, Field(description="its median SNR over its own frames")]


class MeshmapCorruptFrame(TypedDict):
    tier: Literal["matched", "unverified"]
    rx_time_ms: int
    rx_time_iso: str
    size: Annotated[int, Field(description="the whole frame, header included")]
    snr: float | None
    rssi: int | None
    radio_error: Annotated[int, Field(description="RadioLib state code")]
    header_valid: Annotated[
        bool | None,
        Field(
            description="the LoRa PHY header's CRC passed, so `size` can be trusted; it says"
            " nothing about the 16-byte mesh header, which is payload to the PHY and as"
            " untrusted as the rest; false: PHY header error; null unknown"
        ),
    ]
    runner_up: Annotated[
        MeshmapCorruptCandidate | None, Field(description="the next packet's closest copy")
    ]
    # matched
    sender: NotRequired[int]
    sender_id: NotRequired[str]
    packet_id: NotRequired[int]
    packet_id_hex: NotRequired[str]
    compared_bits: NotRequired[int]
    error_bits: NotRequired[int]
    header_error_bits: NotRequired[int]
    payload_error_bits: NotRequired[int]
    error_bit_offsets: NotRequired[
        Annotated[list[int], Field(description="byte * 8 + bit, bit 0 least significant")]
    ]
    error_byte_offsets: NotRequired[list[int]]
    hop_start: NotRequired[Annotated[int | None, Field(description="from the good copy")]]
    hop_limit: NotRequired[Annotated[int, Field(description="as read")]]
    hop_limit_suspect: NotRequired[
        Annotated[bool, Field(description="its block holds errors: it may be wrong")]
    ]
    relay_byte: NotRequired[Annotated[int, Field(description="as read")]]
    relay_byte_suspect: NotRequired[
        Annotated[bool, Field(description="its block holds errors: it may be wrong")]
    ]
    relay_byte_seen: NotRequired[
        Annotated[bool, Field(description="a good copy of the packet carried this relay byte")]
    ]
    near_miss: NotRequired[
        Annotated[bool, Field(description="a relay's copy no good copy shows: else missed")]
    ]
    airtime_ms: NotRequired[float | None]
    airtime_source: NotRequired[Literal["recorded", "computed"] | None]
    frame_start_ms: NotRequired[
        Annotated[int | None, Field(description="epoch ms: rx_time_ms minus the airtime")]
    ]
    blocks: NotRequired[list[MeshmapCorruptBlock]]
    first_error_ms: NotRequired[Annotated[int | None, Field(description="epoch ms")]]
    first_error_iso: NotRequired[str | None]
    pattern: NotRequired[
        Annotated[
            Literal["burst", "scattered", "mixed", "clean"] | None,
            Field(description="null without the session's modem settings"),
        ]
    ]
    collider: NotRequired[
        Annotated[
            Literal["same_packet", "other", "unheard", "n/a"] | None,
            Field(
                description="burst or mixed errors only; n/a for scattered (noise-like) errors;"
                " null without errors or timing"
            ),
        ]
    ]
    colliders: NotRequired[list[MeshmapCollider]]
    # unverified
    reason: NotRequired[Literal["no_candidate", "too_far", "ambiguous"]]
    candidates: NotRequired[Annotated[int, Field(description="packets of its length nearby")]]
    best: NotRequired[MeshmapCorruptCandidate | None]
    relay_resolved_id: Annotated[
        str | None,
        Field(description="the node the relay byte as read resolves to (whole-byte rules)"),
    ]
    relay_own_snr_db: Annotated[
        float | None,
        Field(description="that node's median SNR over frames it transmitted in the window"),
    ]
    relay_candidate_snrs: Annotated[
        list[MeshmapRelayCandidateSnr],
        Field(
            description="every node on the relay byte with an own SNR, relay_resolved_id first:"
            " its median over frames attributed to it (a split byte's clusters apart)"
        ),
    ]
    relay_snr_implausible: Annotated[
        bool | None,
        Field(
            description="the frame's snr is at least 10 dB from every relay_candidate_snrs"
            " entry: the byte is wrong, or something stronger overlapped; attribution is"
            " unchanged. Null without the frame's snr or any candidate's"
        ),
    ]
    relay_snr_note: Annotated[
        str | None,
        Field(
            description="when relay_resolved_id does not fit but another node on the byte"
            ' does: "fits <id>, the other node on 0x<byte>"'
        ),
    ]
    best_error_fraction: NotRequired[
        Annotated[
            float | None,
            Field(description="best's error_bits / compared_bits; too_far when above the max"),
        ]
    ]
    max_error_fraction: NotRequired[Annotated[float, Field(description="the match threshold")]]
    runner_up_ratio: NotRequired[
        Annotated[
            float | None,
            Field(
                description="runner_up's error bits / best's; ambiguous when under runner_up_factor"
            ),
        ]
    ]
    runner_up_factor: NotRequired[
        Annotated[int, Field(description="how many times as far the runner-up must be")]
    ]
    maybe: NotRequired[
        Annotated[
            MeshmapHeaderAsRead | None,
            Field(description="the header as read, unconfirmed; null under 16 bytes"),
        ]
    ]
    checks: NotRequired[MeshmapCorruptChecks]
    plausible: NotRequired[Annotated[bool, Field(description="every check passed")]]


class MeshmapCorruptBucket(TypedDict):
    start_ms: int
    start_iso: str
    corrupt: Annotated[int, Field(description="rx_corrupt rows, every tier")]
    good: Annotated[int, Field(description="rx_frame rows heard over LoRa")]
    corrupt_ratio: Annotated[float, Field(description="corrupt / (corrupt + good)")]


class MeshmapFeiStats(TypedDict):
    n: int
    mean: float
    median: float
    min: float
    max: float
    stdev: Annotated[float | None, Field(description="null for one value")]


class MeshmapFeiByCr(TypedDict):
    cr: Annotated[int, Field(description="the x of coding rate 4/x")]
    frames: int
    fei_hz: MeshmapFeiStats | None


class MeshmapFeiTransmitter(TypedDict):
    kind: Annotated[
        Literal["direct", "relay_byte"],
        Field(description="direct: copies heard from their sender; relay_byte: relayed copies"),
    ]
    nodenum: Annotated[int | None, Field(description="the sender, for kind direct")]
    node_id: str | None
    relay_byte: Annotated[int | None, Field(description="for kind relay_byte")]
    resolved: Annotated[int | None, Field(description="the node the transmitter resolves to")]
    resolved_id: str | None
    method: str | None
    frames: Annotated[int, Field(description="good LoRa copies with fei_hz")]
    fei_hz: MeshmapFeiStats | None
    offset_from_common_hz: Annotated[
        float | None, Field(description="its median minus common_offset_hz")
    ]
    by_cr: list[MeshmapFeiByCr]
    corrupt_frames: Annotated[
        int, Field(description="CRC-failed frames a good copy matched to this transmitter")
    ]
    corrupt_fei_hz: MeshmapFeiStats | None
    corrupt_minus_good_median_hz: float | None


class MeshmapFei(_MeshmapWindow):
    """`meshmap_fei` result."""

    min_frames: int
    frames: Annotated[int, Field(description="LoRa copies in the window")]
    frames_with_fei: int
    corrupt: Annotated[int, Field(description="CRC-failed frames in the window")]
    corrupt_with_fei: int
    common_offset_hz: Annotated[
        float | None,
        Field(description="median of the transmitters' medians: mostly this radio's own offset"),
    ]
    corrupt_unattributed: Annotated[
        int, Field(description="CRC-failed frames with fei_hz no good copy attributes")
    ]
    corrupt_unattributed_fei_hz: MeshmapFeiStats | None
    transmitters: list[MeshmapFeiTransmitter]


class MeshmapRssiDiff(TypedDict):
    rise: Annotated[float | None, Field(description="median corrupt rise minus median good rise")]
    span: Annotated[float | None, Field(description="median corrupt span minus median good span")]


class MeshmapFrameRssiAll(TypedDict):
    samples_per_frame: MeshmapFeiStats | None
    rise_db: Annotated[MeshmapFeiStats | None, Field(description="rssi_max - rssi, dB")]
    span_db: Annotated[MeshmapFeiStats | None, Field(description="rssi_max - rssi_min, dB")]


class MeshmapFrameRssiTransmitter(TypedDict):
    kind: Annotated[
        Literal["direct", "relay_byte"],
        Field(description="direct: copies heard from their sender; relay_byte: relayed copies"),
    ]
    nodenum: Annotated[int | None, Field(description="the sender, for kind direct")]
    node_id: str | None
    relay_byte: Annotated[int | None, Field(description="for kind relay_byte")]
    resolved: Annotated[int | None, Field(description="the node the transmitter resolves to")]
    resolved_id: str | None
    method: str | None
    frames: Annotated[int, Field(description="good LoRa copies with RSSI samples")]
    rise_db: MeshmapFeiStats | None
    span_db: MeshmapFeiStats | None
    corrupt_frames: Annotated[
        int, Field(description="sampled CRC-failed frames a good copy matched to this transmitter")
    ]
    corrupt_rise_db: MeshmapFeiStats | None
    corrupt_span_db: MeshmapFeiStats | None
    corrupt_minus_good_median_db: MeshmapRssiDiff


class MeshmapFrameRssi(_MeshmapWindow):
    """`meshmap_frame_rssi` result."""

    min_frames: int
    frames: Annotated[int, Field(description="LoRa copies in the window")]
    frames_sampled: int
    corrupt: Annotated[int, Field(description="CRC-failed frames in the window")]
    corrupt_sampled: int
    good: MeshmapFrameRssiAll
    corrupt_frames: MeshmapFrameRssiAll
    corrupt_minus_good_median_db: MeshmapRssiDiff
    transmitters: list[MeshmapFrameRssiTransmitter]


class MeshmapNoiseDbm(TypedDict):
    min: int
    mean: float
    max: int


class MeshmapNoiseOverall(MeshmapNoiseDbm):
    median_bucket_mean: float


class MeshmapNoiseRange(TypedDict):
    min: int
    max: int


class MeshmapNoiseQuartile(TypedDict):
    quartile: Annotated[int, Field(description="1: the quietest buckets by max noise")]
    noise_max_dbm: MeshmapNoiseRange
    buckets: int
    frames: int
    corrupt: int
    corrupt_ratio: Annotated[float | None, Field(description="corrupt / (corrupt + frames)")]


class MeshmapSampledNoiseBucket(TypedDict):
    start_ms: int
    start_iso: str | None
    samples: int
    noise_dbm: MeshmapNoiseDbm | None
    frames: Annotated[int, Field(description="LoRa copies received in the bucket")]
    corrupt: Annotated[int, Field(description="CRC-failed frames received in the bucket")]


class MeshmapSampledNoise(_MeshmapWindow):
    """`meshmap_sampled_noise` result."""

    bucket_s: int
    samples: int
    noise_dbm: MeshmapNoiseOverall | None
    buckets_sampled: int
    frames: int
    corrupt: int
    corrupt_in_unsampled_buckets: int
    by_noise_max: list[MeshmapNoiseQuartile]
    buckets: list[MeshmapSampledNoiseBucket]


class MeshmapCorrupt(_MeshmapWindow):
    """`meshmap_corrupt` result."""

    match_window_s: float
    max_error_fraction: float
    bucket_s: int
    baseline_hours: Annotated[
        float, Field(description="relay SNR baseline lookback asked for; 0: the whole database")
    ]
    baseline_start_ms: Annotated[
        int | None, Field(description="first frame time the relay SNR baselines read")
    ]
    baseline_end_ms: Annotated[
        int | None, Field(description="last frame time the relay SNR baselines read")
    ]
    baseline_start_iso: str | None
    baseline_end_iso: str | None
    baseline_span_h: Annotated[
        float | None, Field(description="hours the relay SNR baselines span; None: no frames")
    ]
    tiers: Annotated[
        dict[str, int], Field(description="matched / unverified / header_error / no_bytes")
    ]
    patterns: Annotated[
        dict[str, int], Field(description="matched frames: burst / scattered / mixed / clean")
    ]
    near_misses_by_relay_byte: Annotated[dict[str, int], Field(description="0xNN -> frames")]
    same_packet_colliders: Annotated[
        int, Field(description="matched frames a copy of their own packet collided with")
    ]
    buckets: list[MeshmapCorruptBucket]
    frames: list[MeshmapCorruptFrame]


class MeshmapCopy(TypedDict):
    rx_time_ms: int
    rx_time_iso: str
    delay_ms: Annotated[int | None, Field(description="behind the first LoRa copy")]
    first: bool
    destination: int
    destination_id: str
    hop_start: int | None
    hop_limit: int | None
    hops_used: int | None
    direct: bool
    nonstandard_hops: Annotated[
        bool,
        Field(
            description="a via-MQTT copy with no hops used: a gateway that doesn't decrement,"
            " or non-standard firmware; never counted as relayed"
        ),
    ]
    relay: MeshmapRelayRef | None
    snr: float | None
    rssi: int | None
    size: int
    via_mqtt: bool
    transport: int
    decoded: str
    portnum: int | None
    self_echo: Annotated[bool, Field(description="a copy of our own packet")]


class MeshmapPacket(TypedDict):
    """`meshmap_packet` result."""

    db: str
    schema_version: int
    sender: int
    sender_id: str
    self: bool
    packet_id: int
    packet_id_hex: str
    copy_count: int
    lora_copies: int
    via_mqtt_copies: _VIA_MQTT_COPIES
    extra_copies: int
    relay_bytes: list[int]
    first_rx_ms: int | None
    copies: list[MeshmapCopy]
    notes: list[str]


class MeshmapPacketCopies(TypedDict):
    sender: int
    sender_id: str
    self: bool
    packet_id: int
    packet_id_hex: str
    copies: int
    direct_copies: Annotated[int, Field(description="heard from its origin, via-MQTT left out")]
    via_mqtt_copies: _VIA_MQTT_COPIES
    extra_copies: int
    relay_bytes: list[int]
    first_rx_ms: int
    last_rx_ms: int
    span_ms: int


class MeshmapRedundancy(_MeshmapWindow):
    """`meshmap_redundancy` result."""

    frames: Annotated[int, Field(description="LoRa copies from other nodes")]
    packets: int
    extra_copies: int
    extra_fraction: float | None
    self_echo_frames: int
    via_mqtt_copies: _VIA_MQTT_COPIES
    mqtt_frames_excluded: Annotated[int, Field(description="frames not heard over LoRa")]
    copies_histogram: Annotated[dict[str, int], Field(description="copies -> packets")]
    summary_line: str
    packet_list: list[MeshmapPacketCopies]


class MeshmapQueryResult(TypedDict):
    """`meshmap_query` result."""

    columns: list[str]
    rows: Annotated[list[list[Any]], Field(description="BLOBs as hex")]
    row_count: int
    truncated: bool


class MeshmapSubscription(TypedDict):
    rx_reports: bool
    overheard_traceroutes: bool


class MeshmapRecording(TypedDict):
    """One host-side MeshMap recording (`meshmap_record_*`)."""

    running: bool
    port: str | None
    db: str
    started_at: int
    connected: bool
    connects: int
    subscribes: int
    subscribed: Annotated[
        MeshmapSubscription | None,
        Field(
            description="The node's answer to the last subscription: what it put in effect, all"
            " false when it refused; null until it answers (firmware without answers never does)"
        ),
    ]
    our_nodenum: int | None
    last_report_ms: int | None
    reports: int
    reports_lost: Annotated[
        int,
        Field(
            description="Reports the node overwrote before this host read them, from gaps in"
            " RxReport.seq; 0 on firmware without seq"
        ),
    ]
    repeats: int
    traceroutes: int
    packets_paired: int
    packets_unpaired: int
    remote_reports: int
    route_hops: int
    positions: int
    nodedb_rows: int
    sessions: int
    queue_dropped: int
    write_errors: int
    failures: Annotated[
        int, Field(description="connection attempts or sessions that ended in an error")
    ]
    last_error: str | None


class MeshmapRecordings(TypedDict):
    """`meshmap_record_status` / `meshmap_record_stop` result."""

    recordings: list[MeshmapRecording]


class MeshmapSnapshot(TypedDict):
    """`meshmap_snapshot` result."""

    source: str
    path: str
    bytes: int
    schema_version: int
    frames: int


class MeshmapMqttEntry(TypedDict):
    rx_time_ms: int
    rx_time_iso: str | None
    relay_byte: int
    hop_limit: int
    hops_used: Annotated[
        int,
        Field(
            description="hop_start - hop_limit of this copy: 1 is the gateway itself (the origin"
            " uplinked its own packet); more, the gateway or upstream of it; 0 non-standard"
        ),
    ]
    uplink_hops_min: Annotated[
        int | None,
        Field(
            description="hops_used - 1: the fewest hops the uplink gateway can have been from the"
            " origin; null when hops_used is 0"
        ),
    ]
    nonstandard_hops: bool
    snr: float | None
    gateway: Annotated[str, Field(description="the gateway entry point's id")]
    resolved: int | None
    resolved_id: str | None
    method: _RESOLUTION_METHOD
    note: _MQTT_ENTRY_NOTE


class MeshmapMqttReinjection(TypedDict):
    relay_byte: int
    hop_limit: int
    copies: int
    dt_ms: Annotated[int, Field(description="first copy to last")]


class MeshmapMqttPacket(TypedDict):
    sender: int
    sender_id: str | None
    self: bool
    packet_id: int
    packet_id_hex: str
    copies: Annotated[int, Field(description="via-MQTT LoRa copies heard")]
    hop_start: int
    entry: Annotated[
        MeshmapMqttEntry,
        Field(description="the earliest copy with the most hops left: nearest the gateway"),
    ]
    reinjections: Annotated[
        list[MeshmapMqttReinjection],
        Field(
            description="one relay byte, one hop limit, several copies: MQTT delivered it twice,"
            " or the gateway retransmitted its own copy"
        ),
    ]


class MeshmapMqttReinjectionExample(MeshmapMqttReinjection):
    sender_id: str | None
    packet_id_hex: str


class MeshmapMqttReinjections(TypedDict):
    packets: int
    examples: list[MeshmapMqttReinjectionExample]


class MeshmapMqttOrigin(TypedDict):
    id: str | None
    nodenum: int
    short_name: Annotated[str | None, Field(description="from nodedb")]
    long_name: str | None
    packets: Annotated[int, Field(description="its via-MQTT packets through this entry point")]
    first_heard_ms: int
    last_heard_ms: int


class MeshmapMqttAlsoRf(MeshmapMqttOrigin):
    rf: Annotated[
        Literal["rf_frames", "neighbour", "nodedb_heard_rf"],
        Field(
            description="how we know it is on our RF mesh: its own LoRa frames without"
            " via_mqtt, frames it transmitted to us, or NodeDB heard it over RF"
        ),
    ]


class MeshmapMqttGateway(TypedDict):
    id: Annotated[str, Field(description="!xxxxxxxx, or relay:0xNN when the byte is unresolved")]
    nodenum: int | None
    node_id: str | None
    short_name: str | None
    long_name: str | None
    relay_byte: int
    method: _RESOLUTION_METHOD
    candidates: list[str]
    packets: int
    share: Annotated[float, Field(description="of all via-MQTT packets with an entry point")]
    origins: Annotated[int, Field(description="distinct origins whose packets entered here")]
    gateway_packets: Annotated[
        int, Field(description="packets that entered with one hop used: proof of the gateway")
    ]
    nonstandard_packets: Annotated[int, Field(description="packets that entered with no hops")]
    nonstandard_hops: bool
    hops_used: Annotated[list[int], Field(description="hops used at entry, each seen")]
    uplink_hops_min: Annotated[
        list[int], Field(description="each hops_used - 1 seen: lower bounds on origin -> uplink")
    ]
    note: _MQTT_ENTRY_NOTE
    confidence: Annotated[
        Literal["high", "medium", "low"],
        Field(
            description="high: at least thresholds.high_gateway_packets gateway_packets via a"
            " byte that resolves to a node; medium: one such packet, or packets from at least"
            " thresholds.min_origins origins; low otherwise"
        ),
    ]
    evidence: list[str]
    reinjections: Annotated[
        MeshmapMqttReinjections,
        Field(
            description="packets one byte carried twice at one hop limit (MQTT delivered it"
            " twice, or the gateway retransmitted its own copy): not a collision"
        ),
    ]
    mqtt_only: Annotated[
        list[MeshmapMqttOrigin], Field(description="origins heard only through MQTT")
    ]
    also_rf: Annotated[
        list[MeshmapMqttAlsoRf], Field(description="origins heard through MQTT and over RF")
    ]


class MeshmapMqttAirtime(TypedDict):
    relay_byte: int
    resolved_id: str | None
    method: _RESOLUTION_METHOD
    copies: int
    via_mqtt_copies: int
    copy_share: float
    airtime_ms: float | None
    via_mqtt_airtime_ms: float | None
    airtime_share: Annotated[
        float | None, Field(description="via_mqtt_airtime_ms / airtime_ms; null without airtime")
    ]


class MeshmapMqttCount(TypedDict):
    id: str | None
    packets: int


class MeshmapMqttBucket(TypedDict):
    start_ms: int
    start_iso: str | None
    copies: Annotated[int, Field(description="via-MQTT LoRa copies heard in the bucket")]
    packets: Annotated[int, Field(description="via-MQTT packets whose entry copy fell in it")]
    by_origin: list[MeshmapMqttCount]
    by_gateway: list[MeshmapMqttCount]


class MeshmapMqttThresholds(TypedDict):
    high_gateway_packets: int
    min_origins: int


class MeshmapMqtt(_MeshmapWindow):
    """`meshmap_mqtt` result."""

    bucket_s: int
    thresholds: MeshmapMqttThresholds
    copies: Annotated[int, Field(description="LoRa copies carrying via_mqtt")]
    packets: Annotated[int, Field(description="via-MQTT packets with an entry point")]
    unknown_entry_packets: Annotated[
        int, Field(description="via-MQTT packets with no hop fields or relay byte 0")
    ]
    mqtt_only_origins: int
    also_rf_origins: int
    gateways: Annotated[list[MeshmapMqttGateway], Field(description="most packets first")]
    airtime: Annotated[
        list[MeshmapMqttAirtime],
        Field(
            description="per relay byte with via-MQTT copies: the share they take; a node with"
            " lora.ignore_mqtt drops via-MQTT packets, so one that never relays them may have it"
            " set"
        ),
    ]
    buckets: list[MeshmapMqttBucket]
    packet_list: list[MeshmapMqttPacket]


class MeshmapReachBand(TypedDict):
    label: Annotated[str, Field(description='"<10 km", "10-40 km", ">=40 km" and so on')]
    min: Annotated[float | None, Field(description="in units, inclusive; null for the nearest")]
    max: Annotated[float | None, Field(description="in units, exclusive; null for the furthest")]
    min_km: Annotated[float | None, Field(description="min in km")]
    max_km: Annotated[float | None, Field(description="max in km")]


class MeshmapReachCount(TypedDict):
    senders: Annotated[int, Field(description="distinct senders (origins in origin mode)")]
    packets: Annotated[int, Field(description="distinct packets, each at its first copy's hour")]
    frames: Annotated[int, Field(description="copies of those packets counted")]
    hops_min: Annotated[int | None, Field(description="fewest hops of any packet")]
    hops_median: Annotated[float | None, Field(description="median of each packet's fewest hops")]


class MeshmapReachHour(TypedDict):
    hour: Annotated[int, Field(description="0-23, local (see tz_offset_min)")]
    bands: Annotated[list[MeshmapReachCount], Field(description="one per bands entry, in order")]
    unplaced: Annotated[
        MeshmapReachCount, Field(description="senders with no distance: no position for them or us")
    ]


class MeshmapReachSender(TypedDict):
    id: str
    nodenum: int
    short_name: str | None
    distance_m: _DISTANCE
    distance_uncertainty_m: _DISTANCE_UNCERTAINTY
    distance: Annotated[float | None, Field(description="distance_m in units")]
    distance_uncertainty: Annotated[
        float | None, Field(description="distance_uncertainty_m in units")
    ]
    distance_note: _DISTANCE_NOTE
    band: Annotated[str | None, Field(description="its band's label; null when unplaced")]
    band_uncertain: Annotated[
        bool, Field(description="distance +- distance_uncertainty crosses a band edge")
    ]
    packets: int
    frames: int
    hops_min: int | None
    hops_median: float | None


class MeshmapDbSpan(TypedDict):
    db: str
    frames: int
    first_ms: int | None
    last_ms: int | None
    first_iso: str | None
    last_iso: str | None


class MeshmapReach(_MeshmapHeader):
    """`meshmap_reach` result."""

    mode: Annotated[
        Literal["origin", "direct"],
        Field(description="origin: packets via the mesh by origin; direct: frames heard directly"),
    ]
    mode_label: str
    units: Literal["km", "mi"]
    precise_distances: _PRECISE_DISTANCES
    dbs: Annotated[
        list[MeshmapDbSpan],
        Field(description="each database read; several are read as one, each packet once"),
    ]
    bands: list[MeshmapReachBand]
    tz_offset_min: Annotated[
        int | None, Field(description="hours are UTC plus this; null: this machine's local time")
    ]
    our_position_known: Annotated[bool, Field(description="our node has a NodeDB position")]
    senders_total: int
    packets_total: int
    unplaced_senders: int
    hours: Annotated[list[MeshmapReachHour], Field(description="all 24, hour 0 first")]
    senders: Annotated[
        list[MeshmapReachSender], Field(description="furthest first, unplaced last; no coordinates")
    ]
    notes: list[str]
