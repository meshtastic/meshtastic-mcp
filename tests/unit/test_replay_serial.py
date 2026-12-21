# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Hardware-free tests for the replay engine's serial transport.

A session with `serial=` is a radio's `serial.mode PROTO` UART without wires:
  1. `serial="pty"` — the session owns a pseudo-terminal; a client opens its
     slave path like a USB serial radio.
  2. `serial=<path>` — the session attaches to an existing tty (an emulator's
     UART pty, a USB-UART adapter) and is the radio on the far end.

Both are exercised with ptys only, so the tier stays portable.
"""

from __future__ import annotations

import contextlib
import os
import select
import struct
import sys
import threading
import time
from collections import Counter

import pytest
from meshtastic.protobuf import mesh_pb2

from meshtastic_mcp.replay import ReplayParams, ReplaySession, SerialOpenError, sim
from meshtastic_mcp.replay.engine import _status_dict

# `tty` pulls in `termios`, which does not exist on Windows. Import it through
# importorskip so collection skips this POSIX-only module instead of erroring
# before any skip marker can apply (`pytest tests/unit` must run on Windows).
tty = pytest.importorskip("tty")


class _Tty:
    """The client's end of a serial line, as a fd with a read deadline."""

    def __init__(self, fd: int) -> None:
        self.fd = fd

    @classmethod
    def open(cls, path: str) -> _Tty:
        fd = os.open(path, os.O_RDWR | os.O_NOCTTY)
        tty.setraw(fd)
        return cls(fd)

    def read(self, n: int, timeout: float = 5.0) -> bytes:
        buf = b""
        deadline = time.time() + timeout
        while len(buf) < n:
            left = deadline - time.time()
            if left <= 0 or not select.select([self.fd], [], [], left)[0]:
                raise TimeoutError(f"serial read: {len(buf)}/{n} bytes in {timeout}s")
            chunk = os.read(self.fd, n - len(buf))
            if not chunk:
                raise EOFError("serial line closed")
            buf += chunk
        return buf

    def write(self, data: bytes) -> None:
        os.write(self.fd, data)

    def send(self, **kw) -> None:
        payload = mesh_pb2.ToRadio(**kw).SerializeToString()
        self.write(bytes([0x94, 0xC3]) + struct.pack(">H", len(payload)) + payload)

    def frame(self, timeout: float = 5.0) -> mesh_pb2.FromRadio:
        state = 0
        while True:
            x = self.read(1, timeout)[0]
            if state == 0 and x == 0x94:
                state = 1
            elif state == 1 and x == 0xC3:
                break
            else:
                state = 1 if x == 0x94 else 0
        (length,) = struct.unpack(">H", self.read(2, timeout))
        fr = mesh_pb2.FromRadio()
        fr.ParseFromString(self.read(length, timeout))
        return fr

    def sync(self, nonce: int, timeout: float = 10.0) -> Counter:
        """want_config, then count frame kinds up to its config_complete_id."""
        self.send(want_config_id=nonce)
        kinds: Counter = Counter()
        deadline = time.time() + timeout
        while time.time() < deadline:
            fr = self.frame()
            kind = fr.WhichOneof("payload_variant")
            kinds[kind] += 1
            if kind == "config_complete_id" and fr.config_complete_id == nonce:
                return kinds
        raise TimeoutError(f"no config_complete_id for {nonce}; saw {dict(kinds)}")

    def close(self) -> None:
        os.close(self.fd)


def _capture(nodes: int = 25):
    return sim.generate(nodes=nodes, days=1, seed=21, start=1_700_000_000)


