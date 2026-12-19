# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Local-model tools: offload recorder/vision triage to a local GPU backend."""

from __future__ import annotations

import json
import os
from typing import Any, Literal

from fastmcp.exceptions import ToolError

from .. import log_query
from ._app import local_serve_tool, local_tool


@local_serve_tool()
def get_local_model_status() -> dict[str, Any]:
    """Check local model backend (`ollama` or `openai`), reachability, and loaded model lanes."""
    from .. import llama_server, local_model

    return {
        "backend": local_model.backend(),
        "url": (
            local_model.base_url() if local_model.backend() == "openai" else local_model.host()
        ),
        "reachable": local_model.available(),
        "models": local_model.list_models(),
        "lanes": {lane: local_model.model(lane) for lane in ("default", "fast", "vision")},
        "llama_server": llama_server.status(),
    }


@local_tool()
def summarize_recorder_window(
    start: str = "-5m",
    end: str = "now",
    focus: str = "anomalies and errors",
    lane: Literal["default", "fast"] = "default",
) -> dict[str, Any]:
    """Summarize a recorder window locally to save context tokens. Treat output as a draft."""
    from .. import local_model

    logs = log_query.logs_window(start, end, max_lines=200)
    packets = log_query.packets_window(start, end, max=200)
    events = log_query.events_window(start, end, max=100)
    blob = json.dumps(
        {
            "logs": logs.get("lines", logs),
            "packets": packets.get("packets", packets),
            "events": events.get("events", events),
        },
        default=str,
    )[:24000]
    system = (
        "You are a Meshtastic device-log triage assistant. Produce a terse bullet summary "
        "with node ids, portnums, errors, and counts. No preamble."
    )
    prompt = f"Focus on: {focus}\n\nRecorder window {start}..{end}:\n{blob}"
    try:
        summary = local_model.complete(prompt, system=system, lane=lane, num_predict=400)
    except local_model.LocalModelError as exc:
        raise ToolError(str(exc)) from exc
    return {
        "summary": summary,
        "model": local_model.model(lane),
        "counts": {
            "logs": len(logs.get("lines", [])),
            "packets": len(packets.get("packets", [])),
            "events": len(events.get("events", [])),
        },
    }


@local_tool()
def triage_recorder_window(
    start: str = "-2m",
    end: str = "now",
    marker: str = "",
    screenshot: str = "",
) -> dict[str, Any]:
    """Classify an e2e failure window locally (`never_sent`, `sent_not_received`, etc.). Draft."""
    from .. import local_model

    bundle = {
        "window": {"start": start, "end": end},
        "packets": log_query.packets_window(start, end),
        "logs": log_query.logs_window(start, end),
        "events": log_query.events_window(start, end),
    }
    vision = None
    if screenshot:
        q = (
            f"Does the app screen show the message/marker '{marker}'?"
            if marker
            else "Describe what app screen and key content is visible."
        )
        try:
            vision = local_model.vision_assert(screenshot, q)
        except (local_model.LocalModelError, OSError) as exc:
            vision = {"error": str(exc)}
    blob = json.dumps(bundle, default=str)[:20000]
    system = (
        "You triage Meshtastic device<->app e2e failures. Classify into one bucket: "
        "never_sent, sent_not_received, received_not_rendered, rendered_not_asserted, "
        "no_failure. Reply:\nBUCKET: <one>\nWHY: <one line>."
    )
    prompt = (
        f"marker: {marker or '(none)'}\n"
        f"app vision read: {json.dumps(vision) if vision else '(none)'}\n\n"
        f"device window {start}..{end}:\n{blob}"
    )
    try:
        raw = local_model.complete(prompt, system=system, lane="default", num_predict=160)
    except local_model.LocalModelError as exc:
        raise ToolError(str(exc)) from exc
    bucket, why = "unclear", raw.strip()
    for line in raw.splitlines():
        low = line.strip().lower()
        if low.startswith("bucket:"):
            bucket = line.split(":", 1)[1].strip()
        elif low.startswith("why:"):
            why = line.split(":", 1)[1].strip()
    return {
        "bucket": bucket,
        "reasoning": why,
        "vision": vision,
        "counts": {
            "packets": len(bundle["packets"].get("packets", [])),
            "logs": len(bundle["logs"].get("lines", [])),
            "events": len(bundle["events"].get("events", [])),
        },
    }


@local_tool()
def inspect_image_locally(image_path: str, question: str) -> dict[str, Any]:
    """Answer a yes/no question about a local screenshot using an offline multimodal model."""
    from .. import local_model

    try:
        return local_model.vision_assert(image_path, question)
    except (local_model.LocalModelError, OSError) as exc:
        raise ToolError(str(exc)) from exc


@local_serve_tool()
def manage_local_model(
    action: Literal["start", "stop"],
    model_ref: str = "ggml-org/gemma-4-E2B-it-GGUF",
    port: int = 8080,
    install: bool = False,
) -> dict[str, Any]:
    """Start or stop a local `llama-server` backend (`start` uses `model_ref`/`port`/`install`)."""
    from .. import llama_server

    if action == "stop":
        return llama_server.stop()
    if install and not llama_server.available():
        ins = llama_server.install()
        if not ins.get("ok"):
            return {"ok": False, "stage": "install", **ins}
    try:
        result = llama_server.serve(model_ref, port=port)
    except RuntimeError as exc:
        return {"ok": False, "error": str(exc)}
    if result.get("ok"):
        os.environ["MESHTASTIC_MCP_LOCAL_BACKEND"] = "openai"
        os.environ["MESHTASTIC_MCP_LOCAL_BASE_URL"] = result["url"]
    return result
