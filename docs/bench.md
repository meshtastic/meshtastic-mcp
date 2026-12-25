# Running a shared bench

A bench is one host with radios attached and several agents or people using them. This page covers what keeps them from colliding. The server itself (token, systemd unit, bridging) is in [serve.md](serve.md); wiring boards and the tiered test suite is in [bench-setup.md](bench-setup.md).

## Names, leases and calls

- Each radio gets a stable name, `<model>-<last four hex of its node id>`, the first time a connection reaches it. Every tool takes the name in place of a port, as `node` or `port`, and it follows the board across re-enumeration. `devices()` lists them without opening a port. Rename one with `meshtastic-mcp devices --name <port-or-name> <new-name>`.
- `claim` takes a radio for one session. Another session's device calls on it are refused until `release`, or until the lease runs out. A lease follows the board into its bootloader, and covers `uhubctl_power` off and `uhubctl_cycle` on the hub port behind it. Pass the handle `claim` returned as `lease` on your own calls. A person lists leases with `meshtastic-mcp leases` and ends one with `meshtastic-mcp leases --break <name>`.
- One call per serial port runs at a time. A second call fails at once with a "busy" error rather than queuing, so retry it.
- Anything longer than a minute runs as a job. The tool returns a `job_id`, and `job` follows it.

## Checking the host

`meshtastic-mcp doctor`, or the `doctor` tool, checks every prerequisite and prints the command that fixes each gap. On a bench it also reports:

- `serve`: whether this host's `serve` runs the code in the checkout. A server started before the last pull shows as degraded, with the restart command.
- `install-source`: whether the installed package tracks the checkout. An editable install does.
- A binary found outside the server's `PATH` shows as degraded, not missing, with the fix.
- `udisks` (Linux only): whether this user may mount and eject a UF2 drive; see [firmware-builds.md](firmware-builds.md#headless-linux-bench).

## Reading the server log

Every tool call leaves one line in the server's log: the tool, its target, the client, how long it took, and for a failure, why. No argument value is logged except the target. On a systemd bench:

```bash
journalctl --user -u meshtastic-mcp.service --since -1h -o cat | grep meshtastic_mcp.calls
```
