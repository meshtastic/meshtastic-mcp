# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Regression tests for consolidated verb_noun tools and dynamic per-caller instructions."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from meshtastic_mcp import toolsets


@pytest.fixture(scope="module")
def server():
    from meshtastic_mcp import server as server_mod

    return server_mod


def test_dynamic_instructions_never_mention_hidden_tools_and_filter_confirm_guidance(
    server,
) -> None:
    all_tools = asyncio.run(server.app.list_tools())
    all_names = {t.name for t in all_tools}

    # Check read-only subset instructions: must not mention any hidden mutating tool
    ro_tools = [t for t in all_tools if t.name in server._READ_ONLY]
    ro_names = {t.name for t in ro_tools}
    ro_hidden = all_names - ro_names
    ro_instructions = toolsets.build_instructions(ro_tools)
    for hidden in ro_hidden:
        assert not re.search(rf"`{re.escape(hidden)}`", ro_instructions), (
            f"read-only instructions mentioned hidden tool {hidden!r}"
        )

    # Check confirm=True guidance only lists tools that actually accept a `confirm` param
    full_instructions = toolsets.build_instructions(all_tools)
    by_name = {t.name: t for t in all_tools}
    m = re.search(r"Destructive tools accepting `confirm=True` \(([^)]+)\)", full_instructions)
    assert m is not None
    listed = re.findall(r"`([a-z0-9_]+)`", m.group(1))
    assert listed
    for name in listed:
        assert "confirm" in (by_name[name].parameters.get("properties") or {}), (
            f"instructions claim {name} accepts confirm=True, but schema has no `confirm` param"
        )
    assert "export_recorder" not in listed
    assert "save_config_snapshot" not in listed

    # Verify DynamicInstructionsMiddleware populates instructions in both modern and legacy modes
    async def check_modes() -> tuple[str | None, str | None]:
        async with Client(server.app) as modern:
            mod_inst = modern.instructions
        async with Client(server.app, mode="legacy") as legacy:
            leg_inst = legacy.initialize_result.instructions if legacy.initialize_result else None
        return mod_inst, leg_inst

    mod_inst, leg_inst = asyncio.run(check_modes())
    assert mod_inst and "Meshtastic MCP server" in mod_inst
    assert leg_inst and "Meshtastic MCP server" in leg_inst


def test_vanity_key_containment_toctou_binding_and_ble_job_isolation(
    server, monkeypatch, tmp_path: Path
) -> None:
    from meshtastic_mcp import confirm as confirm_mod
    from meshtastic_mcp import jobs, vanity

    sk_hex = "40" + "11" * 30 + "40"
    desc = vanity.describe_key(sk_hex)
    fake_hit = {
        **desc,
        "private_key_hex": sk_hex,
        "private_key_b64": "fake-b64-secret",
        "verified": True,
    }
    monkeypatch.setattr(
        vanity,
        "grind_poll",
        lambda jid, tail_lines=12: {
            "job_id": jid,
            "status": "done",
            "hits": [fake_hit],
            "log_tail": [f"private_key_hex={sk_hex}"],
        },
    )
    monkeypatch.setattr(
        vanity,
        "grind_stop",
        lambda jid: {
            "job_id": jid,
            "stopped": True,
            "hits": [fake_hit],
            "log_tail": [f"private_key_hex={sk_hex}"],
        },
    )
    monkeypatch.setattr(jobs, "state_of", lambda jid: {"kind": vanity.JOB_KIND})

    # Preview and stop must strip private_key_hex, private_key_b64, and log_tail
    prev = server.preview_vanity_identity(job_id="v1")
    assert "log_tail" not in prev
    assert "private_key_hex" not in prev["hits"][0]
    assert "private_key_b64" not in prev["hits"][0]
    assert prev["hits"][0]["node_id"] == desc["node_id"]

    stopped = server.stop_vanity_grind("v1")
    assert "log_tail" not in stopped
    assert "private_key_hex" not in stopped["hits"][0]

    # apply_vanity_identity reads private_key_hex and binds confirm.gate to derived public identity
    applied: list[str] = []
    seen_gates: list[str] = []
    monkeypatch.setattr(
        vanity,
        "apply_key",
        lambda **k: applied.append(k["private_key"]) or {"ok": True},
    )

    async def fake_gate(_ctx: Any, action: str, _confirm: bool = False, **_kwargs: Any) -> None:
        seen_gates.append(action)

    monkeypatch.setattr(confirm_mod, "gate", fake_gate)
    asyncio.run(server.apply_vanity_identity(None, job_id="v1", confirm=True))  # type: ignore[arg-type]
    assert applied == [sk_hex]
    assert desc["node_id"] in seen_gates[-1]
    assert desc["public_key_b64"] in seen_gates[-1]
    assert sk_hex not in seen_gates[-1]

    # Swapping a key file produces a distinct confirmation binding
    key_file = tmp_path / "swap.key"
    key_file.write_text(f"{sk_hex}\n", encoding="utf-8")
    asyncio.run(server.apply_vanity_identity(None, key_file=str(key_file), confirm=True))  # type: ignore[arg-type]
    sk_hex_2 = "40" + "22" * 30 + "40"
    desc_2 = vanity.describe_key(sk_hex_2)
    key_file.write_text(f"{sk_hex_2}\n", encoding="utf-8")
    asyncio.run(server.apply_vanity_identity(None, key_file=str(key_file), confirm=True))  # type: ignore[arg-type]
    assert desc["node_id"] in seen_gates[-2]
    assert desc_2["node_id"] in seen_gates[-1]
    assert seen_gates[-1] != seen_gates[-2]

    # Empty key file must raise ToolError (not IndexError)
    empty = tmp_path / "empty.key"
    empty.write_text("   \n", encoding="utf-8")
    with pytest.raises(ToolError, match="empty"):
        server.preview_vanity_identity(key_file=str(empty))

    # BLE status must reject non-BLE job kinds (e.g., vanity-grinds)
    with pytest.raises(ToolError, match="Unknown ble-captures job_id"):
        server.get_ble_sniffer_status(job_id="v1")


