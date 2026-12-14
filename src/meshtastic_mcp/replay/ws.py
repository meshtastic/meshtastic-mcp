# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Server side of firmware's WebSocket phone API, for replay sessions.

ESP32 firmware and meshtasticd serve the PhoneAPI at ``/api/v1/ws``: one ``ToRadio`` or
``FromRadio`` protobuf per binary message, with no ``0x94 0xc3`` stream header. A message
over 512 bytes closes with 1009, a newer client replaces the attached one with close code
4001, and text or empty messages are dropped, as meshtasticd does. Plain RFC 6455 over the
session's accepted TCP socket, stdlib only, so the core keeps its light dependency set.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import select
import socket
import struct
import threading
import time

WS_PATH = "/api/v1/ws"
# Firmware's MAX_TO_FROM_RADIO_SIZE.
MAX_MESSAGE = 512
MAX_REQUEST_HEAD = 8192

CLOSE_NORMAL = 1000
CLOSE_GOING_AWAY = 1001
CLOSE_PROTOCOL_ERROR = 1002
CLOSE_TOO_BIG = 1009
CLOSE_REPLACED = 4001

OP_CONT = 0x0
OP_TEXT = 0x1
OP_BINARY = 0x2
OP_CLOSE = 0x8
OP_PING = 0x9
OP_PONG = 0xA

_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class HandshakeError(ConnectionError):
    """The request was not a WebSocket upgrade to ``WS_PATH``; an HTTP error was sent."""


def accept_key(key: str) -> str:
    return base64.b64encode(hashlib.sha1((key + _GUID).encode()).digest()).decode()


def is_upgrade_request(sock: socket.socket, wait: float) -> bool:
    """True when the peer's first bytes are ``GET``, without consuming them.

    A stream-protocol client opens with ``0x94 0xc3`` or ``0xc3`` wake bytes, never ``GET``.
    A peer that sends nothing within `wait` seconds is taken as a stream client.
    """
    deadline = time.monotonic() + wait
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        readable, _, _ = select.select([sock], [], [], remaining)
        if not readable:
            return False
        head = sock.recv(3, socket.MSG_PEEK)
        if not head or not b"GET".startswith(head):
            return False
        if len(head) == 3:
            return True
        time.sleep(0.01)


def _frame(opcode: int, payload: bytes) -> bytes:
    n = len(payload)
    if n < 126:
        head = struct.pack(">BB", 0x80 | opcode, n)
    elif n < 1 << 16:
        head = struct.pack(">BBH", 0x80 | opcode, 126, n)
    else:
        head = struct.pack(">BBQ", 0x80 | opcode, 127, n)
    return head + payload


def _unmask(mask: bytes, data: bytes) -> bytes:
    if not data:
        return data
    reps = (len(data) + 3) // 4
    key = int.from_bytes((mask * reps)[: len(data)], "big")
    return (int.from_bytes(data, "big") ^ key).to_bytes(len(data), "big")


