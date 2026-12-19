# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Tests for PR 4: strict unknown-arg rejection and scoped response payload guard."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from fastmcp.tools import ToolResult
from mcp import types as mt

from meshtastic_mcp import response_guard, toolsets


@pytest.fixture(scope="module")
def server():
    from meshtastic_mcp import server as server_mod

    return server_mod


def test_configured_max_response_bytes_parses_and_validates() -> None:
    assert response_guard.configured_max_response_bytes({}) == response_guard.MAX_RESPONSE_BYTES
    assert (
        response_guard.configured_max_response_bytes({response_guard.MAX_RESPONSE_BYTES_ENV: ""})
        == response_guard.MAX_RESPONSE_BYTES
    )
    assert (
        response_guard.configured_max_response_bytes({response_guard.MAX_RESPONSE_BYTES_ENV: "0"})
        is None
    )
    assert (
        response_guard.configured_max_response_bytes(
            {response_guard.MAX_RESPONSE_BYTES_ENV: "8192"}
        )
        == 8192
    )
    for bad in ("-1", "1", "100", "255", "abc", "12.5"):
        with pytest.raises(ValueError, match=response_guard.MAX_RESPONSE_BYTES_ENV):
            response_guard.configured_max_response_bytes(
                {response_guard.MAX_RESPONSE_BYTES_ENV: bad}
            )


def test_self_limiting_exemptions_reference_real_tools(server) -> None:
    all_known = set().union(*toolsets._GROUPS.values()) | {
        t.name for t in asyncio.run(server.app.list_tools())
    }
    unknown = response_guard.SELF_LIMITING_TOOLS - all_known
    assert not unknown, f"Stale tool names in SELF_LIMITING_TOOLS: {sorted(unknown)}"


def test_in_budget_payloads_are_returned_untouched_including_semantic_nulls() -> None:
    payload = {
        "ok": True,
        "packet_id": 42,
        "destination": "^all",
        "tx_confirmed": None,
        "tx_latency_s": None,
        "tx_unconfirmed_reason": "no firmware logs captured",
    }
    capped = response_guard.cap_payload(payload, max_bytes=24_000)
    assert capped == payload
    assert "tx_confirmed" in capped and capped["tx_confirmed"] is None


def test_cap_payload_strictly_bounds_strings_lists_and_utf8() -> None:
    # Multi-byte UTF-8 string stays valid UTF-8 and strictly <= max_bytes
    text = "ñ🚀" * 2000
    capped_str = response_guard.cap_payload(text, max_bytes=512)
    assert isinstance(capped_str, str)
    assert len(capped_str.encode("utf-8")) <= 512

    # Tiny cap still holds
    tiny = response_guard.cap_payload("hello world " * 50, max_bytes=20)
    assert len(tiny.encode("utf-8")) <= 20

    # Large list gets structured truncation envelope strictly <= max_bytes
    rows = [{"id": i, "msg": "x" * 200} for i in range(200)]
    capped_list = response_guard.cap_payload(rows, max_bytes=2_000)
    assert isinstance(capped_list, dict)
    assert capped_list["truncated"] is True
    assert capped_list["total_count"] == 200
    assert capped_list["returned_count"] + capped_list["omitted_count"] == 200
    assert len(json.dumps(capped_list, separators=(",", ":")).encode("utf-8")) <= 2_000


def test_cap_payload_preserves_operational_metadata_keys_under_truncation() -> None:
    # Dict with protected identifiers + huge non-protected diagnostics
    payload: dict[str, Any] = {
        "ok": True,
        "job_id": "job-abc-123",
        "status": "done",
        "exit_code": 0,
        "config_restored": True,
        "restore_errors": ["lora.tx_power failed to write"],
        "stdout": "line\n" * 10_000,
        "entries": [{"k": i, "v": "z" * 300} for i in range(150)],
    }
    capped = response_guard.cap_payload(payload, max_bytes=4_000)
    assert isinstance(capped, dict)
    assert capped["truncated"] is True
    assert capped["job_id"] == "job-abc-123"
    assert capped["status"] == "done"
    assert capped["exit_code"] == 0
    assert capped["config_restored"] is True
    assert capped["restore_errors"] == ["lora.tx_power failed to write"]
    assert len(json.dumps(capped, separators=(",", ":")).encode("utf-8")) <= 4_000

    # Even in fallback preview mode with heavy JSON escaping, final bytes stay <= max_bytes
    # and protected scalar fields survive.
    escaped_blob = {
        "ok": False,
        "job_id": "job-fallback-9",
        "status": "failed",
        "exit_code": 1,
        "blob_a": 'quote"backslash\\\n' * 1000,
        "blob_b": 'quote"backslash\\\n' * 1000,
        "blob_c": 'quote"backslash\\\n' * 1000,
    }
    capped_fb = response_guard.cap_payload(escaped_blob, max_bytes=1_024)
    assert isinstance(capped_fb, dict)
    assert capped_fb["truncated"] is True
    assert capped_fb["job_id"] == "job-fallback-9"
    assert capped_fb["status"] == "failed"
    assert capped_fb["exit_code"] == 1
    assert len(json.dumps(capped_fb, separators=(",", ":")).encode("utf-8")) <= 1_024

    # Even at a tight 180-byte ceiling, protected diagnostics are reserved BEFORE hint/preview
    tight_sweep = {
        "config_restored": True,
        "restore_errors": ["lora.override_duty_cycle: device disconnected"],
        "table": [{"p": i, "m": i * 1.1} for i in range(40)],
    }
    capped_tight = response_guard.cap_payload(tight_sweep, max_bytes=180)
    assert isinstance(capped_tight, dict)
    assert capped_tight["truncated"] is True
    assert capped_tight["config_restored"] is True
    assert capped_tight["restore_errors"] == ["lora.override_duty_cycle: device disconnected"]
    assert len(json.dumps(capped_tight, separators=(",", ":")).encode("utf-8")) <= 180

    # Tail fields (`log_tail`, `stderr_tail`) keep their trailing lines/bytes (the actual tail)
    poll_payload = {
        "job_id": "flash-9",
        "status": "failed",
        "exit_code": 2,
        "log_tail": [f"line-{i:04d} " + ("x" * 120) for i in range(100)]
        + ["FINAL ERROR: flash verify failed"],
        "stderr_tail": ("early noise\n" * 500) + "TAIL_MARKER_END",
    }
    capped_poll = response_guard.cap_payload(poll_payload, max_bytes=3_000)
    assert isinstance(capped_poll, dict)
    assert capped_poll["job_id"] == "flash-9"
    assert capped_poll["status"] == "failed"
    assert capped_poll["exit_code"] == 2
    assert capped_poll["log_tail"][-1] == "FINAL ERROR: flash verify failed"
    assert capped_poll["stderr_tail"].endswith("TAIL_MARKER_END")
    assert len(json.dumps(capped_poll, separators=(",", ":")).encode("utf-8")) <= 3_000


