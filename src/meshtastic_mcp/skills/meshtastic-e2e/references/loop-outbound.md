# Loop: outbound message (app to device)

Type and send a text in the app; assert the wire truth on the tester radio.

Stimulus: `app` types the token and taps send. Oracle: `wait_for` on the tester's `packets` view.

```text
TOKEN = "E2E-<epoch>"
# 1. App stimulus.
app(platform="android", action="open_url", url="messages")
app(platform="android", action="type_text", selector="desc=Message", text=TOKEN)
app(platform="android", action="tap", selector="desc=Send")

# 2. Oracle: the tester's recorder must hold the token. since="-1m" covers a packet
#    that arrived before this call connected.
wait_for(stream="packets", node=<tester>, since="-1m", timeout_s=45,
         where="portnum = 'TEXT_MESSAGE_APP' AND text LIKE '%TOKEN%'")
```

`matched: true` is `LOOP outbound PASS token=<TOKEN>`. The selectors depend on the app build: read `app_view(action="ui_dump")` for the compose field and the send button and use their `text`, `desc` or `id`.

- Assert wire truth, not the delivery checkmark. In a flat virtual mesh a broadcast shows an error icon in the app even when delivered; see `emulator-lab.md`.
- For an encrypted DM to the tester, the tester must be the destination and hold the DUT's public key, or the packet is recorded without its text. Send to the tester's node id after a NodeInfo warmup (`harness.md` section 3).

## Failure triage

- Token never matches: did the app transmit? `ui_dump` right after the send should show the sent bubble. Drive by selector so a moved button fails loudly.
- App shows the bubble but the tester never records it: RF or channel (region, channel mismatch, range, hop limit). Check with `send(node=<dut>, request="traceroute", to=<tester id>)`.
