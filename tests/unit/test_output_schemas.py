# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Verify compact schemas and clean sanitized tool outputs across core/hardware/rf tools."""

from __future__ import annotations

import asyncio
import contextlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from meshtastic_mcp import admin, confirm, power_meter


@pytest.fixture(scope="module")
def server():
    from meshtastic_mcp import server as server_mod

    return server_mod


def _call(server, name: str, args: dict | None = None):
    from fastmcp import Client

    async def run():
        async with Client(server.app) as client:
            return await client.call_tool(name, args or {}, raise_on_error=False)

    return asyncio.run(run())


def _ok(result) -> dict:
    assert result.is_error is False, result.content
    if result.structured_content is not None:
        sc = result.structured_content
        if isinstance(sc, dict) and set(sc) == {"result"} and isinstance(sc["result"], dict):
            return sc["result"]
        return sc
    return json.loads(result.content[0].text)


def test_wire_tools_omit_bloated_output_schemas(server) -> None:
    for tool in asyncio.run(server.app.list_tools()):
        assert tool.output_schema is None, (
            f"{tool.name} should omit outputSchema for token efficiency"
        )


def test_check_environment_returns_clean_dict(server) -> None:
    out = _ok(_call(server, "check_environment"))
    assert "ok" in out and "checks" in out


def test_get_device_info_returns_clean_dict(server, monkeypatch) -> None:
    monkeypatch.setattr(
        server.info,
        "device_info",
        lambda port=None, timeout_s=8.0: {
            "port": "/dev/ttyACM0",
            "my_node_num": 3735928559,
            "long_name": "Bench A",
            "short_name": "BNCA",
            "firmware_version": "2.8.4.abc123",
            "hw_model": "HELTEC_V3",
            "region": "US",
            "num_nodes": 12,
            "primary_channel": "LongFast",
            "modem_preset": "LONG_FAST",
            "channel_num": 20,
            "display": None,
        },
    )
    out = _ok(_call(server, "get_device_info"))
    assert out["long_name"] == "Bench A"
    assert out["firmware_version"] == "2.8.4.abc123"


def test_list_nodes_returns_count_and_entries(server, monkeypatch) -> None:
    from meshtastic_mcp import info

    node = info._node_record(
        {
            "num": 1234,
            "user": {"longName": "Peer", "shortName": "PR", "hwModel": "TBEAM", "role": "CLIENT"},
            "position": {"latitude": 1.5, "longitude": 2.5, "altitude": 10, "time": 1700000000},
            "snr": 5.5,
            "rssi": -90,
            "lastHeard": 1700000001,
            "deviceMetrics": {"batteryLevel": 87},
            "isFavorite": True,
        }
    )
    bare = info._node_record({"num": 5})
    monkeypatch.setattr(server.info, "list_nodes", lambda port=None, timeout_s=8.0: [node, bare])
    out = _ok(_call(server, "list_nodes"))
    assert out["total"] == 2
    assert out["nodes"][0]["node_num"] == 1234
    assert out["nodes"][1]["node_num"] == 5


def test_list_devices_succeeds(server, monkeypatch) -> None:
    monkeypatch.setenv("MESHTASTIC_MCP_TCP_HOST", "127.0.0.1")
    res = _call(server, "list_devices", {"include_unknown": True})
    assert res.is_error is False
    rows = json.loads(res.content[0].text)
    assert any(e["port"].startswith("tcp://") for e in rows)


@pytest.mark.parametrize(
    ("tool", "backend", "rows_key"),
    [
        ("query_logs", "logs_window", "lines"),
        ("query_packets", "packets_window", "packets"),
        ("query_events", "events_window", "events"),
    ],
)
def test_window_queries_return_clean_payloads(server, monkeypatch, tool, backend, rows_key) -> None:
    payload = {
        rows_key: [{"ts": 1.0, "n": 1}],
        "total_matched": 1,
        "dropped": 0,
        "window": {"start": 1.0, "end": 2.0},
    }
    monkeypatch.setattr(server.log_query, backend, lambda **_: payload)
    out = _ok(_call(server, tool))
    assert out["total_matched"] == 1


class _Node:
    def __init__(self) -> None:
        from meshtastic.protobuf import localonly_pb2  # type: ignore[import-untyped]

        self.localConfig = localonly_pb2.LocalConfig()
        self.moduleConfig = localonly_pb2.LocalModuleConfig()
        self.channels: list = []
        self.sent: list = []
        self.power_calls: list[tuple[str, int]] = []

    def setOwner(self, long_name=None, short_name=None) -> None:
        pass

    def writeConfig(self, section) -> None:
        pass

    def setURL(self, url) -> None:
        self.channels = [SimpleNamespace(role=1), SimpleNamespace(role=2), SimpleNamespace(role=0)]

    def reboot(self, secs=10) -> None:
        self.power_calls.append(("reboot", secs))

    def shutdown(self, secs=10) -> None:
        self.power_calls.append(("shutdown", secs))

    def _sendAdmin(self, msg) -> None:
        self.sent.append(msg)


class _Iface:
    def __init__(self) -> None:
        self.localNode = _Node()
        self.packet_id: int | None = 1234

    def sendText(self, text, destinationId, wantAck, channelIndex):
        return SimpleNamespace(id=self.packet_id) if self.packet_id is not None else object()


