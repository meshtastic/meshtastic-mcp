# Loop: node sync (device to app)

A node appears on the DUT radio; it must show up in the app's node list.

Stimulus: a real beacon from the TESTER, or a simulated node from `inject`. Oracle: the Nodes screen via `app_view`, with `inspect(what="nodes")` on the DUT as backstop.

## Option A: real beacon

```text
# Open the Nodes screen first.
app(platform="android", action="open_url", url="nodes")

# Make the tester announce itself, then wait for the DUT to learn it.
send(node=<tester>, request="node_info")
NAME = <the tester's long_name, from inspect(node=<tester>, what="summary")>
app_view(platform="android", action="poll_for_text", token=NAME, timeout=45)
```

Match `LOOP node-sync PASS name=<NAME>` on `true`.

## Option B: simulated node, no second radio

Run the DUT as a `sim` session and inject a node with a known name:

```text
sim(action="start", source="meshcon", port=4403)         # returns the session id
app(platform="android", action="launch", address="t10.0.2.2:4403")
inject(session_id=<id>, kind="nodeinfo", args={"id": "!0badf00d", "long_name": "E2E-NODE-1234", "short_name": "E2E1"})
app_view(platform="android", action="poll_for_text", token="E2E-NODE-1234", timeout=30)
```

An injection made before the app connects waits in `inject_queued` (see `sim_status`) and is written once it does.

## Device backstop

`inspect(node=<dut>, what="nodes")` shows the device's own node DB, independent of the app. For the sim, `sim_status(session_id=<id>)` shows `connected` and `injected`.

## Failure triage

- Node in the DUT's node DB but not in the app: app node-list bug (filter, dedup, render).
- Node missing from the DB too: it never arrived (range, channel) or the injection failed.
