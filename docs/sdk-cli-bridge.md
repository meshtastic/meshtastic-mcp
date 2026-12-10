# Kotlin SDK device backend

An optional backend that drives a radio through the [Meshtastic Kotlin SDK](https://github.com/meshtastic/meshtastic-sdk)'s headless JVM sample CLI instead of the Python `meshtastic` library. It gives the SDK's engine (BLE, TCP, USB serial, two-stage handshake, NodeDB, ACK correlation) as an alternate path for `inspect` and `send`. It is available only when the CLI resolves, so a plain install is unaffected.

## Setup

Build the SDK CLI once:

```bash
git clone https://github.com/meshtastic/meshtastic-sdk
cd meshtastic-sdk && ./kotlin package -m cli -f executable-jar
```

Then point the server at it with either:

- `MESHTASTIC_MCP_SDK_CLI`: the absolute path to the jar (`build/tasks/_cli_executableJarJvm/cli-jvm-executable.jar`), or to a launcher script.
- `MESHTASTIC_SDK_ROOT`: a meshtastic-sdk checkout; the jar's path is derived from it.

With neither set, a `cli` on `PATH` is used when it is an `installDist` launcher (`bin/cli` beside `lib/cli-<version>.jar`).

The jar runs under `$JAVA_HOME/bin/java`, or the `java` on `PATH`, and needs Java 21 or later. `meshtastic-mcp doctor` prints the command it resolved.

A checkout that still builds with Gradle (no `project.yaml` at its root) has no jar: build it with `./gradlew :samples:cli:installDist`, and `MESHTASTIC_SDK_ROOT` finds its `samples/cli/build/install/cli/bin/cli` launcher.

## Using it

Set `MESHTASTIC_MCP_BACKEND=sdk` and `inspect` (summary and nodes) and `send` (text only) run through the CLI. Every other operation, including `configure` and `admin`, raises an error saying the SDK backend does not support it yet.

A target is `tcp:host[:port]`, `serial:port[:baud]` or `ble:needle`. A `tcp://host` URL or a bare serial device path also works.

## How it works

A separate JVM process owns the radio link. The backend first tries one long-lived `cli mcp` session (stdio MCP) that keeps the radio connected, so reads after the first take milliseconds. If the CLI was built without `mcp`, it falls back to one-shot `cli --json` runs.

A one-shot run emits NDJSON, one `{"type","ts","data"}` envelope per line, ending in a `done` (`data:{reason,exit}`) or `error` (`data:{code,message}`) envelope. The backend parses the stream, and a device-level failure surfaces as a tool error, not a crash.
