# Vanity identities: chosen NodeNums and app colors

A node on a PKI firmware build derives its number from its keypair:

```
public_key  = X25519(private_key, 9)
my_node_num = crc32(public_key)
node id     = "!%08x" % my_node_num
app color   = the low 24 bits of the node number, read as RGB
```

Both steps are one-way, so a chosen id (or color, which is the same bits) means searching keypairs until one lands. [mvgrind](https://github.com/miketweaver/mvgrind) does that on the GPU. This server drives it, re-checks every hit with its own arithmetic, and writes the winning key to a radio. Android and Apple paint a node with those same 24 bits, so `!8adc143c` is crimson in both.

## Needs

- Grinding: the `mvgrind` binary and an OpenCL driver. It is found at `$MESHTASTIC_MCP_MVGRIND`, then on `PATH`. `doctor` prints the build command for this host and where it resolved.
- `vanity_preview` and `vanity_apply` always register, so a key ground on someone else's GPU can still be inspected and applied.
- The `rf` toolset (see [toolsets.md](toolsets.md)).

## Tools

| Tool | What it does |
| --- | --- |
| `vanity_preview` | The node id and color a private key produces, and whether it is clamped. No device, no GPU. |
| `vanity_grind_start` | Start a grind in the background and return a `job_id`. |
| `job(job_id)` | Status, progress and the verified hits so far. |
| `vanity_grind_stop` | Stop a grind and keep what it found. |
| `vanity_apply` | Write a key to a device, moving it to the matching NodeNum. Needs `confirm=True`. |

```python
vanity_grind_start(color="crimson", tol=6)  # {"job_id": "ea27..."}
job("ea27...")  # hits[0].node_id "!19d70f3f", verified true
vanity_apply(private_key=hits[0]["private_key_hex"], port="/dev/ttyUSB0", confirm=True)
# {"changed": true, "node_id": "!19d70f3f", "verified": true}
```

`pattern` constrains the id and `color` the color, and they compose:

| Ask | Meaning |
| --- | --- |
| `pattern="dc80"` | id starts `!dc80` |
| `pattern="dc801051"` | that exact id |
| `pattern="dc80****"` | the prefix, spelled with wildcards |
| `pattern="dc80,801f,d0f0"` | a set; any one wins at no extra cost |
| `color="crimson"` or `color="#dc143c"` | a node the apps paint crimson |
| `color="teal", tol=6` | near teal, about 2000 times fewer keys |

`tol` widens the color by that much per channel and lands a hit far sooner: exact crimson averages about 17 M keys, crimson plus or minus 6 about 8 K. Other arguments: `count` (hits to find), `device` (OpenCL device) and `timeout_s` (default 900; 0 runs until stopped).

The two constraints share bits, since id nibbles 3 to 8 are the color channels. `pattern="dc80"` already pins red to `0x80`. An impossible pair is rejected before any grinding, and the reason lands in the job log.

## Every hit is re-derived

`parse_hits` recomputes the public key and the CRC-32 with this repo's own X25519 ladder (RFC 7748) and `zlib.crc32`, code that shares nothing with the grinder's OpenCL kernels. A hit whose key does not produce its claimed id comes back `verified: false` and must not be applied. The same arithmetic backs `vanity_preview`.

## Applying a key

`vanity_apply` sends a `security` config set with the new `private_key` and `public_key` cleared. Clearing it is required: firmware derives the public key only when it is empty, and a write that echoes the old public key changes nothing. The firmware then recomputes `my_node_num`, drops the old identity from the node DB and reboots in about 7 seconds. With `verify=True` (default) the tool reconnects and reads the number back, which also detects a build compiled without PKI keygen: its number never moves, and the call reports a mismatch.

Preconditions the tool enforces:

- `lora.region` must be set. Firmware will not derive keys while the region is `UNSET`.
- The key must be clamped. Firmware signs with a clamped copy of the scalar, so an unclamped key yields signatures that do not verify against its own public key. mvgrind emits only clamped keys.

This is an identity change, not a setting. The old NodeNum is removed from the node's own DB, peers keep sending to the old public key until they see the new NodeInfo, and anything naming the old node (an `admin_key` entry on another radio, a channel binding, DM history) must be re-pointed. The result carries `previous_node_id`; keep the old private key if you want a way back. A 32-bit id is a cosmetic label, not an identity: anyone can grind another key with the same id.

## Failure modes

| Symptom | Fix |
| --- | --- |
| `vanity_grind_start` unavailable | `mvgrind` is not resolvable. Run `doctor`, or set `MESHTASTIC_MCP_MVGRIND`. |
| Grind rejected as impossible | The pattern and color disagree on a channel. Read the job log and loosen one. |
| `vanity_apply` reports a mismatch | The firmware build lacks PKI keygen, or `lora.region` is unset. |
| A hit is `verified: false` | A grinder bug. Do not apply it. |
| mvgrind fails to build on macOS with `getrandom` undeclared | The header lacks it; seed from `getentropy()` instead (upstream tracks this as miketweaver/mvgrind#2). |

## Handling keys

Everything a grind produces is private-key material.

- Hits land in `<data dir>/grinds/<job_id>.keys` at mode `0600`. The job log holds the same keys, also `0600`.
- `job` on a grind returns keys inline, because `vanity_apply` consumes them. They pass through the model's context, so treat the transcript accordingly.
- Never run `mvgrind` by hand in a repo checkout without `-o`: it appends to `found.txt` in the current directory, which gets committed by accident.