def test_guard_tool_result_leaves_errors_and_exempt_tools_untouched() -> None:
    huge = json.dumps({"rows": ["x" * 1000 for _ in range(50)]})
    err_res = ToolResult(content=[mt.TextContent(type="text", text=huge)], is_error=True)
    assert (
        response_guard.guard_tool_result(err_res, tool_name="get_config", max_bytes=512) is err_res
    )

    ok_res = ToolResult(content=[mt.TextContent(type="text", text=huge)], is_error=False)
    for exempt in ("list_nodes", "query_logs", "query_packets", "query_events", "query_telemetry"):
        assert response_guard.guard_tool_result(ok_res, tool_name=exempt, max_bytes=512) is ok_res


def test_unknown_arguments_fail_before_touching_backend(server, monkeypatch) -> None:
    called = False

    def _boom(*_args, **_kwargs):
        nonlocal called
        called = True
        raise AssertionError("backend should not have been called")

    monkeypatch.setattr(server.devices, "list_devices", _boom)
    monkeypatch.setattr(server.info, "list_nodes", _boom)

    async def _run() -> None:
        async with Client(server.app) as client:
            with pytest.raises(ToolError, match="Unknown argument"):
                await client.call_tool("list_devices", {"bogus_flag": True})
            # Strict argument checking still applies to response-cap-exempt tools
            with pytest.raises(ToolError, match="Unknown argument"):
                await client.call_tool("list_nodes", {"not_a_param": 123})

    asyncio.run(_run())
    assert called is False


def test_e2e_exempt_self_limiting_tools_are_not_truncated(server, monkeypatch) -> None:
    # Large list_nodes (> 40 KB) passes through intact
    many_nodes = [
        {"node_num": i, "user": {"long_name": f"Node-{i:04d}-" + ("a" * 80)}} for i in range(400)
    ]
    monkeypatch.setattr(server.info, "list_nodes", lambda port=None, timeout_s=8.0: many_nodes)

    # Large query_logs (> 40 KB) preserves total_matched / dropped protocol untouched
    big_logs = {
        "lines": [{"ts": float(i), "msg": "L" * 200} for i in range(200)],
        "total_matched": 500,
        "dropped": 300,
        "window": {"start": 1.0, "end": 2.0},
    }
    monkeypatch.setattr(server.log_query, "logs_window", lambda **_kw: big_logs)

    async def _run() -> None:
        async with Client(server.app) as client:
            nodes_res = await client.call_tool("list_nodes", {"limit": 400})
            assert nodes_res.is_error is False
            nodes_text = nodes_res.content[0].text
            assert len(nodes_text.encode("utf-8")) > response_guard.MAX_RESPONSE_BYTES
            nodes_data = json.loads(nodes_text)
            assert nodes_data["total"] == 400
            assert len(nodes_data["nodes"]) == 400

            logs_res = await client.call_tool("query_logs", {})
            assert logs_res.is_error is False
            logs_text = logs_res.content[0].text
            assert len(logs_text.encode("utf-8")) > response_guard.MAX_RESPONSE_BYTES
            logs_data = json.loads(logs_text)
            assert logs_data["total_matched"] == 500
            assert logs_data["dropped"] == 300
            assert len(logs_data["lines"]) == 200

    asyncio.run(_run())


def test_e2e_non_exempt_oversized_tool_is_capped_and_small_nulls_preserved(
    server, monkeypatch
) -> None:
    huge_cfg = {"config": {f"section_{i}": "v" * 400 for i in range(120)}}
    monkeypatch.setattr(server.admin, "get_config", lambda section=None, port=None: huge_cfg)
    monkeypatch.setattr(
        server.info,
        "device_info",
        lambda port=None, timeout_s=8.0: {
            "port": "/dev/ttyACM0",
            "long_name": "Bench",
            "display": None,
        },
    )

    async def _run() -> None:
        async with Client(server.app) as client:
            # Oversized non-exempt response is capped <= MAX_RESPONSE_BYTES
            cfg_res = await client.call_tool("get_config", {})
            assert cfg_res.is_error is False
            cfg_text = cfg_res.content[0].text
            assert len(cfg_text.encode("utf-8")) <= response_guard.MAX_RESPONSE_BYTES
            cfg_data = json.loads(cfg_text)
            assert cfg_data["truncated"] is True

            # Small response keeps explicit None values intact
            info_res = await client.call_tool("get_device_info", {})
            assert info_res.is_error is False
            info_data = json.loads(info_res.content[0].text)
            assert "display" in info_data and info_data["display"] is None

    asyncio.run(_run())
