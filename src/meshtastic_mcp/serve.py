# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Serve the MCP surface over HTTP from the machine the radios are plugged into.

One process owns the serial ports, the recorder and the firmware tree, so concurrent clients
share a single arbiter instead of racing each other through stdio children. Every request must
carry a bearer token; there is no anonymous mode. `MESHTASTIC_MCP_TOKEN` (or its `_FILE`) is the
bench's own token and reaches everything the server exposes. `MESHTASTIC_MCP_TOKENS_FILE` adds
tokens that each reach only the tools their scopes name.
"""

from __future__ import annotations

import hmac
import json
import os
import signal
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastmcp.server.auth import AccessToken, TokenVerifier

from . import toolsets
from .bridge import ServerAlreadyRunning as ServerAlreadyRunning

TOKEN_ENV = "MESHTASTIC_MCP_TOKEN"
TOKEN_FILE_ENV = "MESHTASTIC_MCP_TOKEN_FILE"
TOKENS_ENV = "MESHTASTIC_MCP_TOKENS"
TOKENS_FILE_ENV = "MESHTASTIC_MCP_TOKENS_FILE"
MIN_TOKEN_LEN = 32

_HINT = (
    f"generate one with `python3 -c 'import secrets; print(secrets.token_urlsafe(32))'` and "
    f"export {TOKEN_ENV} or point {TOKEN_FILE_ENV} at a 0600 file holding it"
)


class TokenConfigError(ValueError):
    """The bearer token configuration is missing, weak or malformed."""


@dataclass(frozen=True)
class TokenEntry:
    """A token, the name the call log shows for it, and its scopes; no scopes means no limit."""

    token: str
    client_id: str = "bench"
    scopes: tuple[str, ...] = ()


def _read_private_file(name: str) -> str:
    path = Path(name).expanduser()
    try:
        mode = path.stat().st_mode & 0o077
        text = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise TokenConfigError(f"cannot read {path}: {exc}") from exc
    if mode:
        raise TokenConfigError(f"{path} is readable by group/other; chmod 600 it")
    return text


def _checked(token: str, what: str = "token") -> str:
    if len(token) < MIN_TOKEN_LEN:
        raise TokenConfigError(f"{what} is shorter than {MIN_TOKEN_LEN} characters; {_HINT}")
    return token


def load_token(env: Mapping[str, str] | None = None) -> str:
    """The bench's own token."""
    env = os.environ if env is None else env
    token = (env.get(TOKEN_ENV) or "").strip()
    if not token and env.get(TOKEN_FILE_ENV):
        token = _read_private_file(env[TOKEN_FILE_ENV])
    if not token:
        raise TokenConfigError(f"no bearer token configured; {_HINT}")
    return _checked(token)


def _scoped_entry(item: Any, where: str) -> TokenEntry:
    if not isinstance(item, dict) or not isinstance(item.get("token"), str):
        raise TokenConfigError(f"{where} needs a string 'token'")
    client_id = item.get("client_id")
    if not isinstance(client_id, str) or not client_id.strip():
        raise TokenConfigError(f"{where} needs a 'client_id', the name the call log shows")
    scopes = item.get("scopes")
    if not isinstance(scopes, list) or not scopes or not all(isinstance(s, str) for s in scopes):
        raise TokenConfigError(
            f"{where} needs 'scopes', a list such as ['read_only', 'toolset:core'];"
            " ['toolset:all'] is everything the server exposes"
        )
    try:
        toolsets.scope_ceiling(scopes)
    except toolsets.ToolsetError as exc:
        raise TokenConfigError(f"{where}: {exc}") from exc
    return TokenEntry(
        _checked(item["token"].strip(), f"{where} token"), client_id.strip(), tuple(scopes)
    )


def load_tokens(env: Mapping[str, str] | None = None) -> list[TokenEntry]:
    """The bench's own token, when one is set, and every scoped token."""
    env = os.environ if env is None else env
    source, raw = TOKENS_ENV, (env.get(TOKENS_ENV) or "").strip()
    if not raw and env.get(TOKENS_FILE_ENV):
        source, raw = TOKENS_FILE_ENV, _read_private_file(env[TOKENS_FILE_ENV])
        if not raw:
            raise TokenConfigError(f"{TOKENS_FILE_ENV} is empty")
    if not raw:
        return [TokenEntry(load_token(env))]
    try:
        items = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise TokenConfigError(f"{source} is not JSON: {exc}") from exc
    if not isinstance(items, list) or not items:
        raise TokenConfigError(f"{source} must be a non-empty JSON list of token objects")
    entries = [_scoped_entry(item, f"{source}[{i}]") for i, item in enumerate(items)]
    if env.get(TOKEN_ENV) or env.get(TOKEN_FILE_ENV):
        entries.insert(0, TokenEntry(load_token(env)))
    if len({e.token for e in entries}) < len(entries):
        raise TokenConfigError(f"{source} repeats a token, so its scopes would be ambiguous")
    return entries


class BenchTokenVerifier(TokenVerifier):
    """Accept the configured tokens, each compared in constant time."""

    def __init__(self, entries: Sequence[TokenEntry]) -> None:
        super().__init__()
        if not entries:
            raise TokenConfigError("at least one bearer token is required")
        self._entries = [(e.token.encode(), e) for e in entries]

    async def verify_token(self, token: str) -> AccessToken | None:
        candidate = token.encode()
        matched = None
        for expected, entry in self._entries:  # no early exit: the time says nothing of which
            if hmac.compare_digest(candidate, expected):
                matched = entry
        if matched is None:
            return None
        return AccessToken(token=token, client_id=matched.client_id, scopes=list(matched.scopes))


def _guard(host: str) -> bool | None:
    """Check `Host` and `Origin` on a LAN bind too; fastmcp alone guards only loopback.

    `None` leaves the choice to fastmcp: a loopback bind, or an operator who set
    `FASTMCP_HTTP_HOST_ORIGIN_PROTECTION`.
    """
    if "FASTMCP_HTTP_HOST_ORIGIN_PROTECTION" in os.environ:
        return None
    return None if host in ("127.0.0.1", "localhost", "::1") else True


def serve(host: str, port: int, tokens: Sequence[TokenEntry]) -> None:
    """Serve over HTTP, as this host's one server. Raises `ServerAlreadyRunning`."""
    from . import _version, bridge

    # Clients on this host find the server through the token file, never the token itself.
    from_env = bool((os.environ.get(TOKEN_ENV) or "").strip())
    token_file = None if from_env else os.environ.get(TOKEN_FILE_ENV)
    version = getattr(_version, "__version__", "")
    source = bridge.source_commit()
    lock = bridge.claim_host(
        bridge.local_url(host, port),
        str(Path(token_file).expanduser().resolve()) if token_file else None,
        version,
        source,
    )
    at = ""
    if source:
        at = f" at {source['commit'][:9]}" + (" with local changes" if source["dirty"] else "")
    print(f"meshtastic-mcp serve {version or 'unknown'}{at}", file=sys.stderr, flush=True)
    # The server spawns pio, install scripts, emulators and model servers; none needs a token.
    os.environ.pop(TOKEN_ENV, None)
    os.environ.pop(TOKENS_ENV, None)
    from .server import app

    app.auth = BenchTokenVerifier(tokens)
    # uvicorn re-raises SIGTERM once it has shut down, which would skip the `finally`.
    before = signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        app.run(transport="http", host=host, port=port, host_origin_protection=_guard(host))
    finally:
        signal.signal(signal.SIGTERM, before)
        bridge.release_host(lock)
