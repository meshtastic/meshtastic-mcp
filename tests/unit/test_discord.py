# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Read-only Discord bridge: config resolution, trust tiers, search, paging, bounds."""

from __future__ import annotations

import asyncio
import http.client
import io
import urllib.error
from typing import Any

import pytest

from meshtastic_mcp import discord

GUILD = "867578229534359593"
ROLES = [
    {"id": "r-admin", "name": "Admin", "position": 30, "permissions": "8"},
    {"id": "r-leads", "name": "Leads", "position": 29, "permissions": "0"},
    {"id": "r-dev", "name": "Developer", "position": 27, "permissions": "0"},
    {"id": "r-contrib", "name": "Contributor", "position": 22, "permissions": "0"},
    {
        "id": "r-boost",
        "name": "Server Booster",
        "position": 21,
        "permissions": "0",
        "managed": True,
    },
    # The invite's guild-wide View Channels + Read Message History (66560) lands here.
    {
        "id": "r-mcp",
        "name": "meshtastic-mcp",
        "position": 1,
        "permissions": "66560",
        "managed": True,
    },
    {"id": GUILD, "name": "@everyone", "position": 0, "permissions": "0"},
]
MEMBERS = {
    "u-olm": {"user": {"id": "u-olm", "username": "olm3c"}, "roles": ["r-leads", "r-dev"]},
    "u-dev": {"user": {"id": "u-dev", "username": "devin"}, "roles": ["r-dev"]},
    "u-rando": {
        "user": {"id": "u-rando", "username": "rando", "global_name": "Rando"},
        "roles": [],
    },
    "u-bot": {"user": {"id": "u-bot", "username": "GitHub", "bot": True}, "roles": ["r-boost"]},
    "u-mcp": {
        "user": {"id": "u-mcp", "username": "meshtastic-mcp", "bot": True},
        "roles": ["r-mcp"],
    },
}
DENY_VIEW = {"id": GUILD, "type": 0, "deny": "1024", "allow": "0"}


def _msg(i: int, content: str, author: str = "u-rando", cid: str = "10") -> dict[str, Any]:
    u = dict(MEMBERS[author]["user"])
    return {
        "id": str(1000 - i),
        "channel_id": cid,
        "timestamp": f"2026-08-22T08:{59 - i:02d}:00+00:00",
        "author": u,
        "content": content,
        "attachments": [{"filename": "log.txt"}] if i == 0 else [],
        "reactions": [{"emoji": {"name": "👍"}, "count": 2}] if i == 0 else [],
    }


