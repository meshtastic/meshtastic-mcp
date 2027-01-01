# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Who may call FleetSuite, which can flash and erase every radio on the bench.

On loopback anyone on the host may, so a request must come from and name a loopback host: a web
page that rebinds its own name to 127.0.0.1 does not. On any other address a request needs the bench
token, asked for with HTTP Basic (any user name) so a browser can send it. On both, a page from
another site can neither call the API nor open the socket.
"""

from __future__ import annotations

import base64
import hmac
import ipaddress
import secrets
from typing import Any
from urllib.parse import urlsplit

from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import cookie_parser
from starlette.responses import PlainTextResponse
from starlette.websockets import WebSocketClose

COOKIE = "fleetsuite"


def is_loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _parts(url: str) -> tuple[str, str]:
    """`(netloc, hostname)` of a URL, empty when it does not parse."""
    try:
        parts = urlsplit(url)
        return parts.netloc.lower(), parts.hostname or ""
    except ValueError:
        return "", ""


class Guard:
    def __init__(self, app: Any, token: str | None = None) -> None:
        self._app = app
        self._token = token
        # A browser does not reliably send Basic credentials on a WebSocket; it does send a cookie.
        self._session = secrets.token_urlsafe(32)

    def _knows_token(self, headers: Headers) -> bool:
        kind, _, value = headers.get("authorization", "").partition(" ")
        if kind.lower() == "basic":
            try:
                value = base64.b64decode(value).decode().partition(":")[2]
            except ValueError:
                return False
        elif kind.lower() != "bearer":
            return False
        return hmac.compare_digest(value.encode(), (self._token or "").encode())

    def _refusal(self, scope: Any, headers: Headers) -> tuple[int, str] | None:
        host = headers.get("host", "")
        if self._token is None:
            if not is_loopback((scope.get("client") or ("",))[0]):
                return 403, "FleetSuite without a token answers only this machine"
            if not is_loopback(_parts(f"//{host}")[1]):
                return 421, "FleetSuite answers only to a loopback host name"
        changes = scope["type"] == "websocket" or scope["method"] not in ("GET", "HEAD")
        origin = headers.get("origin")
        foreign = origin is not None and _parts(origin)[0] != host.lower()
        # An <img> or a link sends no Origin, and some GETs open a camera or a serial port.
        elsewhere = headers.get("sec-fetch-site") == "cross-site"
        if (changes and foreign) or (elsewhere and scope["path"].startswith("/api")):
            return 403, "a page from another origin may not do this"
        if self._token is None or self._knows_token(headers):
            return None
        cookie = cookie_parser(headers.get("cookie", "")).get(COOKIE, "")
        if hmac.compare_digest(cookie.encode(), self._session.encode()):
            return None
        return 401, "FleetSuite needs the bench token as the password"

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self._app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        refusal = self._refusal(scope, headers)
        if refusal is not None:
            status, why = refusal
            ask = {"WWW-Authenticate": 'Basic realm="FleetSuite"'} if status == 401 else None
            refuse: Any = PlainTextResponse(why, status_code=status, headers=ask)
            if scope["type"] == "websocket":
                refuse = WebSocketClose(code=1008, reason=why)
            await refuse(scope, receive, send)
            return

        async def remember(message: Any) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message).append(
                    "set-cookie", f"{COOKIE}={self._session}; HttpOnly; SameSite=Strict; Path=/"
                )
            await send(message)

        asked = self._token is not None and self._knows_token(headers)
        await self._app(scope, receive, remember if asked else send)