class WebSocketConn:
    """One upgraded client. `send` and `close` are thread-safe; `recv` has one reader."""

    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock
        self._buf = bytearray()
        self._send_lock = threading.Lock()
        self._close_sent = False

    # -- reading --
    def _fill(self, n: int) -> bool:
        while len(self._buf) < n:
            chunk = self.sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                return False
            self._buf.extend(chunk)
        return True

    def _take(self, n: int) -> bytes | None:
        if not self._fill(n):
            return None
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def handshake(self) -> None:
        """Read the HTTP upgrade request and answer 101, or send an HTTP error and raise."""
        while (end := self._buf.find(b"\r\n\r\n")) < 0:
            if len(self._buf) > MAX_REQUEST_HEAD:
                self._reject(431, "Request Header Fields Too Large")
            chunk = self.sock.recv(4096)
            if not chunk:
                raise HandshakeError("client closed during the WebSocket handshake")
            self._buf.extend(chunk)
        head = bytes(self._buf[:end]).decode("latin-1")
        del self._buf[: end + 4]
        lines = head.split("\r\n")
        parts = lines[0].split()
        if len(parts) != 3 or parts[0] != "GET":
            self._reject(400, "Bad Request")
        path = parts[1].split("?", 1)[0]
        if path != WS_PATH:
            self._reject(404, "Not Found", f"no WebSocket at {path}; the API is at {WS_PATH}")
        headers: dict[str, str] = {}
        for line in lines[1:]:
            name, sep, value = line.partition(":")
            if sep:
                headers[name.strip().lower()] = value.strip()

        def tokens(name: str) -> set[str]:
            return {t.strip().lower() for t in headers.get(name, "").split(",")}

        key = headers.get("sec-websocket-key", "")
        if "websocket" not in tokens("upgrade") or "upgrade" not in tokens("connection") or not key:
            self._reject(426, "Upgrade Required", f"{WS_PATH} takes only a WebSocket upgrade")
        if headers.get("sec-websocket-version") != "13":
            self._reject(426, "Upgrade Required", "only WebSocket version 13 is supported")
        self.sock.sendall(
            (
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept_key(key)}\r\n\r\n"
            ).encode()
        )

    def _reject(self, status: int, reason: str, detail: str | None = None) -> None:
        extra = "Upgrade: websocket\r\nSec-WebSocket-Version: 13\r\n" if status == 426 else ""
        with contextlib.suppress(OSError):
            self.sock.sendall(
                f"HTTP/1.1 {status} {reason}\r\n{extra}Content-Length: 0\r\n"
                "Connection: close\r\n\r\n".encode()
            )
        raise HandshakeError(f"WebSocket handshake rejected: {status} {detail or reason}")

    def recv(self) -> bytes | None:
        """Block for the next non-empty binary message; None once the connection closes.

        Answers pings, echoes a close, and closes with 1009 or 1002 on an oversized
        message or a protocol violation.
        """
        msg = bytearray()
        msg_op: int | None = None
        while True:
            head = self._take(2)
            if head is None:
                return None
            b0, b1 = head
            fin, opcode, masked, n = b0 & 0x80, b0 & 0x0F, b1 & 0x80, b1 & 0x7F
            if b0 & 0x70 or not masked:
                return self._fail(CLOSE_PROTOCOL_ERROR)
            if n == 126:
                ext = self._take(2)
                if ext is None:
                    return None
                (n,) = struct.unpack(">H", ext)
            elif n == 127:
                ext = self._take(8)
                if ext is None:
                    return None
                (n,) = struct.unpack(">Q", ext)
            control = opcode >= OP_CLOSE
            if control and (not fin or n > 125):
                return self._fail(CLOSE_PROTOCOL_ERROR)
            if opcode not in (OP_CONT, OP_TEXT, OP_BINARY, OP_CLOSE, OP_PING, OP_PONG):
                return self._fail(CLOSE_PROTOCOL_ERROR)
            if not control:
                if (opcode == OP_CONT) != (msg_op is not None):
                    return self._fail(CLOSE_PROTOCOL_ERROR)
                if len(msg) + n > MAX_MESSAGE:
                    return self._fail(CLOSE_TOO_BIG)
            mask = self._take(4)
            data = self._take(n) if mask is not None else None
            if mask is None or data is None:
                return None
            data = _unmask(mask, data)
            if opcode == OP_CLOSE:
                code = data[:2] if len(data) >= 2 else struct.pack(">H", CLOSE_NORMAL)
                self._send_close_frame(code)
                return None
            if opcode == OP_PING:
                self.send(data, OP_PONG)
                continue
            if opcode == OP_PONG:
                continue
            if msg_op is None:
                msg_op = opcode
            msg.extend(data)
            if not fin:
                continue
            if msg_op == OP_BINARY and msg:
                return bytes(msg)
            msg.clear()
            msg_op = None

    def _fail(self, code: int) -> bytes | None:
        """Close with `code`; returns the None that `recv` reports a closed connection with."""
        self.close(code)
        return None

    # -- writing --
    def send(self, payload: bytes, opcode: int = OP_BINARY) -> None:
        with self._send_lock:
            if self._close_sent:
                raise ConnectionError("WebSocket closed")
            self.sock.sendall(_frame(opcode, payload))

    def _send_close_frame(self, code: bytes) -> None:
        with self._send_lock:
            if self._close_sent:
                return
            self._close_sent = True
            with contextlib.suppress(OSError):
                self.sock.sendall(_frame(OP_CLOSE, code))

    def close(self, code: int, lock_timeout: float = -1) -> None:
        """Send a close frame once; with `lock_timeout`, skip it rather than wait on a send."""
        if not self._send_lock.acquire(timeout=lock_timeout):
            return
        try:
            if self._close_sent:
                return
            self._close_sent = True
            # Firmware's canSend() check: a peer that stopped reading gets no close frame,
            # since the write would block until the send timeout.
            with contextlib.suppress(OSError, ValueError):
                _, writable, _ = select.select([], [self.sock], [], 0)
                if writable:
                    self.sock.sendall(_frame(OP_CLOSE, struct.pack(">H", code)))
        finally:
            self._send_lock.release()
