# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""The HTTP serve mode refuses to run without a strong token and accepts only the configured ones."""

from __future__ import annotations

import asyncio
import json
import os

import pytest

from meshtastic_mcp import serve

GOOD = "x" * 40
SCOPED = "y" * 40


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
    v = serve.BenchTokenVerifier([serve.TokenEntry(GOOD)])
    assert asyncio.run(v.verify_token(GOOD)) is not None
    assert asyncio.run(v.verify_token(GOOD + "x")) is None
    assert asyncio.run(v.verify_token("")) is None


def _entry(**over) -> dict:
    return {"token": SCOPED, "client_id": "observer", "scopes": ["read_only"], **over}


def test_a_scoped_token_is_known_by_its_name_and_scopes() -> None:
    entries = serve.load_tokens({serve.TOKENS_ENV: json.dumps([_entry()])})
    verifier = serve.BenchTokenVerifier(entries)
    access = asyncio.run(verifier.verify_token(SCOPED))
    assert access is not None
    assert (access.client_id, access.scopes) == ("observer", ["read_only"])
    assert asyncio.run(verifier.verify_token(GOOD)) is None


def test_the_bench_token_still_works_beside_scoped_ones() -> None:
    # The stdio bridge on the bench host reads the bench's token file.
    env = {serve.TOKEN_ENV: GOOD, serve.TOKENS_ENV: json.dumps([_entry()])}
    verifier = serve.BenchTokenVerifier(serve.load_tokens(env))
    bench = asyncio.run(verifier.verify_token(GOOD))
    assert bench is not None and bench.scopes == []
    assert asyncio.run(verifier.verify_token(SCOPED)) is not None


def test_the_tokens_file_must_be_private_and_not_empty(tmp_path) -> None:
    f = tmp_path / "tokens.json"
    f.write_text(json.dumps([_entry()]))
    os.chmod(f, 0o640)
    with pytest.raises(serve.TokenConfigError, match="chmod 600"):
        serve.load_tokens({serve.TOKENS_FILE_ENV: str(f)})
    os.chmod(f, 0o600)
    assert serve.load_tokens({serve.TOKENS_FILE_ENV: str(f)})[0].client_id == "observer"
    f.write_text(" \n")
    with pytest.raises(serve.TokenConfigError, match="empty"):
        serve.load_tokens({serve.TOKENS_FILE_ENV: str(f), serve.TOKEN_ENV: GOOD})


@pytest.mark.parametrize(
    ("payload", "match"),
    [
        ("not-json", "not JSON"),
        ("{}", "non-empty JSON list"),
        ("[]", "non-empty JSON list"),
        ('["bare-string"]', "string 'token'"),
        (json.dumps([_entry(token="short")]), "shorter"),
        (json.dumps([_entry(client_id=" ")]), "client_id"),
        (json.dumps([_entry(scopes=[])]), "scopes"),
        (json.dumps([_entry(scopes="read_only")]), "scopes"),
        (json.dumps([{"token": SCOPED, "client_id": "a"}]), "scopes"),
        (json.dumps([_entry(scopes=["read_olny"])]), "unknown scope"),
        (json.dumps([_entry(scopes=["toolset:replaay"])]), "unknown scope"),
        (json.dumps([_entry(), _entry(scopes=["toolset:all"])]), "repeats a token"),
    ],
)
def test_a_malformed_token_list_refuses_to_start(payload: str, match: str) -> None:
    with pytest.raises(serve.TokenConfigError, match=match):
        serve.load_tokens({serve.TOKENS_ENV: payload})


def test_serving_removes_the_token_from_the_environment(monkeypatch) -> None:
    import sys
    import types

    ran: list[dict] = []
    fake_app = types.SimpleNamespace(auth=None, run=lambda **kw: ran.append(kw))
    monkeypatch.setitem(sys.modules, "meshtastic_mcp.server", types.SimpleNamespace(app=fake_app))
    monkeypatch.setenv(serve.TOKEN_ENV, GOOD)
    monkeypatch.setenv(serve.TOKENS_ENV, json.dumps([_entry()]))
    serve.serve("127.0.0.1", 8765, serve.load_tokens())
    assert serve.TOKEN_ENV not in os.environ and serve.TOKENS_ENV not in os.environ
    assert ran == [
        {"transport": "http", "host": "127.0.0.1", "port": 8765, "host_origin_protection": None}
    ]
    assert isinstance(fake_app.auth, serve.BenchTokenVerifier)
