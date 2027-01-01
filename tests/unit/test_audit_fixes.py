# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""A flash outlives its server, a canceled query stops, and a LAN bind checks `Host`."""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import tempfile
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


_WRITER = (
    "import os, sys, time\n"
    "with open(sys.argv[1], 'a') as fh:\n"
    "    fh.write(f'{os.getpid()}\\n')\n"
    "    while True:\n"
    "        fh.write('.')\n"
    "        fh.flush()\n"
    "        time.sleep(0.05)\n"
)
_LEADER = (
    "import subprocess, sys, time\n"
    "subprocess.Popen([sys.executable, '-c', sys.argv[2], sys.argv[1]])\n"
    "time.sleep(60)\n"
)


@pytest.mark.skipif(sys.platform == "win32", reason="process groups are POSIX")
def test_a_timed_out_flash_stops_the_flasher_under_it(tmp_path, monkeypatch) -> None:
    spools = tmp_path / "spools"
    spools.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(spools))
    beat = tmp_path / "beat"
    argv = [sys.executable, "-c", _LEADER, str(beat), _WRITER]
    try:
        with jobs.tracking(jobs.Progress()), pytest.raises(subprocess.TimeoutExpired):
            pio._run_capturing(argv, timeout=3)
        written = beat.stat().st_size
        assert written > 0
        time.sleep(0.5)
        assert beat.stat().st_size == written
        assert not list(spools.iterdir())
    finally:
        if beat.exists():
            try:
                os.kill(int(beat.read_text().split("\n", 1)[0]), signal.SIGKILL)
            except (ProcessLookupError, ValueError):
                pass


_SLOW = "SELECT count(*) FROM range(100000) a, range(100000) b WHERE (a.range * b.range) % 7 = 3"


def test_a_canceled_query_stops_before_its_time_limit(tmp_path) -> None:
    cancel = recorder_query.Cancel()
    threading.Timer(0.3, cancel.set).start()
    started = time.monotonic()
    with pytest.raises(recorder_query.QueryError, match="canceled"):
        recorder_query.run(_SLOW, base=tmp_path, timeout_s=20, cancel=cancel)
    assert time.monotonic() - started < 5


def test_a_cancel_that_lands_before_the_statement_starts_still_stops_it(tmp_path) -> None:
    cancel = recorder_query.Cancel()
    cancel.set()
    started = time.monotonic()
    with pytest.raises(recorder_query.QueryError, match="canceled"):
        recorder_query.run(_SLOW, base=tmp_path, timeout_s=20, cancel=cancel)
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
