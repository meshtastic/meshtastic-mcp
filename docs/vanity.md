# Vanity identities — chosen NodeNums and app colours

A Meshtastic node on a PKI firmware build does not get told its number. It
derives it:

```
public_key  = X25519(private_key, 9)
my_node_num = crc32(public_key)                # NodeDB.cpp::createNewIdentity
node id     = "!%08x" % my_node_num
app colour  = the low 24 bits of that number, read straight as RGB
```

Both steps are one-way, so a *chosen* id — or a chosen colour, which is the same
thing over fewer bits — means searching the keypair space until one lands.
[mvgrind](https://github.com/miketweaver/mvgrind) does that search on the GPU.
This server drives it, checks every hit with its own arithmetic, and writes the
winning key to a radio.

The colour is not a Meshtastic-specific invention layered on top: every client
paints a node with those 24 bits. `nodeColorsFromNum` in Meshtastic-Android's
`NodeColors.kt` and `Color.swift` in Meshtastic-Apple agree, down to the
black-or-white foreground each picks for legibility. So `!8adc143c` is crimson
in both apps, and picking a colour is just a pattern over the id.

## Tools

| Tool | Needs | What it does |
|---|---|---|
| `preview_vanity_identity` | — | Preview derived node id + colour from a local `key_file`, or poll a grind `job_id` (private keys stay on disk). |
| `start_vanity_grind` | `mvgrind` | Launch a grind in the background, get a `job_id`. |
| `stop_vanity_grind` | `mvgrind` | Stop a grind; keep what it already found. |
| `apply_vanity_identity` | — | Write a key from a `job_id` + `hit_index` or local `key_file` to a device, moving it to the matching NodeNum. |

Grinding is capability-gated on the binary; preview and apply register under the `rf` toolset so a
key ground on a friend's GPU is still inspectable and applicable via `key_file` without passing
raw private keys in MCP tool arguments.

## A worked run

```python
start_vanity_grind(color="crimson", tol=6)  # -> {"job_id": "ea27…"}
preview_vanity_identity(
    job_id="ea27…"
)  # -> hits[0].node_id "!19d70f3f", verified true (no secret echoed)
apply_vanity_identity(job_id="ea27…", hit_index=0, port="/dev/ttyUSB0", confirm=True)
# or from a local 0600 key file:
# apply_vanity_identity(key_file="/path/to/key.txt", port="/dev/ttyUSB0", confirm=True)
# -> {"changed": true, "node_id": "!19d70f3f", "verified": true}
```

`pattern` constrains the id, `color` the colour, and they compose:

| ask | what it means |
|---|---|
| `pattern="dc80"` | id starts `!dc80` |
| `pattern="dc801051"` | that exact id |
| `pattern="dc80****"` | the same as the prefix, spelled out |
| `pattern="dc80,801f,d0f0"` | a set — any of them wins, at no extra cost |
| `color="crimson"` / `color="#dc143c"` | a node the apps paint crimson |
| `color="teal", tol=6` | near enough to teal, ~2000x fewer keys |

`tol` is free to check and lands a hit far sooner: exact `crimson` averages
~17 M keys, `crimson` ±6 averages ~8 K. On an Apple M4 (~92 M keys/s via Apple's
OpenCL) a full 8-digit id averages about 48 s; a tolerant colour is instant.

The two constraints **share bits** — id nibbles 3-8 *are* the colour channels —
so `pattern="dc80"` already pins red to `0x80`. An impossible pair is rejected
before any grinding, and the reason lands verbatim in the job log:

```
the id pattern and that color disagree on the red channel:
the pattern needs (byte & 0xff) == 0xef, the color needs 0x00-0x08
```

## Every hit is re-derived here

`parse_hits` recomputes the public key and the CRC-32 with this repo's own
X25519 ladder (RFC 7748, `vanity.py`) and `zlib.crc32` — code that shares
nothing with the grinder's OpenCL kernels. A hit whose key does not actually
produce the id it claims comes back `verified: false`, and must not be applied.
That is a grinder bug, not a near miss.

The same arithmetic backs `preview_vanity_identity`, so a key file from anywhere can be
checked before it touches a radio.

## Applying a key: what actually happens

`apply_vanity_identity` sends a `security` config set carrying the new `private_key`
with **`public_key` cleared**. That clearing is the whole trick. In
`AdminModule.cpp`:

```cpp
if (config.security.private_key.size != 32) {
    nodeDB->generateCryptoKeyPair();
} else if (config.security.public_key.size == 0) {
    nodeDB->generateCryptoKeyPair(config.security.private_key.bytes);
}
```

Send a new private key *and* echo back the old 32-byte public key and **neither
branch fires**: the node keeps the old public key, the old NodeNum, and a DH key
that no longer matches. The write appears to succeed and changes nothing.

With the public key empty the firmware re-derives it, `createNewIdentity()`
recomputes `my_node_num`, drops the old identity from the node DB, and
`saveChanges(…, requiresReboot=true)` reboots the board ~7 s later. `apply_vanity_identity`
reconnects afterwards and reads `my_node_num` back — which doubles as the
empirical PKI check: a build compiled with `MESHTASTIC_EXCLUDE_PKI_KEYGEN` never
moves, and shows up as a mismatch rather than as firmware-version archaeology.

Two preconditions the tool enforces rather than discovering the hard way:

- **`lora.region` must be set.** `generateCryptoKeyPair` refuses to derive keys
  while the region is `UNSET`, so the write would be a silent no-op.
- **The key must be clamped.** The firmware signs with a clamped copy of the
  scalar, so an unclamped key yields a node whose signatures do not verify
  against its own public key. mvgrind only emits clamped keys.

### This is an identity change, not a setting

The old NodeNum is *removed* from the node's own DB. Peers keep DMing the old
public key until they see the new NodeInfo. Anything that named the old node —
an `admin_key` entry on another radio, a channel binding, a DM history — has to
be re-pointed. Keep the old private key if you want a way back. Hence
`confirm=True`, `destructiveHint`, and the up-front `previous_node_id` in the
result.

A 32-bit id is also not an identity: anyone can grind a different key with the
same id. It is a cosmetic label; security comes from the signature.

## Installing mvgrind

```sh
git clone --recursive https://github.com/miketweaver/mvgrind
cd mvgrind && make && make test
```

Then put `mvgrind` on `PATH`, or point `$MESHTASTIC_MCP_MVGRIND` at the binary.
`doctor` prints the command for this platform and reports where it resolved.

**macOS needs a small patch until [miketweaver/mvgrind#2](https://github.com/miketweaver/mvgrind/pull/2)
lands.** Upstream probes for `getrandom(2)` with `__has_include(<sys/random.h>)`;
macOS ships that header but declares only `getentropy()` in it, so a stock
`make` dies with *"call to undeclared function 'getrandom'"*. Seed from
`getentropy()` there instead — same fails-closed CSPRNG guarantee, no
`/dev/urandom` dependency:

```c
#if __has_include(<sys/random.h>)
#include <sys/random.h>
#if defined(__APPLE__)          /* the header is there; getrandom(2) is not */
#define MV_HAVE_GETENTROPY 1
#else
#define MV_HAVE_GETRANDOM 1
#endif
#endif
```

```c
#ifdef MV_HAVE_GETENTROPY       /* in fill_random(), beside the getrandom block */
    size_t got_off = 0;
    while (got_off < n) {
        size_t chunk = (n - got_off) > 256 ? 256 : (n - got_off);
        if (getentropy(buf + got_off, chunk) != 0)
            break;
        got_off += chunk;
    }
    have = (got_off == n);
#endif
```

With that, it builds and `--selftest` passes against Apple's OpenCL.

## Handling keys

Everything a grind produces is **private-key material**:

- Hits land in `<MCP data dir>/grinds/<job_id>.keys`, mode `0600`.
- The job log holds the same keys — mvgrind prints hits to stdout — also `0600`.
- `preview_vanity_identity` and `stop_vanity_grind` strip raw private keys and grinder log
  tails from MCP tool responses; pass `job_id` or a local `key_file` path to
  `apply_vanity_identity` so private keys never pass through the model's context. Treat the
  hit file and job log on disk as secrets.
- Never run `mvgrind` by hand in a repo checkout without `-o`: it appends to
  `found.txt` in the current directory, which is the sort of file that gets
  committed by accident.
