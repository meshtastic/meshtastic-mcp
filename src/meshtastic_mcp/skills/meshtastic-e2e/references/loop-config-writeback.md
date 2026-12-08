# Loop: config write-back (app to device)

Change a setting in the app; it must persist on the DUT radio, in RAM and in flash.

Stimulus: the app's config screen. Oracle: `inspect` on the DUT before and after, and again after a reboot.

```text
# 1. Baseline.
inspect(node=<dut>, what="lora")

# 2. App stimulus: open the screen by deep link and change one control.
app(platform="android", action="open_url", url="settings/lora")
app(platform="android", action="tap", selector="text=Hop limit")      # then pick a new value
app_view(platform="android", action="screen")                          # confirm the route

# 3. Device oracle: the new value landed.
inspect(node=<dut>, what="lora")

# 4. Flash persistence: reboot and read again.
admin(node=<dut>, action="reboot", confirm=True)                       # waits until the radio answers
inspect(node=<dut>, what="lora")
```

Verdict: `LOOP config-writeback PASS field=<x> value=<new> persisted=<yes|no>`.

## Port contention

If the phone is connected to the DUT over serial, `inspect` and the app cannot hold the port together. Connect the app over BLE or TCP so the tools can read, or read the setting from the app's own UI while it is connected and use `inspect` after it disconnects.

## What to test

- A value the app owns: `lora.hop_limit`, `lora.region`, `device.role`, a channel name or URL (`inspect(what="url")`).
- A negative case: set an invalid value in the app; the device must reject or clamp it and the app must show the error, with no silent divergence.

## Failure triage

- New value in the app, old on the device: the write never reached the radio (admin session passkey, `is_managed`). Read `query` over `logs`.
- Correct after the write, reverted after reboot: it reached RAM only; the flash write failed.
