# BLE sniffer

Off-device capture of the phone-to-node Bluetooth LE link with an nRF Sniffer dongle. It is the independent check for "the app says no devices found while the node says advertising": a third radio settles which end is wrong. It is receive only, and the sniffer firmware has no transmit command, so there is no BLE counterpart to `inject_frame`.

## Needs

- An nRF52840 Dongle (PCA10059) running Nordic's nRF Sniffer for Bluetooth LE firmware (USB VID `0x1915`, PID `0x522A`). The bootloader PID `0x521F` cannot capture. The PID match is narrow on purpose: Meshtastic nRF52840 boards share Nordic's VID, and a VID-only match would open a capture on a live node's serial port. Any other sniffer board, such as a DK behind a J-Link VCOM, works with an explicit `port=`.
- Nordic's `nrfutil-ble-sniffer` plugin: `nrfutil install ble-sniffer`. It is resolved from `$MESHTASTIC_MCP_BLE_SNIFFER`, then `$NRFUTIL_HOME/bin`, then `~/.nrfutil/bin`, then `PATH`. `adafruit-nrfutil` and the legacy pip `nrfutil` have no `ble-sniffer` subcommand and cannot substitute.
- The `rf` toolset (see [toolsets.md](toolsets.md)). `ble_sniff_start` and `ble_sniff_stop` register only when a dongle is attached, and a missing plugin does not hide them. `ble_sniff_status` always registers, so it can report a missing dongle or plugin, and `doctor` names the fix.

## Tools

| Tool | What it does |
| --- | --- |
| `ble_sniff_status` | Dongles attached, plugin resolved, captures running. `transmit_supported` is always `false`. |
| `ble_sniff_start` | Start a background capture and return a `job_id`. |
| `job(job_id)` | Status plus a summary of everything captured so far. A running capture reports live advertisers. |
| `ble_sniff_stop` | Stop a capture. The pcap so far is kept and summarized. |

```python
ble_sniff_status()  # ready? which port?
job = ble_sniff_start(duration_s=30)  # passive, every advertiser
job(job["job_id"])  # works mid-capture
ble_sniff_stop(job["job_id"])  # early stop; the pcap is kept
```

`duration_s=0` runs until `ble_sniff_stop`. Other arguments:

- `follow=<address>` locks onto one advertiser and follows it into its connection, capturing an app session's GATT traffic instead of only advertisements.
- `only_advertising` and `rssi_cut_off` cut noise on a busy band.
- `scan_follow_rsp` makes the sniffer transmit SCAN_REQ to solicit scan responses. It is off by default so a capture cannot perturb what it observes.

Every result carries the pcap path. Open it in Wireshark for the per-packet view the summary flattens. A terminated capture is still a valid file.

## Reading a capture

A Meshtastic node is identified by service UUID, not name:

| Platform | Service UUID | Name |
| --- | --- | --- |
| ESP32 (NimBLE) | in the advertisement | in the advertisement |
| nRF52 (Bluefruit) | in the advertisement | scan response only |

The summary merges every PDU type per advertiser address, and `likely_meshtastic` keys off the mesh service UUID (`6ba1b218-15a8-461f-9fa8-5dcae273eafd`), never a name. A passive capture routinely shows `likely_meshtastic: true` with `names: []` for an nRF52 node. That is correct; pass `scan_follow_rsp=True` to get the name.

- CRC-failing packets are counted in `crc_bad` and excluded from the advertiser rows, so a corrupt frame cannot invent a device.
- `address_type` comes only from PDUs the advertiser itself sent. A SCAN_REQ or CONNECT_IND contributes the address, never the type.
- Data-channel packets inside an established connection are counted in `data_channel_packets`, which is evidence a connection is live, but not dissected.
- Spans use the pcap record timestamps, not the sniffer's 32-bit microsecond clock, which wraps about every 71 minutes.
- Only sniffer protocol version 3 (nRF Sniffer 4.x, `nrfutil` 0.16) is decoded; anything else counts as unparsed. The pcap link type is 272 (`LINKTYPE_NORDIC_BLE`).

## Failure modes

| Symptom | Fix |
| --- | --- |
| `ble_sniff_start` is not offered | No dongle attached (VID `0x1915`, PID `0x522A`). Run `ble_sniff_status` or `doctor`. |
| `ble_sniff_start` errors that the plugin is missing | Run `nrfutil install ble-sniffer`. |
| Capture fails with a usage error | The wrong `nrfutil` was resolved; set `MESHTASTIC_MCP_BLE_SNIFFER` to the plugin binary. |
| Wireshark's interface list hides the dongle | The extcap shim and `nrfutil` core versions differ. `nrfutil self-upgrade`, then `nrfutil ble-sniffer bootstrap`. The CLI path this server uses is unaffected. |
| Wireshark shows every packet as bad | Filter on `nordic_ble.crcok == 1`; `btle.crc.incorrect` is never populated for this link type. |

## Untrusted output

`job` on a capture and `ble_sniff_stop` return BLE device names, which are arbitrary text from any radio in range. Do not process a captured name and call `send` in the same agentic task without human review. See `SECURITY.md`.
