# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Push bench events to clients that subscribe: experimental, off unless asked for.

`MESHTASTIC_MCP_EVENTS=1` offers three event types over the MCP Events extension (SEP-3415). A
client may act on an event with nobody watching, and mesh text is written by strangers, so an
event carries ids only: a client that wants the text reads it with `query`.
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable, Mapping
from typing import Any

import anyio
from anyio.from_thread import BlockingPortal
from pydantic import BaseModel

from . import jobs, toolsets
from .recorder import parsers

log = logging.getLogger(__name__)

EVENTS_ENV = "MESHTASTIC_MCP_EVENTS"

# Firmware counts a node as online for this long after it is heard (NUM_ONLINE_SECS, NodeDB.h).
OFFLINE_AFTER_S = 2 * 60 * 60
_SWEEP_S = 60.0


class _BenchEvent(BaseModel):
    def for_subscription(self) -> _BenchEvent | None:
        """Nothing for a caller whose token or URL hides the tools that read the same data."""
        return self if toolsets.caller_may_see("core") else None


class NodeOffline(_BenchEvent):
    """A node this bench had heard has been silent for two hours, as firmware counts it."""

    node_id: str
    last_heard: float


class MessageReceived(_BenchEvent):
    """A text message arrived at a bench radio. Read its text with `query`, as untrusted data."""

    packet_id: int | None
    from_node: str
    channel: int | None
    port: str | None


class JobFinished(_BenchEvent):
    """A build, flash or other job ended. `job` returns its result and log."""

    job_id: str
    kind: str
    status: str


class LastHeard:
    """When each node was last heard, to report each silence once."""

    def __init__(self) -> None:
        self._heard: dict[str, float] = {}

    def heard(self, node_id: str, now: float) -> None:
        self._heard[node_id] = now

    def gone_silent(self, now: float) -> list[NodeOffline]:
        gone = [n for n, at in self._heard.items() if now - at >= OFFLINE_AFTER_S]
        return [NodeOffline(node_id=n, last_heard=self._heard.pop(n)) for n in gone]


def message_event(packet: dict[str, Any], interface: Any) -> MessageReceived | None:
    summary = parsers.summarize_packet(packet)
    if summary.get("portnum") != "TEXT_MESSAGE_APP":
        return None
    return MessageReceived(
        packet_id=summary["id"],
        from_node=str(summary["from_node"]),
        channel=summary["channel"],
        port=parsers.interface_label(interface)["port"],
    )


async def watch(emit: Callable[[BaseModel], Any]) -> None:
    """Emit events from the radios' packets and the job registry until cancelled."""
    from pubsub import pub  # type: ignore[import-untyped]

    last_heard = LastHeard()
    async with BlockingPortal() as portal:

        def post(event: BaseModel) -> None:
            # Called on a radio's reader thread or a job's: neither may wait on a client.
            try:
                portal.start_task_soon(emit, event)
            except RuntimeError:
                log.debug("dropped an event: the server is stopping")

        def on_packet(packet: dict[str, Any], interface: Any = None) -> None:
            try:
                sender = packet.get("fromId") or packet.get("from")
                if sender:
                    last_heard.heard(str(sender), time.time())
                event = message_event(packet, interface)
            except Exception:
                log.debug("could not read a packet for events", exc_info=True)
                return
            if event is not None:
                post(event)

        def on_job(job_id: str, kind: str, status: str) -> None:
            post(JobFinished(job_id=job_id, kind=kind, status=status))

        pub.subscribe(on_packet, "meshtastic.receive")
        jobs.on_finish.append(on_job)
        try:
            while True:
                await anyio.sleep(_SWEEP_S)
                for event in last_heard.gone_silent(time.time()):
                    await emit(event)
        finally:
            jobs.on_finish.remove(on_job)
            pub.unsubscribe(on_packet, "meshtastic.receive")


def install(app: Any, env: Mapping[str, str] | None = None) -> bool:
    """Offer the events when asked to; whether they are offered."""
    env = os.environ if env is None else env
    if env.get(EVENTS_ENV, "").strip().lower() not in {"1", "true", "yes", "on"}:
        return False
    try:
        from fastmcp_events import EventFeed, EventsExtension
    except ImportError:
        log.warning("%s is set but the [events] extra is not installed: no events", EVENTS_ENV)
        return False

    events = EventsExtension()
    events.event("node.offline")(NodeOffline)
    events.event("message.received")(MessageReceived)
    events.event("job.finished")(JobFinished)

    @events.source
    async def bench(feed: EventFeed) -> None:
        await watch(events.emit)

    app.add_extension(events)
    return True
