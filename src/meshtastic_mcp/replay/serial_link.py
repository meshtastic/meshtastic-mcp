# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Serial transport for the replay engine — the session as a radio's serial port.

A real radio with ``serial.enabled`` + ``serial.mode PROTO`` speaks the same
framed protobuf stream on its UART that it speaks on TCP port 4403. This module
gives a :class:`~meshtastic_mcp.replay.engine.ReplaySession` that same shape
without any wires, in two ways:

  - **pty** (:class:`Pty`): the session creates a pseudo-terminal and serves on
    its master side. A client opens the slave path (``/dev/ttys012``) as if it
    were a USB serial radio: ``meshtastic --port /dev/ttys012 --info``.
  - **device** (:func:`open_device`): the session attaches to a tty that already
    exists — an emulator's UART pty (QEMU ``-serial pty``), or a real USB-UART
    adapter wired to a device under test — and is the radio on the far end.

:class:`SerialLink` is the connection object either way. It has the four socket
methods the engine uses (``recv`` / ``sendall`` / ``shutdown`` / ``close``), so
the handshake, stream and injection paths are shared with TCP unchanged.

What a serial line does differently from a socket, and how that is handled:

  - **No connect or disconnect.** The link is "connected" from the moment it is
    open. A client that restarts simply sends a new ``want_config_id``; the
    engine answers each one in full on a serial link (see ``_serve_client``).
  - **No flow control.** A write that makes no progress for ``send_timeout``
    seconds raises ``TimeoutError`` (nobody is reading), which the engine treats
    like a stalled TCP client.
  - **A line speed.** On a pty, ``pace_baud`` spaces writes as a UART at that
    speed would (10 bits a byte), so a client sees a node DB arrive at 38400
    baud and not at memory speed. A real device or an emulated UART paces
    itself, so ``open_device`` only sets the speed.
