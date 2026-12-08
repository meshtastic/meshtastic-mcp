# Harness rules

The mesh is asynchronous and lossy. These rules keep loops deterministic; every loop reference depends on them.

## 1. Marker tokens

Never assert on generic text. Mint a unique token and look for that: `E2E-<epoch>-<random>`, for example `E2E-1767225600-4821`. It flows through both planes unchanged, so a busy mesh cannot false-positive the assertion.

## 2. Bounded polling

Poll until a deadline; never sleep a fixed time and assert once. Deadline by hop count: 0 to 1 hop 15 s, 2 hops 30 s, 3 or more 45 s; a directed or PKI send 30 s.

- App side: `app_view(platform, action="poll_for_text", token=TOKEN, timeout=30, interval=1)` returns true or false (Android).
- Device side: `wait_for(stream="packets", where="portnum = 'TEXT_MESSAGE_APP' AND text LIKE '%TOKEN%'", node=<radio>, timeout_s=30)` returns `{matched, rows}`. One call holds up to 55 s. A text that reached the radio before the call is handed over when it connects, so send first, then wait.

## 3. NodeInfo warmup for directed and encrypted sends

A directed or PKI send needs both sides to hold the other's current public key. Run `send(request="node_info", to=<node id>)` from each side, or target a node already in both node DBs. Symptom of a cold cache: the send leaves but never decrypts on the far side, or the reply is `PKI_UNKNOWN_PUBKEY`.

## 4. The recorder is the device-side source of truth

The recorder timestamps every packet, log line, telemetry sample and event of a radio while something is connected to it (`wait_for` connects for its whole wait). Read it with `query` (views `packets`, `logs`, `telemetry`, `events`; filter on `ts`, epoch seconds). Its clock is the same one the app-plane captures use, which is how the two planes line up on a failure. Drop `mark_event(label=...)` before and after a stimulus to bound the window. `recorder_status` shows whether capture is running. A radio never sees its own transmissions in `packets`: assert a send on a second radio.

## 5. One connection per radio

A radio takes one operation at a time. A second concurrent call fails fast with `<target> is busy: another device operation is in flight. Retry shortly.`; retry after a short backoff. On a shared bench, `claim` the radios first and pass the `lease` to every call (docs/bench.md). A phone connected to a radio over serial holds its port, so the app and the tools cannot both use it: connect the app over TCP or BLE.

## 6. App primitives

Both tools return `{platform, action, result}`.

| Need | Call |
| --- | --- |
| UI tree | `app_view(platform="android", action="ui_dump")` (iOS: `platform="ios"`) |
| Current screen route | `app_view(platform="android", action="screen")` |
| Screenshot | `app_view(platform, action="screenshot")`; `annotate=True` numbers the elements (Android), `app_view(action="resolve", label=N)` maps a number to x, y |
| Open a screen | `app(platform="android", action="open_url", url="messages")` |
| Tap or type | `app(platform="android", action="tap", selector="text=Send")`, `action="type_text", selector="desc=Message", text=TOKEN, submit=True` |
| Scroll to an element | `app(platform="android", action="scroll", until="text=Nodes")` |
| App log | `app(platform="android", action="clear_logcat")` before the stimulus, then `app_view(platform="android", action="read_logcat", tags=[...], grep=...)` |

Rules:
- Find elements by `selector` (`text=`, `desc=`, `id=`), not coordinates. A selector that matches nothing or several elements does nothing and says so; `match="first"` takes the first of several.
- A text field takes `type_text` only after it is focused; passing `selector` focuses it.
- If `ui_dump` returns nothing useful (WebView, Canvas, mid-animation), take an annotated screenshot and read it, then tap by `label`.
- iOS has `tap` by x, y, `type_text`, `open_url`, `boot`, `screenshot` and `ui_dump`; there is no selector.

## 7. Verdict format

One line per loop, so a caller can parse it:

```
LOOP <name> <PASS|FAIL> token=<...> latency=<ms>
```

On FAIL attach, for the same window: the app `ui_dump` and a screenshot at the deadline, and `query` over `packets` and `logs`. Classify it with `triage.md`.