class FakeTransport:
    """In-memory guild: category, two text channels, a forum with tags, one active thread."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any] | None]] = []
        self.pages: dict[str, list[dict[str, Any]]] = {
            "10": [
                _msg(i, f"android msg {i}" + (" BLE stale" if i % 3 == 0 else "")) for i in range(7)
            ],
            "11": [_msg(i, f"firmware msg {i}", "u-dev", "11") for i in range(3)],
            "12": [_msg(i, f"thread msg {i}", "u-olm", "12") for i in range(2)],
            "30": [_msg(i, f"post msg {i}", "u-bot", "30") for i in range(4)],
        }
        self.search_hits = [
            _msg(0, "BLE stale on 2.7", "u-dev", "10"),
            _msg(1, "ble thread", "u-olm", "12"),
        ]

    def __call__(self, method: str, path: str, query: dict[str, Any] | None) -> Any:
        self.calls.append((method, path, query))
        assert method == "GET", "read-only bridge must never write"
        q = query or {}
        if path == "/users/@me":
            return MEMBERS["u-mcp"]["user"]
        if path == "/users/@me/guilds":
            return [{"id": GUILD, "name": "Meshtastic"}]
        if path == f"/guilds/{GUILD}/roles":
            return ROLES
        if path == f"/guilds/{GUILD}/members/search":
            return [
                m
                for m in MEMBERS.values()
                if m["user"]["username"].lower().startswith(q["query"].lower())
            ]
        if path.startswith(f"/guilds/{GUILD}/members/"):
            uid = path.rsplit("/", 1)[1]
            if uid not in MEMBERS:
                raise discord.DiscordError(f"discord GET {path} -> 404: unknown member")
            return MEMBERS[uid]
        if path == f"/guilds/{GUILD}/channels":
            return [
                {"id": "1", "type": 4, "name": "Apps"},
                {"id": "10", "type": 0, "name": "android", "parent_id": "1", "topic": "t"},
                {"id": "11", "type": 0, "name": "firmware", "parent_id": None},
                {"id": "13", "type": 2, "name": "voice"},
                # Private: @everyone denied View Channel, nothing gives it back.
                {"id": "40", "type": 0, "name": "leads", "permission_overwrites": [DENY_VIEW]},
                # Private, but granted back on the bot's managed role.
                {
                    "id": "41",
                    "type": 0,
                    "name": "clients-and-app-design",
                    "permission_overwrites": [
                        DENY_VIEW,
                        {"id": "r-mcp", "type": 0, "deny": "0", "allow": "1024"},
                    ],
                },
                {
                    "id": "20",
                    "type": 15,
                    "name": "help-forum",
                    "available_tags": [
                        {"id": "t1", "name": "Android"},
                        {"id": "t2", "name": "Solved"},
                    ],
                },
            ]
        if path == f"/guilds/{GUILD}/threads/active":
            return {
                "threads": [
                    {"id": "12", "name": "ble-thread", "parent_id": "10", "thread_metadata": {}},
                    {"id": "42", "name": "leads-thread", "parent_id": "40", "thread_metadata": {}},
                    {
                        "id": "30",
                        "name": "Pairing fails",
                        "parent_id": "20",
                        "applied_tags": ["t1"],
                        "message_count": 3,
                        "thread_metadata": {"archived": False},
                    },
                ]
            }
        if path == "/channels/20/threads/archived/public":
            return {
                "threads": [
                    {
                        "id": "29",
                        "name": "Old post",
                        "parent_id": "20",
                        "applied_tags": ["t1", "t2"],
                        "message_count": 9,
                        "thread_metadata": {
                            "archived": True,
                            "archive_timestamp": "2026-01-01T00:00:00+00:00",
                        },
                    }
                ],
                "has_more": False,
            }
        if path == "/channels/12":
            return {
                "name": "ble-thread",
                "parent_id": "10",
                "thread_metadata": {"archived": False},
                "message_count": 1,
            }
        if path == "/channels/30":
            return {
                "name": "Pairing fails",
                "parent_id": "20",
                "applied_tags": ["t1"],
                "thread_metadata": {"archived": False},
                "message_count": 3,
            }
        if path == "/channels/10/messages/pins":
            return {
                "items": [
                    {
                        "pinned_at": "2026-08-01T00:00:00+00:00",
                        "message": _msg(5, "FAQ: read the docs", "u-olm"),
                    }
                ],
                "has_more": False,
            }
        if path == f"/guilds/{GUILD}/messages/search":
            self.last_search = q
            return {
                "messages": [[m] for m in self.search_hits][: q["limit"]],
                "total_results": 40,
                "threads": [{"id": "12", "name": "ble-thread"}],
            }
        if path.startswith("/channels/") and path.endswith("/messages"):
            cid = path.split("/")[2]
            msgs = self.pages[cid]
            if q.get("around"):
                i = [m["id"] for m in msgs].index(q["around"])
                half = int(q["limit"]) // 2
                return msgs[max(0, i - half) : i + half + 1]
            if q.get("before"):
                ids = [m["id"] for m in msgs]
                msgs = msgs[ids.index(q["before"]) + 1 :]
            if q.get("after"):
                msgs = [m for m in msgs if int(m["id"]) > int(q["after"])]
            return msgs[: int(q.get("limit", 50))]
        raise AssertionError(f"unexpected {path}")


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, tmp_path) -> discord.Client:
    for env in (discord.GUILD_ENV, discord.USER_ENV, discord.TRUST_ENV):
        monkeypatch.delenv(env, raising=False)
    monkeypatch.setattr(discord, "user_path", lambda: tmp_path / "no-user")
    return discord.Client(transport=FakeTransport())


# -- config ------------------------------------------------------------------


def test_token_env_wins_over_file(monkeypatch, tmp_path) -> None:
    f = tmp_path / "discord.token"
    f.write_text("file-token\n")
    monkeypatch.setattr(discord, "token_path", lambda: f)
    monkeypatch.delenv(discord.TOKEN_ENV, raising=False)
    assert discord.token_or_none() == "file-token"
    assert discord.token_source() == str(f)
    monkeypatch.setenv(discord.TOKEN_ENV, "env-token")
    assert discord.token_or_none() == "env-token"
    assert discord.token_source() == f"${discord.TOKEN_ENV}"


def test_no_token_means_unavailable(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(discord, "token_path", lambda: tmp_path / "missing")
    monkeypatch.delenv(discord.TOKEN_ENV, raising=False)
    assert not discord.available()
    assert discord.status()["ok"] is False


def test_guild_id_from_env_skips_probe(monkeypatch) -> None:
    monkeypatch.setenv(discord.GUILD_ENV, "42")
    t = FakeTransport()
    assert discord.Client(transport=t).guild_id() == "42"
    assert t.calls == []


def test_snowflake_roundtrip() -> None:
    sf = discord.to_snowflake("2026-08-22T08:00:00Z")
    assert sf is not None and discord.snowflake_to_iso(sf).startswith("2026-08-22T08:00:00")
    assert discord.to_snowflake("12345") == "12345"
    with pytest.raises(discord.DiscordError, match="ISO-8601"):
        discord.to_snowflake("yesterday")


def test_parse_jump_link() -> None:
    assert discord.parse_jump_link("https://discord.com/channels/1/2/3") == ("1", "2", "3")
    with pytest.raises(discord.DiscordError):
        discord.parse_jump_link("https://example.com/x")


# -- trust -------------------------------------------------------------------


def test_default_trust_tiers_from_roles(client) -> None:
    assert client.trust_table() == {
        "authoritative": ["Admin", "Leads"],
        "maintainer": ["Developer"],
        "contributor": ["Contributor"],
    }


def test_trust_override_replaces_heuristics(monkeypatch) -> None:
    monkeypatch.setenv(discord.TRUST_ENV, '{"authoritative": ["Developer"]}')
    c = discord.Client(transport=FakeTransport())
    assert c.trust_table() == {"authoritative": ["Developer"], "maintainer": [], "contributor": []}
    monkeypatch.setenv(discord.TRUST_ENV, '{"gods": ["Admin"]}')
    with pytest.raises(discord.DiscordError, match="unknown tiers"):
        discord.Client(transport=FakeTransport()).trust_table()


def test_messages_carry_author_trust(client) -> None:
    msgs = client.messages("firmware", limit=1)
    assert msgs[0]["author"] == "devin"
    assert msgs[0]["author_roles"] == ["Developer"] and msgs[0]["trust"] == "maintainer"
    assert client.messages("android", limit=1)[0]["trust"] == "community"
    assert client.messages("Pairing fails", limit=1)[0]["trust"] == "bot"


def test_enrich_caches_member_lookups(client) -> None:
    t = client._t
    client.messages("android", limit=7)  # 7 messages, one author
    # Author enrichment only; the bot's own member probe (u-mcp) is a separate, cached call.
    lookups = [c for c in t.calls if c[1].endswith("/members/u-rando")]
    assert len(lookups) == 1
    assert len([c for c in t.calls if c[1].endswith("/members/u-mcp")]) == 1


def test_left_server_author(client) -> None:
    m = client._enrich([{"author_id": "u-gone", "bot": False}])
    assert m[0]["trust"] == "left-server"


# -- operator ----------------------------------------------------------------


def test_operator_resolves_me(monkeypatch, client) -> None:
    monkeypatch.setenv(discord.USER_ENV, "OLM3C")
    monkeypatch.setenv(discord.TOKEN_ENV, "t")  # CI has no token file
    assert client.resolve_user("me") == "u-olm"
    assert discord.status(client)["operator"]["trust"] == "authoritative"


def test_me_without_operator_is_an_error(client) -> None:
    with pytest.raises(discord.DiscordError, match="operator identity"):
        client.resolve_user("me")


def test_resolve_user_by_name_and_id(client) -> None:
    assert client.resolve_user("@devin") == "u-dev"
    assert client.resolve_user("999") == "999"
    with pytest.raises(discord.DiscordError, match="no member"):
        client.resolve_user("nobody")


# -- channels ----------------------------------------------------------------


def test_channels_flatten_category_forum_tags_and_posts(client) -> None:
    by = {c["name"]: c for c in client.channels()}
    # "leads" and its thread are denied; "clients-and-app-design" is granted back on r-mcp.
    assert set(by) == {
        "android",
        "firmware",
        "help-forum",
        "ble-thread",
        "Pairing fails",
        "clients-and-app-design",
    }
    assert by["android"]["category"] == "Apps"
    assert by["help-forum"]["kind"] == "forum" and by["help-forum"]["tags"] == ["Android", "Solved"]
    post = by["Pairing fails"]
    assert (
        post["kind"] == "post" and post["tags"] == ["Android"] and post["category"] == "help-forum"
    )
    assert by["ble-thread"]["kind"] == "thread"


def test_resolve_channel_accepts_hash_name_id_and_link(client) -> None:
    assert client.resolve_channel("#Android") == "10"
    assert client.resolve_channel("10") == "10"
    assert client.resolve_channel(f"https://discord.com/channels/{GUILD}/11/5") == "11"
    with pytest.raises(discord.DiscordError, match="no channel named"):
        client.resolve_channel("nope")


# -- messages ----------------------------------------------------------------


def test_messages_are_slimmed_with_link(client) -> None:
    msgs = client.messages("android", limit=500)
    assert len(msgs) == 7
    first = msgs[0]
    assert first["content"] == "android msg 0 BLE stale"
    assert first["attachments"] == ["log.txt"] and first["reactions"] == {"👍": 2}
    assert first["link"] == f"https://discord.com/channels/{GUILD}/10/1000"
    assert first["author"] == "Rando" and first["author_id"] == "u-rando"


def test_messages_after_accepts_iso(client) -> None:
    sf = discord.to_snowflake("2026-08-22T08:00:00Z")
    assert sf is not None and int(sf) > 1000  # fake ids are tiny → everything is "before"
    assert client.messages("android", after="2026-08-22T08:00:00Z") == []
    with pytest.raises(discord.DiscordError, match="mutually exclusive"):
        client.messages("android", before="1", after="2")


def test_context_is_oldest_first_around_anchor(client) -> None:
    ctx = client.context("android", "997", before=1, after=1)
    assert [m["id"] for m in ctx["messages"]] == ["996", "997", "998"]
    assert ctx["channel"] == "android"


def test_thread_is_bounded_and_honest(client) -> None:
    t = client.thread("Pairing fails", limit=2)
    assert t["parent"] == "help-forum" and t["tags"] == ["Android"]
    assert [m["content"] for m in t["messages"]] == ["post msg 1", "post msg 0"]
    assert t["returned"] == 2 and t["message_count"] == 3 and t["truncated"] is True
    full = client.thread("ble-thread")
    assert full["truncated"] is False


def test_forum_posts_merge_active_and_archived_with_tag_filter(client) -> None:
    r = client.forum_posts("help-forum")
    assert [p["name"] for p in r["posts"]] == ["Pairing fails", "Old post"]
    assert r["available_tags"] == ["Android", "Solved"]
    solved = client.forum_posts("help-forum", tag="solved")
    assert [p["name"] for p in solved["posts"]] == ["Old post"]
    assert solved["posts"][0]["archived"] is True
    with pytest.raises(discord.DiscordError, match="not a forum"):
        client.forum_posts("android")


def test_pins(client) -> None:
    pins = client.pins("android")
    assert len(pins) == 1 and pins[0]["pinned_at"].startswith("2026-08-01")
    assert pins[0]["trust"] == "authoritative"


# -- search ------------------------------------------------------------------


def test_search_builds_server_query_and_shapes_hits(monkeypatch, client) -> None:
    monkeypatch.setenv(discord.USER_ENV, "olm3c")
    r = client.search(
        "ble stale",
        channel=["android", "11"],
        mentions="me",
        since="2026-08-01T00:00:00Z",
        has="link",
        limit=2,
    )
    q = client._t.last_search
    assert q["content"] == "ble stale" and q["channel_id"] == ["10", "11"]
    assert q["mentions"] == "u-olm" and q["has"] == ["link"] and "min_id" in q
    assert q["limit"] == 2 and q["include_nsfw"] is False
    assert r["total_results"] == 40 and r["count"] == 2 and r["next_offset"] == 2
    assert r["matches"][0]["channel"] == "android" and r["matches"][0]["trust"] == "maintainer"
    assert r["matches"][1]["channel"] == "ble-thread"  # thread name from the side array


def test_search_validation(client) -> None:
    with pytest.raises(discord.DiscordError, match="at least one"):
        client.search()
    with pytest.raises(discord.DiscordError, match="sort"):
        client.search("x", sort="newest")
    with pytest.raises(discord.DiscordError, match="offset"):
        client.search("x", offset=99999)


def test_search_limit_is_capped_and_next_offset_ends(client) -> None:
    r = client.search("x", limit=500, offset=9970)
    assert client._t.last_search["limit"] == discord.SEARCH_MAX
    assert (
        r["next_offset"] is None
    )  # 9972 > SEARCH_OFFSET_MAX? no — 9972 ≤ 9975 but hits < total...
    r = client.search("x", limit=25, offset=38)
    assert r["next_offset"] is None  # 38 + 2 = 40 == total


def test_status_never_leaks_token(monkeypatch) -> None:
    monkeypatch.setenv(discord.TOKEN_ENV, "SECRET123")
    rep = discord.status(discord.Client(transport=FakeTransport()))
    assert rep["ok"] and rep["guilds"] == [{"id": GUILD, "name": "Meshtastic"}]
    assert "SECRET123" not in repr(rep)


# -- proactive rate-limit pacing ----------------------------------------------
#
# _http()'s retry loop only reacts once Discord has already returned a 429.
# _throttle()/_record_bucket() pace ahead of that so a caller walking many
# channels/threads mostly never lands there. Exercised directly since they're
# plain functions over the module-level _buckets dict — no network needed.


@pytest.fixture(autouse=True)
def _clean_buckets():
    discord._buckets.clear()
    discord._path_bucket.clear()
    yield
    discord._buckets.clear()
    discord._path_bucket.clear()


def test_record_bucket_tracks_remaining_and_reset(monkeypatch) -> None:
    # No X-RateLimit-Bucket header (e.g. an error response) — falls back to path.
    monkeypatch.setattr(discord.time, "monotonic", lambda: 100.0)
    headers = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset-After": "2.5"}
    discord._record_bucket("/channels/10/messages", headers)
    assert discord._buckets["/channels/10/messages"] == (0.0, 102.5)
    assert "/channels/10/messages" not in discord._path_bucket


def test_record_bucket_learns_the_real_bucket_hash(monkeypatch) -> None:
    monkeypatch.setattr(discord.time, "monotonic", lambda: 100.0)
    headers = {
        "X-RateLimit-Bucket": "abc123",
        "X-RateLimit-Remaining": "0",
        "X-RateLimit-Reset-After": "2.5",
    }
    discord._record_bucket("/channels/10/messages", headers)
    assert discord._path_bucket["/channels/10/messages"] == "abc123"
    assert discord._buckets["abc123"] == (0.0, 102.5)
    assert "/channels/10/messages" not in discord._buckets


def test_record_bucket_ignores_responses_with_no_rate_limit_headers() -> None:
    discord._record_bucket("/channels/10/messages", {})
    assert "/channels/10/messages" not in discord._buckets


def test_throttle_skips_when_bucket_has_headroom(monkeypatch) -> None:
    discord._buckets["/channels/10/messages"] = (3.0, 999.0)
    slept = []
    monkeypatch.setattr(discord.time, "sleep", lambda s: slept.append(s))
    discord._throttle("/channels/10/messages")
    assert slept == []


def test_throttle_waits_out_an_exhausted_bucket(monkeypatch) -> None:
    monkeypatch.setattr(discord.time, "monotonic", lambda: 100.0)
    discord._buckets["/channels/10/messages"] = (0.0, 103.0)
    slept = []
    monkeypatch.setattr(discord.time, "sleep", lambda s: slept.append(s))
    discord._throttle("/channels/10/messages")
    assert slept == [3.0]


def test_throttle_logs_when_it_actually_paces(monkeypatch, caplog) -> None:
    # The "did we hit rate limits?" question was previously unanswerable after
    # the fact — pacing and retries were silent. This is now visible in logs.
    monkeypatch.setattr(discord.time, "monotonic", lambda: 100.0)
    monkeypatch.setattr(discord.time, "sleep", lambda s: None)
    discord._buckets["/channels/10/messages"] = (0.0, 103.0)
    with caplog.at_level("INFO", logger=discord.log.name):
        discord._throttle("/channels/10/messages")
    assert "/channels/10/messages" in caplog.text
    assert "pacing" in caplog.text


def test_throttle_caps_the_wait_at_ten_seconds(monkeypatch) -> None:
    monkeypatch.setattr(discord.time, "monotonic", lambda: 100.0)
    discord._buckets["/channels/10/messages"] = (0.0, 999.0)
    slept = []
    monkeypatch.setattr(discord.time, "sleep", lambda s: slept.append(s))
    discord._throttle("/channels/10/messages")
    assert slept == [10.0]


def test_throttle_is_per_path_before_a_bucket_hash_is_known() -> None:
    discord._buckets["/channels/10/messages"] = (0.0, 999.0)
    # A different route/channel, with no learned bucket mapping yet, is its
    # own (untouched) key — no state recorded, no exception.
    discord._throttle("/channels/20/messages")


def test_throttle_shares_pacing_across_routes_with_the_same_bucket_hash(monkeypatch) -> None:
    # Discord's X-RateLimit-Bucket hash can be shared by distinct routes.
    # Once both paths have revealed they share a hash, exhausting the bucket
    # via one route must pace the other too — pure path-keying would miss this.
    monkeypatch.setattr(discord.time, "monotonic", lambda: 100.0)
    discord._record_bucket(
        "/channels/10/messages",
        {
            "X-RateLimit-Bucket": "shared",
            "X-RateLimit-Remaining": "1",
            "X-RateLimit-Reset-After": "5",
        },
    )
    discord._record_bucket(
        "/channels/10/threads/archived/public",
        {
            "X-RateLimit-Bucket": "shared",
            "X-RateLimit-Remaining": "1",
            "X-RateLimit-Reset-After": "5",
        },
    )
    # The channel-messages call exhausts the shared bucket...
    discord._record_bucket(
        "/channels/10/messages",
        {
            "X-RateLimit-Bucket": "shared",
            "X-RateLimit-Remaining": "0",
            "X-RateLimit-Reset-After": "5",
        },
    )
    slept = []
    monkeypatch.setattr(discord.time, "sleep", lambda s: slept.append(s))
    # ...and the archived-threads route, despite never seeing that response
    # itself, is paced because it shares the same bucket key.
    discord._throttle("/channels/10/threads/archived/public")
    assert slept == [5.0]


class _FakeResp:
    def __init__(self, body: bytes, headers: dict[str, str] | None = None) -> None:
        self._body = body
        self.status = 200
        self.headers = headers or {}

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeResp:
        return self

    def __exit__(self, *exc: object) -> None:
        return None


def test_http_retries_a_real_429_and_logs_it(monkeypatch, caplog) -> None:
    # A genuine 429 (bucket state unknown ahead of time) still has to be
    # survivable and, per the mining session's report, visible after the
    # fact — previously this retry was completely silent.
    monkeypatch.setenv(discord.TOKEN_ENV, "t")
    calls = {"n": 0}

    def fake_urlopen(req, timeout=20):
        calls["n"] += 1
        if calls["n"] == 1:
            raise urllib.error.HTTPError(
                req.full_url,
                429,
                "Too Many Requests",
                {"Retry-After": "0"},
                io.BytesIO(b'{"retry_after": 0.0}'),
            )
        return _FakeResp(b"{}")

    monkeypatch.setattr(discord.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(discord.time, "sleep", lambda s: None)
    with caplog.at_level("WARNING", logger=discord.log.name):
        result = discord._http("GET", "/channels/10/messages")
    assert result == {}
    assert calls["n"] == 2
    assert "429" in caplog.text
    assert "/channels/10/messages" in caplog.text


# -- attachments -------------------------------------------------------------


def _attachment(name: str, mime: str, **extra: Any) -> dict[str, Any]:
    url = f"https://cdn.discordapp.com/attachments/1/2/{name}?ex=1&hm=2&"
    proxy = url.replace("cdn.discordapp.com", "media.discordapp.net")
    base = {"filename": name, "content_type": mime, "size": 9, "url": url, "proxy_url": proxy}
    return {**base, **extra}


def _client_with_files(files: list[dict[str, Any]], bodies: dict[str, bytes]):
    fake, fetched = FakeTransport(), []

    def transport(method: str, path: str, query: dict[str, Any] | None) -> Any:
        if path == "/channels/10/messages/1000":
            return {**_msg(0, "cut off"), "attachments": files}
        return fake(method, path, query)

    def fetch(url: str, cap: int) -> bytes:
        fetched.append(url)
        return next(body for name, body in bodies.items() if name in url)[: cap + 1]

    return discord.Client(transport, GUILD, fetch), fetched


def test_attachments_returns_images_and_log_text_and_only_describes_a_video() -> None:
    client, fetched = _client_with_files(
        [
            _attachment("clip.mp4", "video/mp4"),
            _attachment("shot.png", "image/png", width=1080, height=1400),
            _attachment("app.log", "text/plain; charset=utf-8"),
        ],
        {"shot.png": b"PNG", "app.log": b"boom"},
    )
    msg, images = client.attachments("10", "1000")
    clip, shot, log = msg["attachments"]
    assert images == [("image/png", b"PNG")] and shot["image"] == 0
    assert log["text"] == "boom" and log["truncated"] is False
    assert "skipped" in clip and not any("clip.mp4" in u for u in fetched)
    assert msg["content"] == "cut off" and msg["trust"] == "community"


def test_attachments_asks_discord_to_shrink_a_large_image() -> None:
    client, fetched = _client_with_files(
        [_attachment("tall.png", "image/png", width=1080, height=3136)], {"tall.png": b"PNG"}
    )
    client.attachments("10", "1000")
    assert fetched[0].startswith("https://media.discordapp.net/")
    assert fetched[0].endswith("?ex=1&hm=2&width=540&height=1568")


def test_attachments_leaves_out_an_image_over_the_cap(monkeypatch) -> None:
    monkeypatch.setattr(discord, "IMAGE_BYTES_MAX", 4)
    client, _ = _client_with_files([_attachment("big.png", "image/png")], {"big.png": b"12345"})
    msg, images = client.attachments("10", "1000")
    assert images == [] and "skipped" in msg["attachments"][0]


def test_attachments_skips_a_file_that_cannot_be_fetched_and_returns_the_rest() -> None:
    client, _ = _client_with_files(
        [_attachment("gone.png", "image/png"), _attachment("app.log", "text/plain")],
        {"app.log": b"boom"},
    )
    good = client._fetch

    def fetch(url: str, cap: int) -> bytes:
        if "gone.png" in url:
            raise discord.DiscordError("discord attachment unavailable: Not Found")
        return good(url, cap)

    client._fetch = fetch
    msg, images = client.attachments("10", "1000")
    gone, log = msg["attachments"]
    assert images == [] and gone["skipped"] == "discord attachment unavailable: Not Found"
    assert log["text"] == "boom"


@pytest.mark.parametrize(
    "failure",
    [TimeoutError("timed out"), http.client.IncompleteRead(b"12")],
    ids=["stalled", "cut short"],
)
def test_a_download_that_stalls_or_is_cut_short_is_a_discord_error(monkeypatch, failure) -> None:
    def fake_urlopen(req, timeout):
        raise failure

    monkeypatch.setattr(discord.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(discord.DiscordError, match="attachment unavailable"):
        discord._fetch_file("https://cdn.discordapp.com/a.png", 10)


def test_fetching_a_file_sends_no_bot_token_and_stays_on_discord_hosts(monkeypatch) -> None:
    seen = []

    def fake_urlopen(req, timeout):
        seen.append(req)
        return io.BytesIO(b"data")

    monkeypatch.setenv(discord.TOKEN_ENV, "secret")
    monkeypatch.setattr(discord.urllib.request, "urlopen", fake_urlopen)
    assert discord._fetch_file("https://cdn.discordapp.com/a.png", 10) == b"data"
    assert not seen[0].has_header("Authorization")
    with pytest.raises(discord.DiscordError):
        discord._fetch_file("https://example.com/a.png", 10)
    assert len(seen) == 1


# -- server surface ----------------------------------------------------------

TOOLS = {
    "discord_status",
    "discord_channels",
    "discord_search",
    "discord_mentions",
    "discord_read",
    "discord_context",
    "discord_attachments",
    "discord_thread",
    "discord_forum_posts",
    "discord_pins",
    "discord_member",
}


def _load_discord_server(monkeypatch: pytest.MonkeyPatch, tmp_path, token: str | None):
    import importlib

    from meshtastic_mcp import discord_server

    monkeypatch.setattr(discord, "token_path", lambda: tmp_path / "missing")
    monkeypatch.delenv(discord.TOKEN_ENV, raising=False)
    if token is not None:
        monkeypatch.setenv(discord.TOKEN_ENV, token)
    return importlib.reload(discord_server)


def test_discord_server_registers_the_tools_when_a_token_resolves(monkeypatch, tmp_path) -> None:
    mod = _load_discord_server(monkeypatch, tmp_path, "dummy-token")
    tools = {tool.name: tool for tool in asyncio.run(mod.app.list_tools())}
    assert set(tools) == TOOLS
    for n in TOOLS:
        ann = tools[n].annotations
        assert (
            ann is not None
            and ann.read_only_hint
            and ann.open_world_hint
            and not ann.destructive_hint
        )
    assert "trust" in (tools["discord_search"].description or "")


def test_discord_server_lists_no_tool_without_a_token(monkeypatch, tmp_path) -> None:
    mod = _load_discord_server(monkeypatch, tmp_path, None)
    assert not asyncio.run(mod.app.list_tools())


def test_discord_server_imports_no_device_module() -> None:
    import subprocess
    import sys

    code = (
        "import sys; import meshtastic_mcp.discord_server; "
        "bad = [m for m in ('meshtastic_mcp.recorder', 'meshtastic_mcp.server', "
        "'meshtastic_mcp.backends.legacy', 'meshtastic_mcp.connection') if m in sys.modules]; "
        "assert not bad, bad"
    )
    subprocess.run([sys.executable, "-c", code], check=True)


def test_device_server_lists_no_discord_tool() -> None:
    from meshtastic_mcp import server, tool_meta

    names = {tool.name for tool in asyncio.run(server.app.list_tools())}
    assert not {n for n in names if n.startswith("discord_")}
    assert not (TOOLS & set(tool_meta.META))


# -- channel readability -----------------------------------------------------


def test_channels_hide_what_the_bot_cannot_read(client) -> None:
    """The guild endpoint returns every channel; the listing must not."""
    names = {c["name"] for c in client.channels()}
    assert "leads" not in names
    assert "clients-and-app-design" in names  # denied, then granted back on the bot's role
    assert client.unreadable_count() == 2  # #leads and the thread under it
    assert all("readable" not in c for c in client.channels())


def test_include_unreadable_names_them_with_a_flag(client) -> None:
    by = {c["name"]: c for c in client.channels(include_unreadable=True)}
    assert by["leads"]["readable"] is False
    assert by["clients-and-app-design"]["readable"] is True
    assert by["android"]["readable"] is True


def test_thread_under_a_hidden_channel_is_dropped(client) -> None:
    """Otherwise it survives as a parentless thread — hidden content, less metadata."""
    assert "leads-thread" not in {c["name"] for c in client.channels()}
    by = {c["name"]: c for c in client.channels(include_unreadable=True)}
    assert by["leads-thread"]["readable"] is False


def test_resolve_channel_still_finds_an_unreadable_channel(client) -> None:
    """So discord_read keeps failing with Discord's 403, not 'no channel named'."""
    assert client.resolve_channel("#leads") == "40"


def test_administrator_short_circuits_every_overwrite(monkeypatch, client) -> None:
    monkeypatch.setitem(client.roles()["r-mcp"], "perms", 0x8)
    client._channels = None
    assert "leads" in {c["name"] for c in client.channels()}


def test_member_overwrite_beats_the_role_grant(client) -> None:
    """A member-specific deny is applied last and wins."""
    ch = {
        "id": "9",
        "type": 0,
        "name": "x",
        "permission_overwrites": [
            {"id": "r-mcp", "type": 0, "deny": "0", "allow": "66560"},
            {"id": "u-mcp", "type": 1, "deny": "1024", "allow": "0"},
        ],
    }
    assert client._channel_perms(ch, client._base_perms()) & discord._VIEW_CHANNEL == 0


def test_read_perms_match_the_invite_permission_integer() -> None:
    assert discord._READ_PERMS == 66560
