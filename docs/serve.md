# Serving a shared bench over HTTP

`meshtastic-mcp serve` runs the MCP server over streamable HTTP on the machine the radios are plugged into. One process owns the serial ports, the recorder and the firmware tree, so every client shares one arbiter instead of each spawning its own stdio child. What sessions do once connected (names, leases, the call log) is in [bench.md](bench.md).

```bash
export MESHTASTIC_MCP_TOKEN_FILE=~/.config/meshtastic-mcp/token   # 0600, 32+ characters
meshtastic-mcp serve --host 0.0.0.0 --port 8765
```

Every request needs `Authorization: Bearer <token>`. There is no anonymous mode: the server refuses to start without a token, rejects one shorter than 32 characters, and rejects a token file that group or other can read. Generate one with `python3 -c 'import secrets; print(secrets.token_urlsafe(32))'`.

The token is a shared secret over plain HTTP, so bind to a trusted LAN or a VPN interface. `--host` takes one address (default `127.0.0.1`) and the server listens only there, so a client on the same machine uses that address too.

## Running it as a service

A systemd user unit keeps the server up across reboots. It needs the environment a stdio client would have set, because capability gates read it at startup: the firmware and Android roots, `ANDROID_HOME`, and a `PATH` that finds `pio`, `adb` and `uhubctl` (include `/usr/sbin`). Save it as `~/.config/systemd/user/meshtastic-mcp.service`.

```ini
[Unit]
Description=meshtastic-mcp bench server
After=network-online.target
StartLimitIntervalSec=0

[Service]
Environment=MESHTASTIC_MCP_TOKEN_FILE=%h/.config/meshtastic-mcp/token
Environment=MESHTASTIC_FIRMWARE_ROOT=%h/src/firmware
Environment=ANDROID_HOME=%h/Android/Sdk
Environment=PATH=%h/.local/bin:%h/.platformio/penv/bin:%h/Android/Sdk/platform-tools:/usr/local/bin:/usr/sbin:/usr/bin:/bin
ExecStart=%h/.local/bin/meshtastic-mcp serve --host 192.168.1.10 --port 8765
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
```

Install it with `systemctl --user daemon-reload && systemctl --user enable --now meshtastic-mcp`, and run `loginctl enable-linger $USER` once, or the unit stops when the last session logs out. The bind address may not exist yet at boot, so `RestartSec` and `StartLimitIntervalSec=0` keep it retrying.

Capabilities are detected once, at startup. A server that starts before a prerequisite is up (a mounted firmware tree, a tool on `PATH`) omits those tools until it restarts. `meshtastic-mcp doctor` flags a server running older code than the checkout.

`MESHTASTIC_MCP_TOOLSETS` and `MESHTASTIC_MCP_READ_ONLY` are read by the server process and shape the tool list for every client; see [toolsets.md](toolsets.md).

## Confirmations over HTTP

Each HTTP client declares its own capabilities, so a client that supports elicitation gets the confirmation prompt wherever it chooses to show it. Nothing proves a person answered, so over HTTP the prompt is not a human gate, and anyone holding the token can run every tool the server exposes. See [safety.md](safety.md#the-confirmation-gate).

## Pointing a client at it

```bash
claude mcp add --transport http meshtastic http://<bench-host>:8765/mcp \
  --header "Authorization: Bearer $(cat ~/.config/meshtastic-mcp/token)"
```

## A client that only speaks stdio

On the bench host, the plain stdio entry finds the running server and bridges to it, so a client registered as `meshtastic-mcp` needs no change. MCP background tasks do not cross the bridge: `build` and `install` run inline there, so add the server over HTTP to use them. `serve` holds a lock on `serve.lock` in the data dir for its whole life and writes its URL and token-file path to `serve.json` beside it; the stdio entry bridges while the lock is held. It does not bridge when the server took its token from `MESHTASTIC_MCP_TOKEN` rather than a file, since the client could not read it, and says so on stderr. `MESHTASTIC_MCP_STANDALONE=1` makes a client run its own server anyway, which then races the bench's for the radios. Nothing starts a server for you.

From another host, bridge explicitly:

```bash
meshtastic-mcp bridge --url http://192.168.1.10:8765/mcp --token-file ~/.config/meshtastic-mcp/token
```

The bridge connects once before it serves, so a server that is down fails the client's start instead of showing an empty tool list, and it warns on stderr when the server's version differs from its own. A client's own `MESHTASTIC_MCP_TOOLSETS` and `MESHTASTIC_MCP_READ_ONLY` still apply on the bridge, on top of the server's.

The prompt for a `confirm`-gated tool reaches the client behind the bridge. A headless client such as `claude -p` answers with the usual `was not confirmed, so nothing ran` refusal.

A client host that cannot open LAN sockets from its interpreter (macOS blocks this per binary under some terminal hosts) can tunnel with `ssh -N -L 18765:<bench-host>:8765 <ssh-host>` and use `http://127.0.0.1:18765/mcp`.

## One owner per bench

The per-port lock and the job registry live inside one process, so one server owns a host: a second `serve` on the same host refuses to start, and stdio clients bridge to the first. Every client shares one job registry, so a `job_id` one client started can be polled from another; see [safety.md](safety.md#jobs-and-long-running-work). Leases and device names are files in the data dir, so they also bind a client that runs standalone.