def test_firmware_rejects_dropped_build_flags_and_core_coerces_bool_strings(
    server, monkeypatch
) -> None:
    with pytest.raises(ToolError, match="build_flags"):
        asyncio.run(
            server.flash_firmware(
                None,  # type: ignore[arg-type]
                env="tbeam",
                port="/dev/null",
                mode="update",
                confirm=True,
                build_flags={"DEBUG_HEAP": 1},
            )
        )
    with pytest.raises(ToolError, match="build_flags"):
        asyncio.run(
            server.flash_firmware(
                None,  # type: ignore[arg-type]
                env="tbeam",
                port="/dev/null",
                mode="erase",
                confirm=True,
                build_flags={"DEBUG_HEAP": 1},
            )
        )

    seen_debug: list[bool] = []
    monkeypatch.setattr(
        server.admin,
        "set_debug_log_api",
        lambda enabled, port=None: seen_debug.append(enabled) or {"ok": True},
    )
    server.set_config("security.debug_log_api_enabled", "false")
    server.set_config("security.debug_log_api_enabled", "true")
    assert seen_debug == [False, True]

    seen_owner: list[tuple[str | None, str | None]] = []
    monkeypatch.setattr(
        server.admin,
        "set_owner",
        lambda long_name=None, short_name=None, port=None: (
            seen_owner.append((long_name, short_name)) or {"ok": True}
        ),
    )
    server.set_config("owner.short_name", "TEST")
    assert seen_owner == [(None, "TEST")]


def test_replay_validates_options_and_forwards_traceroute_and_beacon_psk_file(
    server, monkeypatch, tmp_path: Path
) -> None:
    with pytest.raises(ToolError, match="hold"):
        server.start_replay(source="meshcon", options={"hold": "false"})
    with pytest.raises(ToolError, match="clock_anchor"):
        server.start_replay(source="meshcon", options={"clock_anchor": "not-an-int"})

    built: list[tuple[str, dict[str, Any], int]] = []
    from meshtastic_mcp.replay import build as replay_build
    from meshtastic_mcp.tools import replay as replay_tools

    monkeypatch.setattr(
        replay_build,
        "from_kind",
        lambda kind, args, from_node=0, to_node=0: (
            built.append((kind, dict(args), to_node)) or object()
        ),
    )

    class _FakeMgr:
        def inject(self, sid: str, pkts: list[Any], **kwargs: Any) -> dict[str, Any]:
            return {"id": sid, "queued": len(pkts), "connected": True}

    monkeypatch.setattr(replay_tools, "get_replay_manager", lambda: _FakeMgr())

    server.inject_replay_packet(
        "s1",
        "traceroute",
        payload={"destination_node": 0x1234, "request_id": 77},
        to_node=0x5678,
    )
    assert built[-1][0] == "traceroute"
    assert built[-1][1]["request_id"] == 77
    assert built[-1][2] == 0x5678

    # Inline PSK is rejected, while local file reference is accepted
    with pytest.raises(ToolError, match="Secret"):
        server.inject_replay_packet(
            "s1",
            "beacon",
            payload={"offer_channel_psk_hex": "deadbeef"},
        )
    psk_file = tmp_path / "chan.psk"
    psk_file.write_text("deadbeef\n", encoding="utf-8")
    server.inject_replay_packet(
        "s1",
        "beacon",
        payload={"offer_channel_name": "Priv", "offer_channel_psk_file": str(psk_file)},
    )
    assert built[-1][0] == "beacon"
    assert built[-1][1]["offer_channel_psk_hex"] == "deadbeef"


def test_discord_status_only_skips_channel_listing(server, monkeypatch) -> None:
    from meshtastic_mcp import discord as discord_mod
    from meshtastic_mcp.tools import discord as discord_tools

    class _MultiGuildClient:
        def channels(self, **_kwargs: Any) -> list[dict[str, Any]]:
            raise AssertionError("channels() should not be called when status_only=True")

    monkeypatch.setattr(discord_tools, "_discord", lambda: _MultiGuildClient())
    monkeypatch.setattr(
        discord_mod,
        "status",
        lambda _client: {"ok": True, "guilds": ["g1", "g2"], "read_only": True},
    )
    out = server.list_discord_channels(status_only=True)
    assert out == {"ok": True, "guilds": ["g1", "g2"], "read_only": True}


