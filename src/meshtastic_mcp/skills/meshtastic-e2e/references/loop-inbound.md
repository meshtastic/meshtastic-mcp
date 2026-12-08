# Loop: inbound message (device to app)

A mesh peer sends a text; the app must render the bubble.

Stimulus: `send` from the TESTER. Oracle: `app_view(action="poll_for_text")` on the messages screen.

```text
TOKEN = "E2E-<epoch>"
# 0. Put the target conversation on screen.
app(platform="android", action="open_url", url="messages")
app_view(platform="android", action="screen")            # confirm the messages route

# 1. Stimulus: broadcast from the tester (add to="!<dut node id>" for a directed DM).
send(node=<tester>, text=TOKEN)

# 2. Oracle: bounded poll for the token (deadline per harness.md).
app_view(platform="android", action="poll_for_text", token=TOKEN, timeout=30)
```

`true` is `LOOP inbound PASS token=<TOKEN> latency=<ms>`; `false` is `LOOP inbound FAIL`. On iOS read `app_view(platform="ios", action="ui_dump")` in a loop until the token appears.

- A directed DM needs the NodeInfo warmup in `harness.md` section 3, or the phone cannot decrypt it.
- A broadcast lands on the primary channel; the app must be viewing that channel.

## Failure triage

On FAIL capture both planes for the same window: `app_view(action="screenshot")` and `query(sql="SELECT ts, from_node, portnum, text FROM packets WHERE ts > epoch(now()) - 120 ORDER BY ts")`. Token in `packets` but not in the app is an app-side bug (parse, render, wrong channel). Token absent from `packets` means the send never reached the DUT (region or channel mismatch, hop count, NodeInfo warmup). More in `triage.md`.
