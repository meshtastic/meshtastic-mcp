# Topology and wiring

A closed loop needs two endpoints: a radio the tools drive and observe (the TESTER) and the radio the app connects to (the DUT). The app is under test; the tester is the rest of the mesh.

| Role | Connection | Driven by |
| --- | --- | --- |
| TESTER radio | USB serial | `send`, `wait_for`, `query`, `inspect` |
| DUT radio | BLE, USB serial or TCP | the app |
| Phone or emulator | adb | `app`, `app_view` |

A serial port takes one connection at a time, so one radio cannot be both tester and DUT. With one radio:
- Connect the app over TCP to a `meshtasticd` native node and keep the physical radio as tester. `MESHTASTIC_MCP_TCP_HOST` lists such a node in `devices`.
- Or make the physical radio the DUT (app over BLE) and use a second radio or a native node as tester.

Both radios need the same region and primary channel or no traffic flows. Compare `inspect(node=<radio>, what=["lora", "channels"])` on each.

## USB switch fleet

A hub with per-port power switching (uhubctl) gives more radios on one host and power control for the resilience loop (`loop-resilience.md`). Check hub support with `uhubctl_list` and `doctor`. The tools are `uhubctl_list`, `uhubctl_power` and `uhubctl_cycle`; powering off and cycling need `confirm=True`.

Pin a role to a hub port when several radios share a VID:

```bash
export MESHTASTIC_UHUBCTL_LOCATION_NRF52=1-1.3
export MESHTASTIC_UHUBCTL_PORT_NRF52=3
```

then `uhubctl_cycle(role="nrf52", confirm=True)`. On Linux, uhubctl needs its udev rules and the `dialout` group to run without root (`doctor` warns when they are missing).

## Preflight

```text
devices()                                           # at least one tester radio
inspect(node=<tester>, what=["lora", "channels"])   # region and primary channel
inspect(node=<dut>, what=["lora", "channels"])      # must match the tester
```

```bash
adb devices                                         # phone attached
adb shell pm list packages | grep meshtastic        # app installed
```