def test_vanity_apply_rejects_unverified_hits_and_bad_plain_index(
    server, monkeypatch, tmp_path
) -> None:
    from meshtastic_mcp import jobs, vanity

    sk_hex = "40" + "11" * 30 + "40"
    bad_hit = {"private_key_hex": sk_hex, "verified": False, "reported_node_id": "!deadbeef"}
    monkeypatch.setattr(jobs, "state_of", lambda _jid: {"kind": vanity.JOB_KIND})
    monkeypatch.setattr(
        vanity,
        "grind_poll",
        lambda jid, tail_lines=12: {"job_id": jid, "status": "done", "hits": [bad_hit]},
    )

    # Preview still shows verified=False, while apply rejects before confirmation
    prev = server.preview_vanity_identity(job_id="v-bad")
    assert prev["hits"][0]["verified"] is False
    with pytest.raises(ToolError, match="verified: false"):
        asyncio.run(server.apply_vanity_identity(None, job_id="v-bad", confirm=True))  # type: ignore[arg-type]

    # Structured key file with verified=False is also rejected on apply, allowed on preview
    hits_file = tmp_path / "hits.txt"
    hits_file.write_text("dummy\n", encoding="utf-8")
    monkeypatch.setattr(vanity, "parse_hits", lambda _p: [bad_hit])
    prev_f = server.preview_vanity_identity(key_file=str(hits_file))
    assert prev_f["verified"] is False
    with pytest.raises(ToolError, match="verified: false"):
        asyncio.run(server.apply_vanity_identity(None, key_file=str(hits_file), confirm=True))  # type: ignore[arg-type]

    # Plain single-key file rejects hit_index != 0
    monkeypatch.setattr(vanity, "parse_hits", lambda _p: [])
    plain = tmp_path / "plain.key"
    plain.write_text(f"{sk_hex}\n", encoding="utf-8")
    with pytest.raises(ToolError, match="single-key file"):
        asyncio.run(
            server.apply_vanity_identity(None, key_file=str(plain), hit_index=1, confirm=True)  # type: ignore[arg-type]
        )


def test_poll_screenshot_set_isolates_job_kind(server, monkeypatch) -> None:
    from meshtastic_mcp import jobs

    monkeypatch.setattr(jobs, "state_of", lambda _jid: {"kind": "flashes"})
    res = server.poll_screenshot_set("flash-123")
    assert "error" in res and "screenshot_set" in res["error"]


def test_replay_validation_base64_psk_and_beacon_defaults(server, monkeypatch, tmp_path) -> None:
    from meshtastic_mcp.replay import build as replay_build
    from meshtastic_mcp.tools import replay as replay_tools

    # Non-string start/end and firmware_version fail before starting a listener
    with pytest.raises(ToolError, match="start"):
        server.start_replay(options={"start": 0})
    with pytest.raises(ToolError, match="end"):
        server.start_replay(options={"end": 123})
    with pytest.raises(ToolError, match="firmware_version"):
        server.start_replay(options={"firmware_version": ["2.8.0"]})

    built: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        replay_build,
        "from_kind",
        lambda kind, args, **kwargs: built.append((kind, dict(args))) or object(),
    )

    class _FakeMgr:
        def inject(self, session_id: str, pkts: list[Any], **_kw: Any) -> dict[str, Any]:
            return {"id": session_id, "queued": len(pkts), "connected": False}

    monkeypatch.setattr(replay_tools, "get_replay_manager", lambda: _FakeMgr())

    # Omitted payload supplies beacon defaults
    server.inject_replay_packet("s1", "beacon")
    assert built[-1][0] == "beacon"
    assert built[-1][1]["message"] == "Mesh beacon — join the network"
    assert built[-1][1]["offer_region"] == "US"
    assert built[-1][1]["offer_preset"] == "LONG_FAST"

    # Base64 PSK file decodes to hex cleanly
    b64_file = tmp_path / "chan.b64"
    b64_file.write_text("AQ==\n", encoding="utf-8")
    server.inject_replay_packet("s1", "beacon", payload={"offer_channel_psk_file": str(b64_file)})
    assert built[-1][1]["offer_channel_psk_hex"] == "01"


def test_list_nodes_is_unbounded_by_default(server, monkeypatch) -> None:
    nodes = [{"node_num": i, "user": {"long_name": f"N{i}"}} for i in range(600)]
    monkeypatch.setattr(server.info, "list_nodes", lambda port=None, timeout_s=8.0: nodes)
    out = server.list_nodes()
    assert isinstance(out, dict)
    assert out["total"] == 600
    assert len(out["nodes"]) == 600
    assert "truncated" not in out

    limited = server.list_nodes(limit=550)
    assert isinstance(limited, dict)
    assert len(limited["nodes"]) == 550
    assert limited["truncated"] is True
