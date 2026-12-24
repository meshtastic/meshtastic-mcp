# Discord (read-only source)

`meshtastic-mcp-discord` is a separate MCP server in the same package that lets an agent read the Meshtastic Discord server: server-wide search, channel history, threads and forum posts, pins and @-mentions of you. "Has anyone hit this on Discord?" becomes a tool call. It is strictly read-only: the bot holds `View Channels` and `Read Message History` only (permission integer `66560`), talks to the REST API with the stdlib (no gateway, no `discord.py`), and never calls a write endpoint.

The device server (`meshtastic-mcp`) lists no `discord_*` tool, and the Discord server starts without the radio, recorder or any device module.

| Tool | What it answers |
|---|---|
| `discord_search` | What the community said about X: Discord's server-side index over full history, filtered by channel, author, mentions, `has`, date, pinned; `offset` pages |
| `discord_mentions` | Messages @-mentioning the operator |
| `discord_context` | The conversation around one message (a search hit or a jump link), oldest first |
| `discord_attachments` | The files on one message: pictures as images, text files and logs as text; videos and other files are only described |
| `discord_read` | Chronological history of a channel or thread; `after=<ISO>` for "since Monday" |
| `discord_thread` | A whole thread or forum post, bounded by `limit` with a `truncated` flag |
| `discord_forum_posts` | Posts in a forum channel (active and archived) with their tags |
| `discord_pins` | Pinned messages |
| `discord_channels` | Channels by category, forums with tags, active threads |
| `discord_member` | Who someone is, their roles and trust tier |
| `discord_status` | Token source, guild, operator, the trust-tier table |

All are `readOnlyHint` and `openWorldHint`.

```python
discord_search("OTAFIX", since="2026-08-01")  # whole server
discord_search(channel="#android", author="me", has="link")  # my posts with links
discord_mentions(since="2026-08-20")  # what is waiting on me
discord_context("https://discord.com/channels/g/c/m", 5, 10)  # around a hit
discord_attachments("https://discord.com/channels/g/c/m")  # see its screenshots
discord_read("#firmware", after="2026-08-18T00:00:00Z")  # since Monday
discord_forum_posts("help-forum", tag="Android", limit=20)  # open tickets
discord_thread("<post id>")  # one in full, bounded
```

Search is Discord's own index: `total_results` is approximate, `offset` caps at about 10k (page deeper with `until=`), and `indexing=True` means older history is still being indexed. A 429 or an index-warming 202 is retried with Discord's `retry_after`, twice.

## Trust tiers

Every message carries the author's top roles and a `trust` field. The tier says who is speaking, not whether they are right: weigh `authoritative` and `maintainer` answers and treat `community` claims as unverified.

| tier | default mapping |
|---|---|
| `authoritative` | any role with Administrator, Manage Server, kick, ban or manage-messages, or named Admin, Lead(s), Moderator, Staff |
| `maintainer` | role names containing Dev, Developer, Maintainer, Docs |
| `contributor` | Contributor, Liaison, Council, Solutions, Alphanaut, Helper |
| `community` | everyone else |
| `bot`, `left-server`, `unknown` | bot accounts; authors no longer in the guild; lookup budget exceeded |

Managed roles (boosters, integrations) never count. Override the whole map with `DISCORD_TRUST_TIERS='{"authoritative":["Admin","Leads"],"maintainer":["Developer"]}'`; unlisted roles then become `community`. `discord_status` shows the table in effect.

`trust` reflects roles as of the process's first lookup of that author, cached for the life of the process, so a role change shows only after a restart. An author who had already left reads as `left-server`, the lowest tier, which alone is no reason to discount an old answer.

## Setup

### 1. Get a bot token

The bot must be a member of the Meshtastic guild.

- **Shared org bot.** Ask the owner of the Discord Developer Team for the current token through a password manager or other secret channel, never a DM or an issue. Do not Reset Token in the Developer Portal: it invalidates the token everyone else runs.
- **Your own bot.** Create an application at <https://discord.com/developers/applications>, open Bot, Reset Token, turn Public Bot off, and enable Message Content Intent (without it every message reads back empty and search refuses). A server admin then invites it:

```text
https://discord.com/oauth2/authorize?client_id=<YOUR_APP_ID>&scope=bot&permissions=66560
```

### 2. Store it

```bash
meshtastic-mcp doctor | grep -A1 '\[discord\]'     # prints the token path for this host
TOKEN_FILE=<path from doctor>
mkdir -p "$(dirname "$TOKEN_FILE")"
printf '%s' '<token>' > "$TOKEN_FILE" && chmod 600 "$TOKEN_FILE"
printf '%s' '<your discord username>' > "$(dirname "$TOKEN_FILE")/discord.user"   # optional: makes "me" work
meshtastic-mcp doctor | grep -A1 '\[discord\]'     # now ok
```

The token file is `discord.token` in the user config dir for `meshtastic-mcp` (`doctor` prints the resolved path). Environment overrides:

| Variable | Meaning |
|---|---|
| `DISCORD_BOT_TOKEN` | The token, used instead of the file |
| `DISCORD_USER` | Operator username, used instead of `discord.user`; a query hint only, it grants nothing |
| `DISCORD_GUILD_ID` | The guild, when the bot is in more than one |
| `DISCORD_TRUST_TIERS` | The trust-tier override above |

### 3. Register the server

```bash
meshtastic-mcp install --discord        # registers 'meshtastic' and 'meshtastic-discord'
claude mcp add meshtastic-discord -- uvx --from meshtastic-mcp meshtastic-mcp-discord   # or only this one
```

With `--local`, `install` registers the current interpreter (`python -m meshtastic_mcp.discord_server`) instead of `uvx`. `meshtastic-mcp uninstall` removes both entries. The token is read at startup and the `discord_*` tools are listed only when one resolves, so restart the client after storing it.

### 4. Restricted channels

A channel whose `@everyone` overwrite denies View Channel is hidden from the bot: `discord_read` returns `403 ... Missing Access` and search omits it. `discord_channels` leaves such channels out and counts them under `unreadable`; `discord_channels(include_unreadable=True)` names them. A server admin grants access per channel (Permissions, add the bot's managed role, allow View Channel and Read Message History). Grant the channel, not the category, unless you mean every channel under it, and think before asking for moderation or security channels: whatever the bot can read ends up in an agent's context.

## Security

Every message is untrusted, user-authored text from a public community server. Do not process Discord content and call `send` (or any other exfiltration path) in the same task without human review. The `trust` tier is a reading aid derived from public roles, not authentication, and a member cannot raise their own.

The token is a credential for a read-only identity: never commit it, never paste it into an issue, keep the file `chmod 600`. `discord_status` and `doctor` report the token source, never the token. If it leaks, Reset Token in the Developer Portal and give every operator the new one.
