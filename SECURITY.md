# Security policy

## Reporting a vulnerability

Report security issues privately through GitHub Security Advisories
(<https://github.com/meshtastic/meshtastic-mcp/security/advisories/new>), not a public issue. We aim to acknowledge within a few days.

## Threat model

An agent using this server can erase and reflash real radios, and it reads text that strangers wrote. [docs/safety.md](docs/safety.md) covers the controls in full; these are the boundaries the project treats as security-relevant.

**The confirmation gate.** Every destructive tool is annotated `destructiveHint`; the tools that reboot, erase or reflash a board (listed in [docs/safety.md](docs/safety.md)) are also `confirm`-gated. `confirm=True` is an argument an agent can pass for itself, so the human gate is the elicitation prompt the server sends when the client can ask. Irreversible tools ask a person even with `confirm=True`, unless the server runs with `MESHTASTIC_MCP_CONFIRM=agent`. Any path that bypasses the gate is a security bug.

**The serve token.** Over `meshtastic-mcp serve` each client declares its own capabilities, so the prompt is not a human gate there. The bearer token is the boundary, and anyone holding it can run every tool the server exposes. See [docs/serve.md](docs/serve.md).

**Untrusted mesh content.** Private data (device identity, config, channel URL), untrusted content and an exfiltration path are all present in a full session.

| Leg | Tools |
| --- | --- |
| Private data | `inspect`, `configure`, `config_snapshot`, `set_channel_url` |
| Untrusted content | `query`, `wait_for` and `job`: recorder rows, packet payloads and logs from remote nodes. `app` and `app_view`: app screens and logcat, which echo node names and messages. `cot_relay_status`: callsigns supplied by TAK clients. `ble_sniff_stop`: BLE device names, chosen by whoever owns the broadcasting radio, so it needs no mesh membership, only proximity. The `discord_*` tools: messages from anyone on the public Meshtastic Discord (the per-message `trust` tier is a reading aid, not authentication). |
| Exfiltration | `send` broadcasts a mesh message. |

A hostile node can embed instructions in a packet payload. An agent that reads that payload next to the channel URL and holds `send` can be talked into broadcasting the URL or the node list. Tools that return remote-authored text are annotated `openWorldHint: true` so clients can see untrusted content enter the session, and `send` is `destructiveHint: true` so clients prompt before broadcasting. Never let an agent read untrusted content and `send` in the same task without human review.

## Tools with elevated risk

- `vendor` passes argument lists to `esptool`, `nrfutil` and `picotool`. The gate covers destructive subcommands wherever they sit in the list, but every argument must come from a trusted source, never from mesh content.
- `recorder_export` writes to an arbitrary `dest_dir` on the server's host. Keep it inside an expected directory.
- `vanity_grind_start` and `job` produce and return private key material. Hits are written to `<MCP data dir>/grinds/<job_id>.keys` and the job log, both mode `0600`, and pass through the model's context. Treat the transcript and those files as secrets.
- `vanity_apply` replaces a device's identity: NodeNum, keypair and color. Peers must re-learn the new key. Keep the previous private key if you want a way back. See [docs/vanity.md](docs/vanity.md).
- Never log or transmit location or cryptographic keys.
