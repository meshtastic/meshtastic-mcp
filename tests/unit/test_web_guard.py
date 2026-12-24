# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only
"""FleetSuite's own check on who may call it."""

from __future__ import annotations

import sys

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("aiosqlite")

from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route, WebSocketRoute
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from meshtastic_mcp.web.app import create_app
from meshtastic_mcp.web.guard import Guard

TOKEN = "t" * 40
LOCAL = "http://127.0.0.1:8766"
LAN = "http://192.168.1.10:8766"


async def _ok(request):
    return PlainTextResponse("ok")


async def _ws(websocket):
    await websocket.accept()
    await websocket.close()


def _client(base_url: str, token: str | None = None, peer: str = "127.0.0.1") -> TestClient:
    app = Starlette(
        routes=[Route("/api/x", _ok, methods=["GET", "POST"]), WebSocketRoute("/ws", _ws)]
    )
    app.add_middleware(Guard, token=token)
    return TestClient(app, base_url=base_url, client=(peer, 50000))


def _socket_opens(client: TestClient, **headers: str) -> bool:
    try:
        with client.websocket_connect(
            f"ws://{client.base_url.netloc.decode()}/ws", headers=headers
        ):
            return True
    except WebSocketDisconnect as exc:
        assert exc.code == 1008
        return False


def test_fleetsuite_itself_refuses_a_foreign_page() -> None:
    client = TestClient(create_app(), base_url=LOCAL, client=("127.0.0.1", 50000))
    refused = client.post("/api/tests/start", headers={"origin": "https://evil.example"})
    assert refused.status_code == 403
    assert TestClient(create_app(TOKEN), base_url=LAN).get("/api/firmware").status_code == 401


def test_without_a_token_another_machine_is_refused_whatever_host_it_names() -> None:
    assert _client(LOCAL, peer="192.168.1.20").post("/api/x").status_code == 403


def test_another_site_cannot_reach_the_api_with_an_image() -> None:
    client = _client(LOCAL)
    assert client.get("/api/x", headers={"sec-fetch-site": "cross-site"}).status_code == 403
    assert client.get("/api/x", headers={"sec-fetch-site": "same-origin"}).status_code == 200


def test_on_loopback_only_its_own_page_may_change_anything_or_open_the_socket() -> None:
    client = _client(LOCAL)
    for origin in ("https://evil.example", "null", "http://127.0.0.1:9999"):
        assert client.post("/api/x", headers={"origin": origin}).status_code == 403
        assert not _socket_opens(client, origin=origin)
    assert client.post("/api/x", headers={"origin": LOCAL}).status_code == 200
    assert client.post("/api/x").status_code == 200  # curl and scripts send no Origin
    assert _socket_opens(client, origin=LOCAL)


def test_a_name_rebound_to_loopback_is_refused() -> None:
    assert _client("http://evil.example:8766").get("/api/x").status_code == 421
    for local in ("http://localhost:8766", "http://[::1]:8766"):
        assert _client(local).get("/api/x").status_code == 200


def test_on_the_lan_the_token_opens_the_page_and_then_its_socket() -> None:
    client = _client(LAN, TOKEN)
    asked = client.get("/api/x")
    assert asked.status_code == 401 and asked.headers["www-authenticate"].startswith("Basic")
    assert client.get("/api/x", auth=("bench", "wrong")).status_code == 401
    assert client.get("/api/x", headers={"authorization": "Basic !"}).status_code == 401
    assert client.get("/api/x", headers={"cookie": "fleetsuite=guess"}).status_code == 401
    assert not _socket_opens(client, origin=LAN)
    assert client.get("/api/x", auth=("bench", TOKEN)).status_code == 200
    assert TOKEN not in str(client.cookies)
    assert _socket_opens(client, origin=LAN)
    assert not _socket_opens(client, origin="https://evil.example")


def test_an_address_others_can_reach_needs_a_token_to_start(monkeypatch) -> None:
    pytest.importorskip("uvicorn")
    from meshtastic_mcp.web import __main__ as web_main

    for name in ("MESHTASTIC_MCP_TOKEN", "MESHTASTIC_MCP_TOKEN_FILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(web_main.uvicorn, "Server", lambda _config: pytest.fail("it started"))
    monkeypatch.setattr(sys, "argv", ["fleetsuite", "--browser", "--host", "0.0.0.0"])
    with pytest.raises(SystemExit, match="no bearer token"):
        web_main.main()
