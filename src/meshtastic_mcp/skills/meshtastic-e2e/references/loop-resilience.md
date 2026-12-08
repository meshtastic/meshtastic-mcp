# Loop: resilience and fault injection (uhubctl)

Power-cycle a radio mid-conversation; the mesh and the app must recover.

Needs a USB hub with per-port power switching and `uhubctl` installed (`topology.md`). Power off and cycle need `confirm=True`; do not auto-approve them. Pin each role to a hub port so a cycle hits the intended radio, and do not cut the DUT under an active BLE bond unless that is the scenario.

## A: peer drops, app shows offline then online

```text
# 1. Run loop-inbound once so the app lists the tester as online.
# 2. Find the tester's hub port.
uhubctl_list()
# 3. Cut power; the app must mark the node offline.
uhubctl_power(action="off", location="1-1.3", port=3, confirm=True)
# Poll app_view(platform="android", action="ui_dump") for up to 60 s until the tester's row shows offline or a stale last-heard time.
# 4. Restore power; the radio must come back with the same node number.
uhubctl_power(action="on", location="1-1.3", port=3)
devices()                                  # the tester re-enumerates under the same name
inspect(node=<tester>)                     # same node_num as before
```

`uhubctl_cycle(location=..., port=..., delay_s=2, confirm=True)` does off then on in one call.

PASS: the app marks the node offline, then shows it again after power returns, with an unchanged `node_num`.

## B: relay drops mid-route

With a three-node line (DUT, RELAY, TESTER), power-cycle RELAY while a message is in flight. Use a marker token and the `loop-outbound.md` oracle on the far end; the message must arrive once the path heals.

## C: config survives a hard reset

Cut power (not a clean reboot) and read `inspect(what=["lora", "channels"])` afterwards; region, channel and modem preset must be unchanged.

## Failure triage

- App never marks the node offline: its liveness threshold is too lax or it reads a cached node. Cross-check with `inspect(what="nodes")` on a different radio.
- Device recovers, app stays offline: app reconnect or refresh bug.
- `node_num` changed after power restore: identity or flash problem on the radio, not the app.