@pytest.fixture
def iface(monkeypatch) -> _Iface:
    fake = _Iface()

    @contextlib.contextmanager
    def connect(port=None, **_kwargs):
        yield fake

    monkeypatch.setattr(admin, "connect", connect)
    monkeypatch.delenv(confirm.POLICY_ENV, raising=False)
    return fake


@pytest.mark.parametrize(
    ("path", "value", "expected_key"),
    [
        ("lora.region", "US", "new_value"),
        ("mqtt.enabled", True, "new_value"),
        ("owner.long_name", "Bench A", "long_name"),
        ("channel.url", "https://meshtastic.org/e/#x", "channels_imported"),
        ("security.debug_log_api_enabled", True, "debug_log_api_enabled"),
    ],
)
def test_set_config_unified_paths(server, iface, path, value, expected_key) -> None:
    out = _ok(_call(server, "set_config", {"path": path, "value": value}))
    assert out["ok"] is True and expected_key in out


def test_save_and_diff_config_snapshots(server, monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("MESHTASTIC_MCP_DATA_DIR", str(tmp_path))
    wrapped = {
        "config": {
            "localConfig": {"lora": {"region": "US", "tx_power": 20}},
            "moduleConfig": {"mqtt": {"enabled": False}},
        }
    }
    bare = {
        "localConfig": {"lora": {"region": "EU_868"}, "device": {"role": "ROUTER"}},
        "moduleConfig": {"mqtt": {"enabled": False}},
    }
    reads = iter([wrapped, bare, bare])
    monkeypatch.setattr(admin, "get_config", lambda section=None, port=None: next(reads))

    first = _ok(_call(server, "save_config_snapshot", {"name": "before"}))
    assert first["local_sections"] == ["lora"]
    _ok(_call(server, "save_config_snapshot", {"name": "after"}))

    diff = _ok(_call(server, "diff_config", {"name_a": "before", "name_b": "after"}))
    assert diff["changed"]["localConfig.lora.region"] == {"from": "US", "to": "EU_868"}
    listed = _ok(_call(server, "diff_config"))
    assert len(listed["snapshots"]) == 2


@pytest.mark.parametrize(
    ("action", "key", "expected", "expected_wire"),
    [
        ("reboot", "rebooting_in_s", 10, ("reboot", 10)),
        ("shutdown", "shutting_down_in_s", 10, ("shutdown", 10)),
        ("factory_reset", "full", False, "factory_reset_config"),
        ("factory_reset_full", "full", True, "factory_reset_device"),
    ],
)
def test_control_device_power_actions(server, iface, action, key, expected, expected_wire) -> None:
    out = _ok(_call(server, "control_device_power", {"action": action, "confirm": True}))
    assert out["ok"] is True and out[key] == expected
    if isinstance(expected_wire, tuple):
        assert iface.localNode.power_calls == [expected_wire]
        assert iface.localNode.sent == []
    else:
        assert iface.localNode.power_calls == []
        assert len(iface.localNode.sent) == 1
        assert iface.localNode.sent[0].WhichOneof("payload_variant") == expected_wire


class _Meter:
    def __init__(self, port=None, *_a, **_k) -> None:
        self.port = port or "/dev/ttyMETER"

    def __enter__(self) -> _Meter:
        return self

    def __exit__(self, *_exc) -> bool:
        return False

    def info(self) -> power_meter.MeterInfo:
        return power_meter.MeterInfo(self.port, "RFPowerMeterv2 1.0.11", 868)

    def version(self) -> str:
        return "RFPowerMeterv2 1.0.11"

    def read_avg_dbm(self) -> float:
        return -42.123

    def read_peak_dbm(self) -> float:
        return -40.0

    def set_freq_mhz(self, mhz: float, *, persist: bool = False) -> int:
        return 868

    def sample(self, count: int, *, interval_s: float = 0.05, peak: bool = False) -> list[float]:
        return [-60.0 - i for i in range(count)]


def test_power_meter_tools(server, monkeypatch) -> None:
    monkeypatch.setattr(power_meter, "find_meter_port", lambda: "/dev/ttyMETER")
    monkeypatch.setattr(power_meter, "PowerMeter", _Meter)
    assert server.get_power_meter_status()["present"] is True
    out = server.measure_tx_power(band="EU_868", samples=3, interval_s=0, peak=True)
    assert out["kind"] == "peak"


def test_capture_device_display(server, monkeypatch, tmp_path) -> None:
    from meshtastic_mcp import connection
    from meshtastic_mcp import display_mirror as dm

    from .test_display_mirror import _FakeIface

    fake = _FakeIface()

    @contextlib.contextmanager
    def connect(port=None, **_kwargs):
        yield fake

    monkeypatch.setattr(connection, "connect", connect)
    monkeypatch.setattr(dm, "_SETTLE_S", 0.0)
    monkeypatch.setattr(dm, "_WAKE_S", 0.0)
    monkeypatch.setattr(dm, "_QUIET_S", 0.01)
    monkeypatch.setenv("MESHTASTIC_MCP_CAPTURE_DIR", str(tmp_path))
    out = server.capture_device_display(timeout_s=2, out_path="shots/home.png")
    assert out["format"] == "MONO_VLSB" and Path(out["path"]).is_file()
