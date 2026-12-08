# RF power meter

Measures the absolute transmit power of a Meshtastic node's PA with an ImmersionRC RF Power Meter v2 over USB. It answers "how many dBm, and where does the PA stop tracking the configured `lora.tx_power`", which the uncalibrated RTL-SDR in [rf-oracle.md](rf-oracle.md) cannot. The reading is a bench regression check (meter accuracy about 0.5 dB plus a hand-entered attenuator value), not EMC-lab compliance.

## Needs

- The meter: a USB CDC device, VID `0x04D8`, PID `0x000A`. It is found by VID/PID, or pass `meter_port`. No extra dependency; the driver is plain `pyserial`.
- For `pa_sweep`, a Meshtastic node cabled to the meter through an attenuator.
- The `rf` toolset (see [toolsets.md](toolsets.md)). The tools always register, so `pa_meter_status` can report a missing meter. `doctor` shows meter presence.

## Tools

| Tool | Kind | Purpose |
| --- | --- | --- |
| `pa_meter_status` | read | Detect the meter and report its version, stored frequency and a live average and peak reading. Returns `{present: false, detail}` with no meter. |
| `pa_measure` | meter only | Read min, mean and max dBm over N samples at a band, with no Meshtastic device driven. It selects the band's calibration curve on the meter (transient), so it is not read-only. |
| `pa_sweep` | destructive, `confirm=True` | Step `lora.tx_power`, key a burst at each step, measure the PA, and return a configured-vs-measured table plus a compression and saturation analysis. |

`band` takes a region name (`"US"`, `"EU_868"`) or MHz (`"868"`), snapped to the nearest calibration point. Arguments and return shapes are in [tools.md](tools.md).

```python
pa_meter_status()  # meter awake? noise floor?
pa_measure(band="868", samples=20)  # spot-check a signal generator or an external TX
pa_sweep(powers=[2, 8, 14, 20], attenuator_db=30, confirm=True)
```

Call `pa_meter_status` before a sweep. The meter runs on a battery and powers itself off on an idle timeout; the USB device then vanishes and re-enumerates on power-up, usually on the same port. A missing meter means asleep: wake it and rescan.

## `pa_sweep`

For each value in `powers` the sweep writes `lora.tx_power`, keys `burst_repeat` broadcast bursts (about 200 bytes each, so airtime is seconds long), and samples the meter. It captures the noise floor first and keeps only samples above floor plus `floor_margin_db` (default 5 dB) as TX-active. `band` defaults to the node's region.

- **Attenuator.** Pick `attenuator_db` so the highest step minus the pad stays under the meter's +31 dBm absolute maximum. The sweep refuses otherwise. More than 30 s above +27 dBm is out of spec and can damage the meter. The correction is added to every reading, so a raw noise floor read through a pad is inflated; pass `attenuator_db=0` for the unreferenced floor.
- **Duty cycle.** `override_duty_cycle=True` (default) lifts the node's duty-cycle limit in every region for the run. Pass `False` to keep it.
- **Restore.** On exit it restores `tx_power` and the duty-cycle override unless `restore_config=False`. Each restore runs on its own, and a failure is listed in `restore_errors`. If a step and a restore both fail, the sweep raises a `PaSweepError` naming both.
- **Firmware.** A `lora.tx_power` change applies live on firmware 2.8.0 and later. For older firmware pass `reboot_between_steps=True`.
- **TX linger.** Each burst holds the node's port open `tx_linger_s` so the broadcast politeness delay and the airtime finish before the close-triggered DTR reset drops the queued TX. Left `None`, it is derived from the live preset's airtime (about 7 s on LONG_FAST, about 18 s on LONG_SLOW). It dominates sweep time, and the value used is echoed in the result.
- **Silent steps.** A step with no TX-active sample lands in `silent_steps_dbm`. That can be a dead PA, but a queued packet can also transmit after the sampling window closes, so rerun spaced out before concluding it is silent.

Range is -20 to +30 dBm through the meter's internal 30 dB attenuator. The noise floor reads about -25 dBm at 868 and 900 MHz; that is the log-detector floor, not zero. For constant-envelope LoRa bursts the average reading is the primary number and the peak is a cross-check (`peak=True` on `pa_measure` reads peak).

## Failure modes

| Symptom | Cause and fix |
| --- | --- |
| `{present: false}` | Not attached, or asleep. Wake the meter and rescan. |
| `{present: true, port, error}` | The meter did not answer. Replug it. |
| Sweep refuses to start | Top power minus `attenuator_db` exceeds +31 dBm. Raise the pad. |
| Every step is in `silent_steps_dbm` | No RF reaching the meter, or the port closed before the TX. Check the cable, and raise `tx_linger_s` or `settle_s`. |
| Wrong power at 915 MHz | There is no 915 MHz calibration point; US915 work uses the 900 MHz curve. |

## Calibration curves

The meter stores 16 per-frequency curves and has no continuous tuning, so any target frequency snaps to the nearest one:

```text
index:  0    1    2     3     4     5      6      7 ...                              15
MHz:   35    72   433   868   900   1200   2400   5600 5650 5700 5750 5800 5850 5900 5950 6000
```

Region to frequency resolution is `pa_sweep.resolve_band_mhz`, which takes the center of a region's allocation from `lora_compliance.REGIONS`. The driver itself speaks MHz only.

## Wire protocol

Line-based ASCII, commands end in `\n` and are case-insensitive. A reply is a value line then `OK`, a bare `OK`, or `ERROR`. The driver requires the trailing `OK` after every value reply and raises on anything else, so a desynced stream never returns a stale value.

| Command | Meaning | Example value |
| --- | --- | --- |
| `V` | firmware version | `RFPowerMeterv2 1.0.11` |
| `D` | current average power (dBm) | `-26.450439` |
| `E` | current peak power (dBm) | `-25.9596` |
| `F` | stored frequency (MHz) | `35` |
| `F<idx>` | set the active curve; echoes the MHz | `900` |
| `S` | persist settings (bare `OK`, no value line) | |

- `F<idx>` switches the active curve immediately but leaves the LCD and a bare `F` query on the old value until `S` persists it. The driver sends `F<idx>` twice, 200 ms apart, as the ExpressLRS tooling does.
- Attenuator offsets are never sent to the meter; they are added in software.
- Hold one connection for a whole measurement. Reopening per reading races the re-enumeration. About 10 to 12 Hz (50 ms between commands) polls reliably.

Reference implementations: [ExpressLRS/RfPowerMeter](https://github.com/ExpressLRS/RfPowerMeter) and [SunjunKim/rf_power_meter_logger](https://github.com/SunjunKim/rf_power_meter_logger).