"""

from __future__ import annotations

import contextlib
import errno
import os
import select
from typing import Any

# POSIX only. Importing this module must still work elsewhere (the engine imports it
# whatever the transport, and the MCP server imports the engine), so the terminal
# modules load here when present and serial mode refuses to start when they are not.
try:
    import termios
    import tty
except ImportError:  # Windows
    termios = None  # type: ignore[assignment]
    tty = None  # type: ignore[assignment]

SUPPORTED = termios is not None


def _require_posix() -> None:
    if not SUPPORTED:
        raise OSError(errno.ENOTSUP, "serial replay needs a POSIX system (Linux, macOS)")


DEFAULT_BAUD = 38400  # the firmware serial module's default (Serial_Baud.BAUD_DEFAULT)
_DEVICE_FALLBACK_BAUD = 115200  # line speed for a device opened with baud=0
_WRITE_CHUNK = 1024


class SerialLink:
    """One serial "connection": socket-shaped I/O over a non-blocking tty fd.

    Does not own ``fd`` unless ``owner`` is given (an object whose ``close()``
    releases it — a ``serial.Serial``). A :class:`Pty` keeps its fds across
    links so its slave path stays valid for the whole session.
    """

    def __init__(
        self,
        fd: int,
        path: str,
        *,
        send_timeout: float = 10.0,
        pace_baud: int = 0,
        owner: Any = None,
    ) -> None:
        self.fd = fd
        self.path = path
        self._send_timeout = send_timeout if send_timeout > 0 else None
        self._pace_baud = pace_baud
        self._owner = owner
        self._shut = False
        self._closed = False
        # shutdown() from another thread wakes a recv() blocked in select().
        self._wake_r, self._wake_w = os.pipe()
        os.set_blocking(self._wake_w, False)

    def recv(self, n: int) -> bytes:
        """Up to ``n`` bytes; blocks. ``b""`` once shut down or the far end is gone."""
        while not self._shut:
            readable, _, _ = select.select([self.fd, self._wake_r], [], [])
            if self._shut or self._wake_r in readable:
                break
            try:
                data = os.read(self.fd, n)
            except BlockingIOError:
                continue
            except OSError as exc:
                # Linux reports a pty whose other side closed as EIO; macOS as EOF.
                if exc.errno in (errno.EIO, errno.EBADF, errno.ENXIO):
                    return b""
                raise
            return data
        return b""

    def _raise_shut(self) -> None:
        raise BrokenPipeError(errno.EPIPE, f"serial link {self.path} is shut down")

    def sendall(self, data: bytes) -> None:
        view = memoryview(data)
        while view:
            if self._shut:
                self._raise_shut()
            # The wake pipe too: shutdown() must end a write that waits on a full line,
            # whatever send_timeout is (0 waits for ever).
            woke, writable, _ = select.select([self._wake_r], [self.fd], [], self._send_timeout)
            if woke or self._shut:
                self._raise_shut()
            if not writable:
                raise TimeoutError(
                    f"serial write to {self.path} made no progress in {self._send_timeout}s"
                )
            try:
                sent = os.write(self.fd, view[:_WRITE_CHUNK])
            except BlockingIOError:
                continue
            view = view[sent:]
        if self._pace_baud > 0:
            # 8N1: 10 bits on the wire per byte. Waited on the wake pipe, so a stop does
            # not sit out the delay (at a low baud a frame takes seconds).
            woke, _, _ = select.select([self._wake_r], [], [], len(data) * 10 / self._pace_baud)
            if woke or self._shut:
                self._raise_shut()

    def shutdown(self, how: int = 0) -> None:
        """End the link from any thread: a blocked ``recv`` returns ``b""``."""
        self._shut = True
        with contextlib.suppress(OSError):
            os.write(self._wake_w, b"x")

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._shut = True
        for fd in (self._wake_r, self._wake_w):
            with contextlib.suppress(OSError):
                os.close(fd)
        if self._owner is not None:
            with contextlib.suppress(Exception):
                self._owner.close()


class Pty:
    """A pseudo-terminal the session owns: it serves on the master, clients open ``path``.

    The slave fd is held open here for the life of the session. Without that, a
    master read reports EOF (macOS) or EIO (Linux) whenever no client has the
    slave open, and the path could not be handed out before a client arrives.
    """

    def __init__(self) -> None:
        _require_posix()
        self.master, self.slave = os.openpty()
        # Binary-clean: no echo, no CR/LF translation, no line buffering.
        tty.setraw(self.slave)
        os.set_blocking(self.master, False)
        self.path = os.ttyname(self.slave)

    def link(self, *, send_timeout: float, pace_baud: int) -> SerialLink:
        return SerialLink(self.master, self.path, send_timeout=send_timeout, pace_baud=pace_baud)

    def discard_unread(self) -> None:
        """Drop what was written and never read, so the next client starts clean."""
        with contextlib.suppress(OSError, termios.error):
            termios.tcflush(self.slave, termios.TCIOFLUSH)

    def close(self) -> None:
        for fd in (self.master, self.slave):
            with contextlib.suppress(OSError):
                os.close(fd)


def open_device(path: str, baud: int, *, send_timeout: float) -> SerialLink:
    """Attach to an existing tty (an emulator's UART pty, a USB-UART adapter) as the radio.

    pyserial does the line setup (raw mode, the speed, including the non-standard
    ones a plain termios call cannot set on macOS); the I/O is :class:`SerialLink`'s.
    The tty is opened exclusively (``flock``), so a second session, or another
    program that also asks for exclusive use, cannot share the line.
    Raises ``OSError`` (``serial.SerialException`` is one) when it cannot be opened.
    """
    _require_posix()
    import serial  # pyserial — a core dependency

    port = serial.Serial(
        path,
        baudrate=baud if baud > 0 else _DEVICE_FALLBACK_BAUD,
        timeout=0,
        write_timeout=0,
        exclusive=True,
    )
    return SerialLink(port.fileno(), path, send_timeout=send_timeout, owner=port)