def _wait(predicate, timeout: float = 5.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def test_pty_session_handshakes_and_streams():
    cap = _capture()
    sess = ReplaySession(
        "pty", cap, ReplayParams(serial="pty", serial_baud=0, rate=300, node_delay=0)
    )
    sess.start()
    try:
        st = _status_dict(sess)
        assert st["serial"]["mode"] == "pty"
        path = st["serial"]["path"]
        assert os.path.exists(path)
        assert st["connect"] == [path]
        assert st["listen"] == f"serial:{path}"
        assert st["mdns"] is None  # nothing to advertise on a serial line
        assert st["connected"] is True  # a line is "connected" while it is open

        client = _Tty.open(path)
        kinds = client.sync(0x1234ABCD)
        assert kinds["my_info"] == 1
        assert kinds["node_info"] >= len(cap.nodes)
        assert kinds["channel"] == 8
        # ...and the packet stream follows the handshake
        streamed = 0
        t0 = time.time()
        while streamed < 20 and time.time() - t0 < 5:
            streamed += client.frame().WhichOneof("payload_variant") == "packet"
        assert streamed == 20
        client.close()
    finally:
        sess.stop()
    assert _wait(lambda: sess.state.ended)


def test_restarted_client_gets_full_config_again_on_the_same_line():
    """No disconnect exists on a serial line: an app that restarts sends a new
    want_config on the same link and must get my_info and the config again
    (over TCP the config phase is once per connection)."""
    sess = ReplaySession(
        "again", _capture(), ReplayParams(serial="pty", serial_baud=0, rate=1, node_delay=0)
    )
    sess.start()
    try:
        client = _Tty.open(_status_dict(sess)["serial"]["path"])
        first = client.sync(111_111)
        second = client.sync(222_222)
        for kinds in (first, second):
            assert kinds["my_info"] == 1
            assert kinds["metadata"] == 1
            assert kinds["channel"] == 8
            assert kinds["node_info"] >= 25
        client.close()
    finally:
        sess.stop()


def test_noise_before_a_frame_is_skipped():
    """A UART that carried a boot log (or the client lib's wake bytes) before the
    first frame: the reader resyncs on the start bytes."""
    sess = ReplaySession(
        "noise", _capture(), ReplayParams(serial="pty", serial_baud=0, rate=1, node_delay=0)
    )
    sess.start()
    try:
        client = _Tty.open(_status_dict(sess)["serial"]["path"])
        client.write(b"1234 [I][Loader] Starting Meshtastic\r\n" + b"\xc3" * 32 + b"\x94")
        assert client.sync(424_242)["my_info"] == 1
        client.close()
    finally:
        sess.stop()


def test_device_session_attaches_to_an_existing_tty():
    """`serial=<path>`: the far end's pty exists already (as QEMU's `-serial pty`
    does), and the session is the radio on it."""
    master, slave = os.openpty()  # the "emulator": it holds the master
    path = os.ttyname(slave)
    os.close(slave)
    cap = _capture()
    sess = ReplaySession("dev", cap, ReplayParams(serial=path, rate=300, node_delay=0))
    sess.start()
    try:
        st = _status_dict(sess)
        assert st["serial"] == {"mode": "device", "path": path, "baud": 38400}
        uart = _Tty(master)
        kinds = uart.sync(987_654)
        assert kinds["my_info"] == 1
        assert kinds["node_info"] >= len(cap.nodes)
    finally:
        sess.stop()
        os.close(master)
    assert _wait(lambda: sess.state.ended)


def test_device_that_goes_away_ends_the_session_without_loop():
    master, slave = os.openpty()
    path = os.ttyname(slave)
    os.close(slave)
    sess = ReplaySession("gone", _capture(), ReplayParams(serial=path, node_delay=0))
    sess.start()
    try:
        assert sess.state.connected
        os.close(master)  # the emulator exits
        assert _wait(lambda: sess.state.ended)
        assert sess.state.connected is False
    finally:
        sess.stop()


def test_device_that_goes_away_is_reopened_with_loop(tmp_path):
    """With `loop`, a session outlives its emulator: the path (a stable symlink, as
    emulators give their UART ptys) is opened again once a new pty is behind it."""
    link = tmp_path / "uart.tty"
    master, slave = os.openpty()
    os.symlink(os.ttyname(slave), link)
    os.close(slave)
    sess = ReplaySession(
        "reopen", _capture(), ReplayParams(serial=str(link), rate=300, node_delay=0, loop=True)
    )
    sess.start()
    try:
        assert _Tty(master).sync(1001)["my_info"] == 1
        os.close(master)
        link.unlink()
        assert _wait(lambda: not sess.state.connected)
        time.sleep(1.2)  # at least one failed reopen
        assert sess.state.ended is False
        assert sess.state.error  # says why it is not connected

        master, slave = os.openpty()  # the emulator is started again
        os.symlink(os.ttyname(slave), link)
        os.close(slave)
        assert _wait(lambda: sess.state.connected, timeout=5)
        assert _Tty(master).sync(1002)["my_info"] == 1
    finally:
        sess.stop()
        os.close(master)
    assert _wait(lambda: sess.state.ended)


def test_unopenable_serial_path_fails_start(tmp_path):
    sess = ReplaySession("bad", _capture(), ReplayParams(serial=str(tmp_path / "no-such-tty")))
    with pytest.raises(SerialOpenError, match="no-such-tty"):
        sess.start()


def test_negative_serial_baud_is_rejected():
    sess = ReplaySession("neg", _capture(), ReplayParams(serial="pty", serial_baud=-1))
    with pytest.raises(ValueError, match="serial_baud"):
        sess.start()


def test_stalled_reader_is_severed_and_the_pty_serves_again_with_loop():
    """Nobody reading (the app exited mid-stream): writes stall, the link is
    severed after `send_timeout`, and with `loop` the same pty serves the next
    client from a clean line."""
    sess = ReplaySession(
        "stall",
        _capture(),
        ReplayParams(
            serial="pty", serial_baud=0, rate=2000, node_delay=0, loop=True, send_timeout=0.3
        ),
    )
    drops: list[str | None] = []
    log_event = sess._log_event

    def spy(kind: str, **fields) -> None:
        if kind == "client_disconnected":
            drops.append(fields.get("error"))
        log_event(kind, **fields)

    sess._log_event = spy  # type: ignore[method-assign]
    sess.start()
    try:
        path = _status_dict(sess)["serial"]["path"]
        first = _Tty.open(path)
        first.send(want_config_id=555)
        first.frame()
        first.close()  # ...and never reads again
        # output fills the pty, a write stalls, and the link is dropped with the reason;
        # where it stalls (the node DB or the stream) depends on the OS's pty buffer
        assert _wait(lambda: bool(drops), timeout=10)
        assert "no progress" in (drops[0] or "")
        assert sess.state.ended is False
        assert _status_dict(sess)["serial"]["path"] == path  # same tty for the next client
        assert _wait(lambda: sess.state.connected)
        second = _Tty.open(path)
        # stale output of the dropped link was discarded: the first frame is this sync's
        second.send(want_config_id=556)
        assert second.frame().WhichOneof("payload_variant") == "my_info"
        second.close()
    finally:
        sess.stop()


def test_pty_writes_are_paced_at_the_baud_rate():
    sess = ReplaySession(
        "pace", _capture(), ReplayParams(serial="pty", serial_baud=19200, rate=1, node_delay=0)
    )
    sess.start()
    try:
        client = _Tty.open(_status_dict(sess)["serial"]["path"])
        client.send(want_config_id=777)
        t0 = time.time()
        got = len(client.read(1920, timeout=10))  # one second of line time at 19200 8N1
        elapsed = time.time() - t0
        assert got == 1920
        assert 0.6 < elapsed < 3.0, f"1920 bytes at 19200 baud took {elapsed:.2f}s"
        client.close()
    finally:
        sess.stop()


def test_cli_replay_serial_args_reach_the_session():
    import argparse

    from meshtastic_mcp.__main__ import _build_replay_session

    args = argparse.Namespace(
        source="meshcon",
        host="127.0.0.1",
        port=0,
        rate=None,
        duration=None,
        speed=1.0,
        loop=True,
        nodes=10,
        days=1,
        seed=3,
        profile=None,
        fuzz=None,
        edition="VANILLA",
        firmware_version=None,
        announce_interval=0.0,
        stats_interval=5.0,
        dupe_every=0,
        node_delay=0.0,
        no_mdns=False,
        local_metrics_interval=300.0,
        status_interval=30.0,
        serial="/dev/ttys099",
        serial_baud=115200,
        canned_messages="On my way|At camp",
    )
    sess = _build_replay_session(args)
    assert sess.params.canned_messages == "On my way|At camp"
    assert sess.params.serial == "/dev/ttys099"
    assert sess.params.serial_baud == 115200


def test_mcp_sim_start_serial_pty_and_bad_path(tmp_path):
    from meshtastic_mcp.tools import replay as tools_replay

    sim = getattr(tools_replay.sim, "fn", tools_replay.sim)
    out = sim(
        action="start", source="meshcon", sim_nodes=10, sim_days=1, serial="pty", serial_baud=0
    )
    try:
        assert out["serial"]["mode"] == "pty"
        assert os.path.exists(out["serial"]["path"])
    finally:
        sim(action="stop", session_id=out["id"])
    from fastmcp.exceptions import ToolError

    with pytest.raises(ToolError, match="cannot open serial"):
        sim(
            action="start",
            source="meshcon",
            sim_nodes=10,
            sim_days=1,
            serial=str(tmp_path / "nope"),
        )


def _first_packet(client: _Tty, portnum: int, timeout: float = 5.0) -> mesh_pb2.MeshPacket:
    deadline = time.time() + timeout
    while time.time() < deadline:
        fr = client.frame()
        if fr.WhichOneof("payload_variant") == "packet" and fr.packet.decoded.portnum == portnum:
            return fr.packet
    raise TimeoutError(f"no packet on portnum {portnum}")


def test_canned_messages_request_is_answered():
    """A client with a canned-message picker asks the radio for its list."""
    from meshtastic.protobuf import admin_pb2, portnums_pb2

    sess = ReplaySession(
        "canned",
        _capture(),
        ReplayParams(
            serial="pty", serial_baud=0, rate=1, node_delay=0, canned_messages="On my way|At camp"
        ),
    )
    sess.start()
    try:
        client = _Tty.open(_status_dict(sess)["serial"]["path"])
        client.sync(31337)
        mp = mesh_pb2.MeshPacket(to=sess.params.observer_num, id=0x51)
        mp.decoded.portnum = portnums_pb2.PortNum.ADMIN_APP
        mp.decoded.want_response = True
        # the two bytes a small client hand-encodes: field 10, varint true
        mp.decoded.payload = bytes([0x50, 0x01])
        client.send(packet=mp)
        answer = _first_packet(client, portnums_pb2.PortNum.ADMIN_APP)
        admin = admin_pb2.AdminMessage()
        admin.ParseFromString(answer.decoded.payload)
        assert admin.get_canned_message_module_messages_response == "On my way|At camp"
        assert answer.decoded.request_id == 0x51
        client.close()
    finally:
        sess.stop()


def test_sent_text_is_acked_like_firmware_does():
    """A want_ack text gets a ROUTING_APP ack for its id: from the addressee when it
    was direct, from the radio itself (the implicit ack) when it was a broadcast."""
    from meshtastic.protobuf import portnums_pb2

    cap = _capture()
    sess = ReplaySession(
        "ack", cap, ReplayParams(serial="pty", serial_baud=0, rate=1, node_delay=0)
    )
    sess.start()
    try:
        client = _Tty.open(_status_dict(sess)["serial"]["path"])
        client.sync(4242)
        somebody = cap.nodes[3].num
        for to, acker, pid in (
            (0xFFFFFFFF, sess.params.observer_num, 0x1001),
            (somebody, somebody, 0x1002),
        ):
            mp = mesh_pb2.MeshPacket(to=to, id=pid, want_ack=True, channel=0)
            mp.decoded.portnum = portnums_pb2.PortNum.TEXT_MESSAGE_APP
            mp.decoded.payload = b"Ok"
            client.send(packet=mp)
            ack = _first_packet(client, portnums_pb2.PortNum.ROUTING_APP)
            assert ack.decoded.request_id == pid
            assert getattr(ack, "from") == acker
            routing = mesh_pb2.Routing()
            routing.ParseFromString(ack.decoded.payload)
            assert routing.error_reason == mesh_pb2.Routing.Error.NONE
        # no ack was asked for: none comes
        quiet = mesh_pb2.MeshPacket(to=0xFFFFFFFF, id=0x1003)
        quiet.decoded.portnum = portnums_pb2.PortNum.TEXT_MESSAGE_APP
        quiet.decoded.payload = b"Hi"
        client.send(packet=quiet)
        with pytest.raises(TimeoutError):
            _first_packet(client, portnums_pb2.PortNum.ROUTING_APP, timeout=1.0)
        client.close()
    finally:
        sess.stop()


def test_add_contact_is_taken_and_logged():
    """A client that read a contact link (QR code, NFC tag) hands the radio a SharedContact."""
    from meshtastic.protobuf import admin_pb2, portnums_pb2

    sess = ReplaySession(
        "contact", _capture(), ReplayParams(serial="pty", serial_baud=0, rate=1, node_delay=0)
    )
    events: list[tuple[str, dict]] = []
    real_log = sess._log_event

    def spy(kind: str, **fields):
        events.append((kind, fields))
        real_log(kind, **fields)

    sess._log_event = spy  # type: ignore[method-assign]
    sess.start()
    try:
        client = _Tty.open(_status_dict(sess)["serial"]["path"])
        client.sync(31337)
        contact = admin_pb2.SharedContact(node_num=0x0BADCAFE)
        contact.user.id = "!0badcafe"
        contact.user.long_name = "Trail Angel"
        contact.user.short_name = "TRLA"
        contact.user.public_key = bytes(range(1, 33))
        raw = contact.SerializeToString()
        mp = mesh_pb2.MeshPacket(to=sess.params.observer_num, id=0x66)
        mp.decoded.portnum = portnums_pb2.PortNum.ADMIN_APP
        # as a small client hand-encodes it: field 66, length-delimited, then the contact
        mp.decoded.payload = bytes([0x92, 0x04, len(raw)]) + raw
        client.send(packet=mp)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not any(k == "contact_added" for k, _ in events):
            time.sleep(0.02)
        added = [f for k, f in events if k == "contact_added"]
        assert added == [
            {
                "node": "!0badcafe",
                "long_name": "Trail Angel",
                "short_name": "TRLA",
                "has_public_key": True,
            }
        ]
        client.close()
    finally:
        sess.stop()


def test_set_time_only_is_taken_and_logged():
    """A client with a clock gives it to the radio after connecting, as a phone does."""
    from meshtastic.protobuf import portnums_pb2

    sess = ReplaySession(
        "time", _capture(), ReplayParams(serial="pty", serial_baud=0, rate=1, node_delay=0)
    )
    events: list[tuple[str, dict]] = []
    real_log = sess._log_event

    def spy(kind: str, **fields):
        events.append((kind, fields))
        real_log(kind, **fields)

    sess._log_event = spy  # type: ignore[method-assign]
    sess.start()
    try:
        client = _Tty.open(_status_dict(sess)["serial"]["path"])
        client.sync(31337)
        now = int(time.time())
        mp = mesh_pb2.MeshPacket(to=sess.params.observer_num, id=0x43)
        mp.decoded.portnum = portnums_pb2.PortNum.ADMIN_APP
        # as a small client hand-encodes it: field 43, fixed32, little-endian
        mp.decoded.payload = bytes([0xDD, 0x02]) + struct.pack("<I", now)
        client.send(packet=mp)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not any(k == "time_set" for k, _ in events):
            time.sleep(0.02)
        (fields,) = [f for k, f in events if k == "time_set"]
        assert fields["epoch"] == now
        assert abs(fields["seconds_from_now"]) <= 5
        client.close()
    finally:
        sess.stop()


# ── review follow-ups (PR #255) ──────────────────────────────────────────────


def _spy(sess: ReplaySession) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    real_log = sess._log_event

    def spy(kind: str, **fields):
        events.append((kind, fields))
        real_log(kind, **fields)

    sess._log_event = spy  # type: ignore[method-assign]
    return events


def test_shutdown_ends_a_write_blocked_on_a_full_line():
    """send_timeout=0 waits for ever on a line nobody reads; a stop must still end it."""
    import threading

    from meshtastic_mcp.replay.serial_link import Pty

    pty = Pty()
    link = pty.link(send_timeout=0, pace_baud=0)
    raised: list[BaseException] = []

    def write() -> None:
        try:
            link.sendall(b"x" * 1_000_000)  # far more than a pty buffers
        except BaseException as exc:  # recorded for the assert
            raised.append(exc)

    t = threading.Thread(target=write, daemon=True)
    t.start()
    time.sleep(0.3)
    assert t.is_alive()  # blocked: the line is full
    link.shutdown()
    t.join(timeout=2)
    try:
        assert not t.is_alive()
        assert isinstance(raised[0], BrokenPipeError)
    finally:
        link.close()
        pty.close()


def test_shutdown_ends_the_pacing_delay():
    """At 1 baud a 10-byte frame is 100 s of line time; a stop does not sit it out."""
    import threading

    from meshtastic_mcp.replay.serial_link import Pty

    pty = Pty()
    link = pty.link(send_timeout=5, pace_baud=1)
    raised: list[BaseException] = []

    def write() -> None:
        try:
            link.sendall(b"0123456789")
        except BaseException as exc:
            raised.append(exc)

    t = threading.Thread(target=write, daemon=True)
    t.start()
    time.sleep(0.2)
    t0 = time.time()
    link.shutdown()
    t.join(timeout=2)
    try:
        assert not t.is_alive()
        assert time.time() - t0 < 1.0
        assert isinstance(raised[0], BrokenPipeError)
    finally:
        link.close()
        pty.close()


def test_replay_imports_without_termios_and_serial_refuses():
    """Windows has no termios: the replay package (and so the MCP server) must still
    import, TCP replay is unaffected, and serial mode fails start() with a clear error."""
    import subprocess

    code = (
        "import sys\n"
        # pyserial and meshtastic load first: on Windows pyserial has its own backend,
        # so only this package's use of termios is what is being taken away.
        "import serial, meshtastic\n"
        "sys.modules['termios'] = None\n"
        "sys.modules['tty'] = None\n"
        "from meshtastic_mcp.replay import ReplayParams, ReplaySession, SerialOpenError, sim\n"
        "from meshtastic_mcp.replay import serial_link\n"
        "assert serial_link.SUPPORTED is False\n"
        "cap = sim.generate(nodes=3, days=1, seed=1, start=1_700_000_000)\n"
        "try:\n"
        "    ReplaySession('w', cap, ReplayParams(serial='pty')).start()\n"
        "except SerialOpenError as e:\n"
        "    assert 'POSIX' in str(e), e\n"
        "else:\n"
        "    raise SystemExit('serial start did not fail')\n"
        "print('ok')\n"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "ok"


def test_synced_says_a_client_completed_a_handshake():
    """On a serial line `connected` is only an open line; `synced` is a client that synced."""
    sess = ReplaySession(
        "sync", _capture(), ReplayParams(serial="pty", serial_baud=0, rate=1, node_delay=0)
    )
    sess.start()
    try:
        st = _status_dict(sess)
        assert st["connected"] is True
        assert st["synced"] is False  # nobody has said a word on the line yet
        client = _Tty.open(st["serial"]["path"])
        client.sync(0x5150)
        assert _wait(lambda: _status_dict(sess)["synced"])
        assert sess.inject([mesh_pb2.MeshPacket()]) == 1
        client.close()
    finally:
        sess.stop()


def test_unknown_channel_role_is_refused_and_the_session_carries_on():
    from meshtastic.protobuf import admin_pb2, portnums_pb2

    sess = ReplaySession(
        "role", _capture(), ReplayParams(serial="pty", serial_baud=0, rate=1, node_delay=0)
    )
    events = _spy(sess)
    sess.start()
    try:
        client = _Tty.open(_status_dict(sess)["serial"]["path"])
        client.sync(4242)
        req = admin_pb2.AdminMessage()
        req.set_channel.index = 1
        req.set_channel.role = 99  # parses; has no name
        mp = mesh_pb2.MeshPacket(to=sess.params.observer_num, id=0x99)
        mp.decoded.portnum = portnums_pb2.PortNum.ADMIN_APP
        mp.decoded.payload = req.SerializeToString()
        client.send(packet=mp)
        assert _wait(lambda: any(k == "channel_set_refused" for k, _ in events))
        assert [f for k, f in events if k == "channel_set_refused"] == [{"index": 1, "role": 99}]
        assert 1 not in sess._channel_overrides
        assert client.sync(4243)["my_info"] == 1  # still serving
        client.close()
    finally:
        sess.stop()


def test_a_slot_the_client_disabled_carries_no_traffic():
    from meshtastic.protobuf import channel_pb2

    cap = _capture()
    sess = ReplaySession("off", cap, ReplayParams(serial="pty", serial_baud=0))
    name = cap.channels[0]
    assert sess._slot(name) == 0
    sess._channel_overrides[0] = channel_pb2.Channel(
        index=0, role=channel_pb2.Channel.Role.DISABLED
    )
    assert sess._slot(name) is None
    renamed = channel_pb2.Channel(index=0, role=channel_pb2.Channel.Role.PRIMARY)
    renamed.settings.name = "Other"
    sess._channel_overrides[0] = renamed
    assert sess._slot(name) == 0  # renamed, still the slot's traffic


def test_an_existing_tty_is_served_by_one_session_at_a_time(tmp_path):
    from meshtastic_mcp.replay.engine import ReplayManager

    master, slave = os.openpty()
    path = os.ttyname(slave)
    os.close(slave)
    link = tmp_path / "uart.tty"
    os.symlink(path, link)
    mgr = ReplayManager()
    try:
        first = mgr.start(_capture(), ReplayParams(serial=path, node_delay=0))
        assert first["serial"]["path"] == path
        # the same tty, by another name: refused, naming who holds it
        with pytest.raises(SerialOpenError, match=first["id"]):
            mgr.start(_capture(), ReplayParams(serial=str(link), node_delay=0))
        mgr.stop(first["id"])
        second = mgr.start(_capture(), ReplayParams(serial=str(link), node_delay=0))
        assert second["id"] != first["id"]
    finally:
        mgr.stop()
        os.close(master)


def test_a_reconnect_restarts_a_finished_stream():
    """A non-loop stream ends and its thread exits, but the line stays open with
    `hold`. A client that reconnects with a new want_config must get a fresh
    stream — the restart is keyed on the stream thread's liveness, not a flag
    that, once set, never let another stream start."""
    cap = _capture(nodes=4)
    sess = ReplaySession(
        "restream",
        cap,
        ReplayParams(serial="pty", serial_baud=0, rate=2000, node_delay=0, loop=False, hold=True),
    )
    sess.start()
    client = None
    try:
        client = _Tty.open(_status_dict(sess)["serial"]["path"])
        client.sync(1)
        # Keep reading so the finite pass can finish (an unread line stalls).
        deadline = time.time() + 15
        while not sess.state.pass_complete and time.time() < deadline:
            with contextlib.suppress(TimeoutError):
                client.frame(timeout=1.0)
        assert sess.state.pass_complete
        assert sess.state.ended is False  # `hold` keeps the line open
        # The stream thread is gone...
        assert _wait(
            lambda: (
                not any(
                    t.name == f"replay-stream-{sess.state.id}" and t.is_alive()
                    for t in threading.enumerate()
                )
            )
        )
        # ...so a reconnect must start a new one and packets must flow again.
        client.sync(2)
        streamed = 0
        t0 = time.time()
        while streamed < 5 and time.time() - t0 < 10:
            streamed += client.frame().WhichOneof("payload_variant") == "packet"
        assert streamed >= 5
    finally:
        if client is not None:
            client.close()
        sess.stop()


def test_stop_releases_the_serial_line_before_it_returns(tmp_path):
    """stop() must not return until the worker has closed the exclusive tty, or a
    replacement session on the same path races that close and fails to open."""
    from meshtastic_mcp.replay.engine import ReplayManager

    master, slave = os.openpty()
    path = os.ttyname(slave)
    os.close(slave)
    mgr = ReplayManager()
    try:
        started = mgr.start(_capture(), ReplayParams(serial=path, node_delay=0))
        worker = mgr._sessions[started["id"]].state.thread
        mgr.stop(started["id"])
        # The worker has fully unwound — and so released the port — before stop
        # returned, so the same line opens again at once with no race.
        assert worker is not None and not worker.is_alive()
        again = mgr.start(_capture(), ReplayParams(serial=path, node_delay=0))
        assert again["id"] != started["id"]
    finally:
        mgr.stop()
        os.close(master)


def test_injector_workers_do_not_accumulate_across_reconnects(tmp_path):
    """Each serial reconnect starts a fresh pair of injector workers; the previous
    connection's pair must end with it (its cancel is set), not linger on the
    queue until the session stops and pile up one pair per reconnect."""
    link = tmp_path / "uart.tty"

    def fresh_pty() -> int:
        master, slave = os.openpty()
        if link.exists():
            link.unlink()
        os.symlink(os.ttyname(slave), link)
        os.close(slave)
        return master

    def live_injectors(sid: str) -> int:
        want = {f"replay-inject-{sid}", f"replay-inject-fr-{sid}"}
        return sum(1 for t in threading.enumerate() if t.is_alive() and t.name in want)

    master = fresh_pty()
    sess = ReplaySession(
        "injacc", _capture(), ReplayParams(serial=str(link), rate=300, node_delay=0, loop=True)
    )
    sess.start()
    try:
        for nonce in range(1, 5):
            assert _wait(lambda: sess.state.connected, timeout=5)
            assert _Tty(master).sync(nonce)["my_info"] == 1
            os.close(master)  # the client goes away
            link.unlink()
            assert _wait(lambda: not sess.state.connected, timeout=5)
            master = fresh_pty()  # it comes back
        # However many reconnects, only the current connection's pair is live.
        assert _wait(lambda: live_injectors(sess.state.id) <= 2, timeout=5)
    finally:
        sess.stop()
        os.close(master)
