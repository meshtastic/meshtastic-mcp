# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""The HTTP serve mode enforces strong tokens and supports scoped multi-token configs."""

from __future__ import annotations

import asyncio
import json
import os

import pytest

from meshtastic_mcp import serve

GOOD = "x" * 40
GOOD2 = "y" * 40


def test_missing_token_refuses_to_start() -> None:
    with pytest.raises(serve.TokenConfigError, match="no bearer token"):
        serve.load_token({})


def test_short_token_is_rejected() -> None:
    with pytest.raises(serve.TokenConfigError, match="shorter"):
        serve.load_token({serve.TOKEN_ENV: "short"})


def test_env_token_is_loaded() -> None:
    assert serve.load_token({serve.TOKEN_ENV: f"  {GOOD}\n"}) == GOOD


def test_token_file_must_not_be_group_or_world_readable(tmp_path) -> None:
    f = tmp_path / "token"
    f.write_text(GOOD)
    os.chmod(f, 0o644)
    with pytest.raises(serve.TokenConfigError, match="chmod 600"):
        serve.load_token({serve.TOKEN_FILE_ENV: str(f)})
    os.chmod(f, 0o600)
    assert serve.load_token({serve.TOKEN_FILE_ENV: str(f)}) == GOOD


def test_verifier_accepts_only_the_configured_token() -> None:
    v = serve.BenchTokenVerifier(GOOD)
    assert asyncio.run(v.verify_token(GOOD)) is not None
    assert asyncio.run(v.verify_token(GOOD + "x")) is None
    assert asyncio.run(v.verify_token("")) is None


def test_scoped_multi_tokens_load_and_verify() -> None:
    raw = json.dumps(
        [
            {"token": GOOD, "client_id": "ro-agent", "scopes": ["read_only", "toolset:core"]},
            {"token": GOOD2, "client_id": "admin", "scopes": ["toolset:all"]},
        ]
    )
    entries = serve.load_tokens({serve.TOKENS_ENV: raw})
    assert len(entries) == 2
    v = serve.BenchTokenVerifier(entries)
    t1 = asyncio.run(v.verify_token(GOOD))
    t2 = asyncio.run(v.verify_token(GOOD2))
    assert (
        t1 is not None and t1.client_id == "ro-agent" and t1.scopes == ["read_only", "toolset:core"]
    )
    assert t2 is not None and t2.client_id == "admin" and t2.scopes == ["toolset:all"]
    assert asyncio.run(v.verify_token("z" * 40)) is None


@pytest.mark.parametrize("bad_scopes", [False, 0, "", {}])
def test_malformed_falsy_scopes_are_rejected(bad_scopes) -> None:
    raw = json.dumps([{"token": GOOD, "scopes": bad_scopes}])
    with pytest.raises(serve.TokenConfigError, match="scopes"):
        serve.load_tokens({serve.TOKENS_ENV: raw})


def test_duplicate_tokens_and_unknown_toolset_scopes_are_rejected() -> None:
    dup = json.dumps([{"token": GOOD, "scopes": ["read_only"]}, {"token": GOOD, "scopes": []}])
    with pytest.raises(serve.TokenConfigError, match="duplicates"):
        serve.load_tokens({serve.TOKENS_ENV: dup})

    bad_scope = json.dumps([{"token": GOOD, "scopes": ["toolset:replaay"]}])
    with pytest.raises(serve.TokenConfigError, match="unknown toolset scope"):
        serve.load_tokens({serve.TOKENS_ENV: bad_scope})


def test_serving_removes_the_token_from_the_environment(monkeypatch) -> None:
    import sys
    import types

    ran: list[dict] = []
    fake_app = types.SimpleNamespace(auth=None, run=lambda **kw: ran.append(kw))
    monkeypatch.setitem(sys.modules, "meshtastic_mcp.server", types.SimpleNamespace(app=fake_app))
    monkeypatch.setenv(serve.TOKEN_ENV, GOOD)
    serve.serve("127.0.0.1", 8765, GOOD)
    assert serve.TOKEN_ENV not in os.environ
    assert ran == [{"transport": "http", "host": "127.0.0.1", "port": 8765}]
    assert isinstance(fake_app.auth, serve.BenchTokenVerifier)
