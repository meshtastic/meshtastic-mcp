# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only
"""Capturing meshtastic-python's stdout in a threaded server, and the serial-held bookkeeping."""

from __future__ import annotations

import sys
import threading
import types

from meshtastic_mcp import backends
from meshtastic_mcp import connection as conn


def _overlap(enter) -> None:
    """Two threads whose captures overlap: A enters, B enters, A leaves, B leaves."""
    a_in, b_in, a_out = threading.Event(), threading.Event(), threading.Event()

    def a() -> None:
        with enter():
            a_in.set()
            b_in.wait(5)
        a_out.set()

    def b() -> None:
        a_in.wait(5)
        with enter():
            b_in.set()
            a_out.wait(5)

    threads = [threading.Thread(target=a), threading.Thread(target=b)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)


def test_overlapping_library_guards_leave_stdout_printing_to_the_real_stream(capsys) -> None:
    _overlap(backends.library_guard)
    print("after")
    assert capsys.readouterr().out == "after\n"


def test_another_threads_print_during_a_capture_goes_to_stderr_not_the_mcp_stream(
    monkeypatch,
) -> None:
    """Regression: another thread's print went to stdout, the MCP stream on stdio, and the proxy
    did `int(write(text))`, so a stream whose write returns None raised TypeError."""
    out: list[str] = []
    got: list[str] = []
    monkeypatch.setattr(sys, "stdout", types.SimpleNamespace(write=out.append, flush=lambda: None))
    monkeypatch.setattr(sys, "stderr", types.SimpleNamespace(write=got.append, flush=lambda: None))
    errors: list[BaseException] = []
    inside, printed = threading.Event(), threading.Event()

    def other() -> None:
        inside.wait(5)
        try:
            print("from the reader thread")
        except TypeError as exc:
            errors.append(exc)
        printed.set()

    t = threading.Thread(target=other)
    t.start()
    with backends.capture_stdout():
        inside.set()
        printed.wait(5)
    t.join(5)
    assert errors == []
    assert "from the reader thread" in "".join(got)
    assert "from the reader thread" not in "".join(out)


def test_each_thread_gets_its_own_refusal_text() -> None:
    seen: dict[str, str] = {}
    barrier = threading.Barrier(2, timeout=5)

    def worker(name: str) -> None:
        try:
            with backends.library_guard():
                barrier.wait()
                print(f"refused by {name}")
                barrier.wait()
                raise SystemExit(1)
        except backends.BackendError as exc:
            seen[name] = str(exc)

    threads = [threading.Thread(target=worker, args=(n,)) for n in ("a", "b")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert "refused by a" in seen["a"] and "refused by b" not in seen["a"]
    assert "refused by b" in seen["b"] and "refused by a" not in seen["b"]


def test_overlapping_connects_leave_stdout_printing_to_the_real_stream(monkeypatch, capsys) -> None:
    from contextlib import contextmanager

    @contextmanager
    def no_iface(*_a, **_k):
        yield object()

    monkeypatch.setattr(conn, "_connect", no_iface)
    _overlap(conn.connect)
    print("after")
    assert capsys.readouterr().out == "after\n"


def test_a_serial_open_forgets_its_radio_even_if_the_port_is_gone_at_close(monkeypatch) -> None:
    unplugged = threading.Event()

    class Iface:
        def __init__(self, devPath, connectNow, noProto, timeout):
            pass

        def close(self) -> None:
            unplugged.set()  # the board is gone by the time the connection closes

    module = types.ModuleType("meshtastic.serial_interface")
    module.SerialInterface = Iface  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "meshtastic.serial_interface", module)
    monkeypatch.setattr(conn, "resolve_port", lambda port: port)
    monkeypatch.setattr(conn, "_serial_held", {})
    monkeypatch.setattr(
        conn,
        "_device_key_or_none",
        lambda port: None if unplugged.is_set() else "usb:10c4:0001@1-2",
    )
    with conn.connect("/dev/ttyFAKE9"):
        assert conn._serial_held == {"usb:10c4:0001@1-2": "/dev/ttyFAKE9"}
    assert conn._serial_held == {}
