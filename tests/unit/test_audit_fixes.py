# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""A flash outlives its server, a canceled query stops, and a LAN bind checks `Host`."""

from __future__ import annotations

import asyncio
import sys
import threading
import time

import pytest

from meshtastic_mcp import jobs, pio, recorder_query, serve
from meshtastic_mcp.tools import _shared

_CHILD = (
    "import os, stat; "
    "print(os.getsid(0) == os.getpid(), stat.S_ISREG(os.fstat(1).st_mode)); "
    "print('err', file=__import__('sys').stderr)"
)


def test_a_tracked_run_has_its_own_session_and_no_pipe_to_the_server() -> None:
    seen: list[str] = []
    with jobs.tracking(jobs.Progress()):
        rc, out, err, _ = pio._run_capturing([sys.executable, "-c", _CHILD], line_cb=seen.append)
    assert (rc, out, err) == (0, "True True\n", "err\n")
    assert sorted(seen) == ["True True", "err"]


def test_a_canceled_query_stops_before_its_time_limit(tmp_path) -> None:
    cancel = recorder_query.Cancel()
    threading.Timer(0.3, cancel.set).start()
    slow = "SELECT count(*) FROM range(100000) a, range(100000) b WHERE (a.range * b.range) % 7 = 3"
    started = time.monotonic()
    with pytest.raises(recorder_query.QueryError, match="canceled"):
        recorder_query.run(slow, base=tmp_path, timeout_s=20, cancel=cancel)
    assert time.monotonic() - started < 5


def test_a_canceled_wait_ends_at_once(tmp_path) -> None:
    cancel = recorder_query.Cancel()
    threading.Timer(0.3, cancel.set).start()
    started = time.monotonic()
    with pytest.raises(recorder_query.QueryError, match="canceled"):
        recorder_query.wait_for(
            "packets", "true", base=tmp_path, since=time.time(), timeout_s=30, cancel=cancel
        )
    assert time.monotonic() - started < 5


def test_canceling_the_call_tells_the_worker_thread() -> None:
    started = threading.Event()
    told: list[bool] = []

    def work(cancel: recorder_query.Cancel) -> None:
        started.set()
        told.append(cancel.wait(10))

    async def scenario() -> None:
        task = asyncio.ensure_future(_shared._cancellable(work))
        await asyncio.to_thread(started.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        for _ in range(40):
            if told:
                break
            await asyncio.sleep(0.05)

    asyncio.run(scenario())
    assert told == [True]


def test_a_lan_bind_checks_host_and_origin(monkeypatch) -> None:
    monkeypatch.delenv("FASTMCP_HTTP_HOST_ORIGIN_PROTECTION", raising=False)
    assert serve._guard("192.168.1.10") is True
    assert serve._guard("0.0.0.0") is True
    assert serve._guard("127.0.0.1") is None
    monkeypatch.setenv("FASTMCP_HTTP_HOST_ORIGIN_PROTECTION", "false")
    assert serve._guard("192.168.1.10") is None
