# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Serve the MCP surface over HTTP from the machine the radios are plugged into.

One process owns the serial ports, the recorder and the firmware tree, so concurrent clients
share a single arbiter instead of racing each other through stdio children. Every request must
carry a bearer token; there is no anonymous mode.

Supports either a single shared token (`MESHTASTIC_MCP_TOKEN` / `MESHTASTIC_MCP_TOKEN_FILE`)
or scoped multi-token configs (`MESHTASTIC_MCP_TOKENS` / `MESHTASTIC_MCP_TOKENS_FILE` as JSON
entries `{token, client_id, scopes: ["read_only", "toolset:core", ...]}`).
"""

from __future__ import annotations

import hmac
import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from fastmcp.server.auth import AccessToken, TokenVerifier

TOKEN_ENV = "MESHTASTIC_MCP_TOKEN"
TOKEN_FILE_ENV = "MESHTASTIC_MCP_TOKEN_FILE"
TOKENS_ENV = "MESHTASTIC_MCP_TOKENS"
TOKENS_FILE_ENV = "MESHTASTIC_MCP_TOKENS_FILE"
MIN_TOKEN_LEN = 32

_READ_ONLY_SCOPES = frozenset({"read_only", "readonly", "read-only"})

_HINT = (
    f"generate one with `python3 -c 'import secrets; print(secrets.token_urlsafe(32))'` and "
    f"export {TOKEN_ENV} or point {TOKEN_FILE_ENV} at a 0600 file holding it"
)


class TokenConfigError(ValueError):
    """The bearer token configuration is missing, weak, or malformed."""


@dataclass(frozen=True)
class TokenEntry:
    token: str
    client_id: str = "bench"
    scopes: tuple[str, ...] = ()


def _read_private_file(path_str: str) -> str:
    path = Path(path_str).expanduser()
    try:
        mode = path.stat().st_mode & 0o077
        text = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise TokenConfigError(f"cannot read {path}: {exc}") from exc
    if mode:
        raise TokenConfigError(f"{path} is readable by group/other; chmod 600 it")
    return text


def _validate_secret(token: str) -> str:
    tok = token.strip()
    if not tok:
        raise TokenConfigError(f"no bearer token configured; {_HINT}")
    if len(tok) < MIN_TOKEN_LEN:
        raise TokenConfigError(f"token is shorter than {MIN_TOKEN_LEN} characters; {_HINT}")
    return tok


def _validate_scope(raw_scope: str, valid_toolsets: frozenset[str], idx: int) -> str:
    cleaned = raw_scope.strip()
    norm = cleaned.lower()
    if norm in _READ_ONLY_SCOPES:
        return cleaned
    if norm.startswith("toolset:"):
        val = norm.split(":", 1)[1].strip()
        if val in valid_toolsets:
            return cleaned
        raise TokenConfigError(
            f"{TOKENS_ENV}[{idx}] unknown toolset scope {raw_scope!r}; "
            f"choose from {sorted(valid_toolsets)}"
        )
    raise TokenConfigError(
        f"{TOKENS_ENV}[{idx}] unknown scope {raw_scope!r}; "
        f"expected 'read_only' or 'toolset:<name>' (valid toolsets: {sorted(valid_toolsets)})"
    )


def load_token(env: Mapping[str, str] | None = None) -> str:
    env = os.environ if env is None else env
    token = (env.get(TOKEN_ENV) or "").strip()
    if not token and env.get(TOKEN_FILE_ENV):
        token = _read_private_file(env[TOKEN_FILE_ENV])
    return _validate_secret(token)


def load_tokens(env: Mapping[str, str] | None = None) -> list[TokenEntry]:
    """Load either scoped multi-token entries or the legacy single token."""
    env = os.environ if env is None else env
    raw_multi = (env.get(TOKENS_ENV) or "").strip()
    multi_configured = bool(raw_multi)
    if not raw_multi and env.get(TOKENS_FILE_ENV):
        multi_configured = True
        raw_multi = _read_private_file(env[TOKENS_FILE_ENV])

    if multi_configured:
        if not raw_multi:
            raise TokenConfigError(f"{TOKENS_FILE_ENV} is empty")
        try:
            parsed = json.loads(raw_multi)
        except json.JSONDecodeError as exc:
            raise TokenConfigError(f"invalid JSON in {TOKENS_ENV}: {exc}") from exc
        if not isinstance(parsed, list) or not parsed:
            raise TokenConfigError(f"{TOKENS_ENV} must be a non-empty JSON list of token objects")
        entries: list[TokenEntry] = []
        seen_tokens: set[str] = set()
        from . import toolsets

        valid_toolsets = toolsets.known_toolsets() | {"all"}
        for idx, item in enumerate(parsed):
            if not isinstance(item, dict) or not isinstance(item.get("token"), str):
                raise TokenConfigError(f"{TOKENS_ENV}[{idx}] must have a string 'token'")
            secret = _validate_secret(item["token"])
            if secret in seen_tokens:
                raise TokenConfigError(f"{TOKENS_ENV}[{idx}] duplicates an earlier token")
            seen_tokens.add(secret)
            raw_cid = item.get("client_id")
            if raw_cid is None:
                cid = f"client-{idx}"
            elif isinstance(raw_cid, str) and raw_cid.strip():
                cid = raw_cid.strip()
            else:
                raise TokenConfigError(f"{TOKENS_ENV}[{idx}].client_id must be a non-empty string")
            raw_scopes = item.get("scopes", [])
            if not isinstance(raw_scopes, list) or not all(isinstance(s, str) for s in raw_scopes):
                raise TokenConfigError(f"{TOKENS_ENV}[{idx}].scopes must be a list of strings")
            validated_scopes = tuple(
                _validate_scope(raw_scope, valid_toolsets, idx) for raw_scope in raw_scopes
            )
            entries.append(TokenEntry(token=secret, client_id=cid, scopes=validated_scopes))
        return entries

    return [TokenEntry(token=load_token(env), client_id="bench", scopes=())]


class BenchTokenVerifier(TokenVerifier):
    """Accept configured static or scoped bearer tokens, compared in constant time."""

    def __init__(self, token_or_entries: str | Sequence[TokenEntry]) -> None:
        super().__init__()
        if isinstance(token_or_entries, str):
            entries: Sequence[TokenEntry] = (TokenEntry(token=token_or_entries),)
        else:
            entries = tuple(token_or_entries)
        if not entries:
            raise TokenConfigError("at least one bearer token entry is required")
        self._entries: tuple[tuple[bytes, TokenEntry], ...] = tuple(
            (e.token.encode("utf-8"), e) for e in entries
        )

    async def verify_token(self, token: str) -> AccessToken | None:
        candidate = token.encode("utf-8")
        matched: TokenEntry | None = None
        for expected_bytes, entry in self._entries:
            if hmac.compare_digest(candidate, expected_bytes):
                matched = entry
        if matched is None:
            return None
        return AccessToken(
            token=token,
            client_id=matched.client_id,
            scopes=list(matched.scopes),
        )


def serve(host: str, port: int, token: str | Sequence[TokenEntry]) -> None:
    # The server spawns pio, install scripts, emulators and model servers; none needs the token.
    os.environ.pop(TOKEN_ENV, None)
    os.environ.pop(TOKENS_ENV, None)
    from .server import app

    app.auth = BenchTokenVerifier(token)
    app.run(transport="http", host=host, port=port)
