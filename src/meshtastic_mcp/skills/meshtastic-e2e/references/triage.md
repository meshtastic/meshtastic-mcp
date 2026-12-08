# Dual-plane failure triage

When a loop reports `LOOP ... FAIL`, the two planes say which one broke. The `triage_e2e_failure` MCP prompt seeds the same workflow with the token and deadline.

## The four buckets

Align the device-plane wire truth with the app-plane UI at the same wall-clock time. Every failure falls into one bucket:

| Bucket | Device plane | App plane | Likely cause |
| --- | --- | --- | --- |
| never-sent | no TX of the token from the sender | none | stimulus bug; sender not configured (region, UDP); wrong port |
| sent-not-received | sender TX present, DUT has no RX | none | mesh not formed (no NodeInfo warmup), multicast not looped, region mismatch |
| received-not-rendered | DUT RX of `TEXT_MESSAGE_APP` with the token | no bubble | app not connected or subscribed, wrong screen, app dropped the packet |
| rendered-not-asserted | DUT RX present | bubble is on screen | oracle bug: wrong screen polled, empty UI tree, token typo |

## Procedure

1. Collect the window around the deadline with `query`, one SELECT per view, filtered on `ts`:
   - `packets`: did a `TEXT_MESSAGE_APP` carrying the token cross the wire, and from which node?
   - `logs`: NAK or `err=5` MAX_RETRANSMIT (expected on a broadcast in a flat mesh, not a delivery failure; see `emulator-lab.md`), config reboot loops, bind errors.
   - `events`: your `mark_event` anchors.
   - App side: `app_view(action="ui_dump")` and `screenshot` at the deadline for connection state and current screen.
2. Correlate by epoch timestamp; recorder rows and app-plane captures share a clock.
3. Classify into one bucket. The bucket picks the fix:
   - never-sent or sent-not-received: device plane (region, UDP, NodeInfo warmup).
   - received-not-rendered: app plane (reconnect with `app(action="launch", address=...)`, confirm the channel).
   - rendered-not-asserted: oracle (take a screenshot and read it when the tree is empty; check the token).
4. Report one line, `root-cause=<bucket>: <detail>`, plus the minimal repro (step, port, token) with the `packets` tail and the screenshot.

## Fast checks

- Mesh formed: `inspect(node=<dut>, what="nodes")` lists the tester. Only itself means NodeInfo warmup or multicast loopback is missing.
- App connected: the Connections screen shows the radio as connected. "Disconnected: Error while receiving data" means the device plane went away; check the node processes or the `sim` session (`sim_status`).
