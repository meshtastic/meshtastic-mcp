# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Entry point for `python -m meshtastic_mcp` and the `meshtastic-mcp` console script.

Default (no args): run the MCP server over stdio.
Subcommands:
  install [--client C] [--local] [--print]   register this server in an MCP client's config
                                (default client: claude-code, user scope) + install skills
  uninstall [--client C] [--purge-skills]    remove the server registration (and optionally skills)
  doctor [--json]               probe external deps and print how to acquire any missing ones
  skills install/uninstall [--dest DIR]      copy/remove the bundled agent skills
                                (default: ~/.agents/skills)
  provision [--dir DIR]         clone missing source repos (firmware/android/apple) and
                                print the export commands to activate them

  -- Read-only device/hardware queries (no MCP server needed) --
  devices [--all] [--json]                  list connected Meshtastic devices
  boards [--arch ARCH] [--query Q]          list PlatformIO board environments
    boards get ENV                          show full metadata for one board env
  info PORT [--json]                        firmware version / region / node info
  nodes PORT [--json]                       mesh peers visible to this node
  meshmap summary|nodes|links|relays|traceroutes|topology|link-quality|noise-floor|mobility|
          mqtt|reach|packet|redundancy|corrupt|fei|frame-rssi|sampled-noise|query|snapshot
          [--db PATH] [--since T] [--until T] [--json]
                                            analyse meshtasticd's MeshMap database
  meshmap record [--port PORT] [--db PATH]  record one from a node's receive reports

Examples:
  meshtastic-mcp devices
  meshtastic-mcp boards --arch esp32s3 --query heltec
  meshtastic-mcp boards get heltec-v3
  meshtastic-mcp info /dev/ttyUSB0
  meshtastic-mcp nodes /dev/ttyUSB0
"""

from __future__ import annotations

import argparse
import json as _json_mod
import math
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

_SKILLS_SRC = Path(__file__).resolve().parent / "skills"
_DEFAULT_SKILLS_DEST = Path.home() / ".agents" / "skills"

# Candidate .env files loaded (in order) when a MESHTASTIC_* var is not set.
# Each file may contain `export KEY=value` or `KEY=value` lines.
_ENV_CANDIDATES = [
    Path.home() / ".config" / "meshtastic-mcp" / ".env",
    Path.home() / ".local" / "share" / "meshtastic-mcp" / "repos" / ".env",
]


def _load_env_files() -> None:
    """Load MESHTASTIC_* env vars from candidate .env files (first-found wins per key).

    Only sets vars that are not already present in the environment, so explicit
    env vars (from the shell, MCP client config, etc.) always take precedence.
    Any line not matching `[export] KEY=value` is silently ignored.
    """
    _kv = re.compile(r"^\s*(?:export\s+)?(MESHTASTIC_\w+)=(.+)")
    for path in _ENV_CANDIDATES:
        if not path.is_file():
            continue
        try:
            for raw in path.read_text().splitlines():
                m = _kv.match(raw)
                if m and m.group(1) not in os.environ:
                    os.environ[m.group(1)] = m.group(2).strip().strip("\"'")
        except OSError:
            pass


def _bundled_skill_names() -> list[str]:
    if not _SKILLS_SRC.is_dir():
        return []
    return sorted(p.name for p in _SKILLS_SRC.iterdir() if p.is_dir())


def _skills_install(dest: Path) -> int:
    if not _SKILLS_SRC.is_dir():
        print(f"no bundled skills found at {_SKILLS_SRC}", file=sys.stderr)
        return 1
    dest.mkdir(parents=True, exist_ok=True)
    installed = []
    for pack in _SKILLS_SRC.iterdir():
        if not pack.is_dir():
            continue
        target = dest / pack.name
        shutil.rmtree(target, ignore_errors=True)
        shutil.copytree(pack, target)
        installed.append(pack.name)
    print(f"installed {len(installed)} skill(s) into {dest}: {', '.join(installed)}")
    return 0


def _skills_uninstall(dest: Path) -> int:
    removed = []
    for name in _bundled_skill_names():
        target = dest / name
        if target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
            removed.append(name)
    if removed:
        print(f"removed {len(removed)} skill(s) from {dest}: {', '.join(removed)}")
    else:
        print(f"no bundled skills found in {dest}")
    return 0


# ---------------------------------------------------------------------------
# MCP client registration (install / uninstall the server)
# ---------------------------------------------------------------------------


# Where common MCP clients keep their `mcpServers` JSON config.
def _client_config_path(client: str, scope: str) -> Path:
    home = Path.home()
    if client == "claude-code":
        return (home / ".claude.json") if scope == "user" else (Path.cwd() / ".mcp.json")
    if client == "claude-desktop":
        if sys.platform == "darwin":
            return (
                home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
            )
        if os.name == "nt":
            return Path(os.environ.get("APPDATA", home)) / "Claude" / "claude_desktop_config.json"
        return home / ".config" / "Claude" / "claude_desktop_config.json"
    if client == "cursor":
        return (
            (home / ".cursor" / "mcp.json")
            if scope == "user"
            else (Path.cwd() / ".cursor" / "mcp.json")
        )
    if client == "windsurf":
        return home / ".codeium" / "windsurf" / "mcp_config.json"
    raise ValueError(f"unknown client {client!r}")


def _server_entry(local: bool, env: dict[str, str]) -> dict:
    """The mcpServers entry for this server. `local` registers the current
    interpreter (`python -m meshtastic_mcp`, for editable/dev installs); the
    default is the zero-install `uvx meshtastic-mcp`."""
    if local:
        entry: dict = {"command": sys.executable, "args": ["-m", "meshtastic_mcp"]}
    else:
        entry = {"command": "uvx", "args": ["meshtastic-mcp"]}
    if env:
        entry["env"] = env
    return entry


def _load_json_config(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = _json_mod.loads(path.read_text() or "{}")
    except _json_mod.JSONDecodeError as exc:
        raise SystemExit(
            f"{path} is not valid JSON ({exc}); refusing to edit. "
            f"Fix it, or use --print to copy the snippet manually."
        ) from exc
    return data if isinstance(data, dict) else {}


def _install(args) -> int:
    name = args.name
    entry = _server_entry(args.local, dict(args.env or []))
    if args.print:
        print(_json_mod.dumps({"mcpServers": {name: entry}}, indent=2))
        return 0
    path = Path(args.config) if args.config else _client_config_path(args.client, args.scope)
    config = _load_json_config(path)
    servers = config.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise SystemExit(f"{path}: 'mcpServers' is not an object; refusing to edit.")
    action = "updated" if name in servers else "registered"
    servers[name] = entry
    if args.dry_run:
        print(f"[dry-run] would write to {path}:")
        print(_json_mod.dumps({"mcpServers": {name: entry}}, indent=2))
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_json_mod.dumps(config, indent=2) + "\n")
    print(f"{action} MCP server '{name}' in {path}")
    print(f"  command: {entry['command']} {' '.join(entry['args'])}")
    if not args.no_skills:
        _skills_install(args.skills_dest)
    print("\nRestart your MCP client to pick up the change.")
    return 0


def _uninstall(args) -> int:
    name = args.name
    path = Path(args.config) if args.config else _client_config_path(args.client, args.scope)
    config = _load_json_config(path)
    servers = config.get("mcpServers")
    if isinstance(servers, dict) and name in servers:
        del servers[name]
        path.write_text(_json_mod.dumps(config, indent=2) + "\n")
        print(f"unregistered MCP server '{name}' from {path}")
    else:
        print(f"MCP server '{name}' not found in {path}")
    if args.purge_skills:
        _skills_uninstall(args.skills_dest)
    return 0


def _default_provision_dir() -> Path:
    try:
        from platformdirs import user_data_dir

        return Path(user_data_dir("meshtastic-mcp")) / "repos"
    except Exception:
        return Path.home() / ".local" / "share" / "meshtastic-mcp" / "repos"


_REPOS = [
    # (env_var, dir_name, clone_url, sentinel)
    (
        "MESHTASTIC_FIRMWARE_ROOT",
        "firmware",
        "https://github.com/meshtastic/firmware",
        "platformio.ini",
    ),
    (
        "MESHTASTIC_ANDROID_ROOT",
        "Meshtastic-Android",
        "https://github.com/meshtastic/Meshtastic-Android",
        "gradlew",
    ),
    (
        "MESHTASTIC_APPLE_ROOT",
        "Meshtastic-Apple",
        "https://github.com/meshtastic/Meshtastic-Apple",
        "Meshtastic.xcworkspace",
    ),
]


def _provision(base_dir: Path) -> int:
    base_dir.mkdir(parents=True, exist_ok=True)
    exports: list[str] = []
    ok = True

    for env_var, dir_name, clone_url, sentinel in _REPOS:
        existing = os.environ.get(env_var)
        if existing:
            print(f"  {env_var} already set → {existing}")
            exports.append(f"export {env_var}={existing}")
            continue

        dest = base_dir / dir_name
        if dest.is_dir() and (dest / sentinel).exists():
            print(f"  {dir_name}: already cloned at {dest}")
        else:
            print(f"  cloning {clone_url} → {dest}")
            try:
                subprocess.run(
                    ["git", "clone", "--recurse-submodules", clone_url, str(dest)],
                    check=True,
                )
            except subprocess.CalledProcessError:
                print(f"  ERROR: failed to clone {clone_url}", file=sys.stderr)
                ok = False
                continue

        exports.append(f"export {env_var}={dest}")

    # Write to both the repos dir and the canonical config location so
    # `meshtastic-mcp` CLI picks them up automatically in future runs.
    env_content = "\n".join(exports) + "\n"
    env_file = base_dir / ".env"
    env_file.write_text(env_content)

    config_env = Path.home() / ".config" / "meshtastic-mcp" / ".env"
    config_env.parent.mkdir(parents=True, exist_ok=True)
    config_env.write_text(env_content)

    print()
    print("Add to your shell profile (or source this block):")
    print()
    for line in exports:
        print(f"  {line}")
    print()
    print(f"Auto-loaded by meshtastic-mcp CLI: {config_env}")
    print(f"Sourceable shell file:              {env_file}")
    print(f"  source {env_file}")

    return 0 if ok else 1


# ---------------------------------------------------------------------------
# Read-only CLI command implementations
# ---------------------------------------------------------------------------


def _print_result(data: object, as_json: bool) -> None:
    """Pretty-print a dict/list as JSON or a human table."""
    if as_json:
        print(_json_mod.dumps(data, indent=2, default=str))
        return
    if isinstance(data, list):
        for item in data:
            _print_result(item, as_json=False)
            print()
    elif isinstance(data, dict):
        for k, v in data.items():
            print(f"  {k:<24} {v}")
    else:
        print(data)


def _cmd_devices(args) -> int:
    from meshtastic_mcp import devices as _devices

    result = _devices.list_devices(include_unknown=args.all)
    if not result:
        print("no devices found" + (" (try --all to see all serial ports)" if not args.all else ""))
        return 0
    if args.json:
        print(_json_mod.dumps(result, indent=2, default=str))
        return 0
    for d in result:
        flag = " [meshtastic]" if d.get("likely_meshtastic") else ""
        desc = d.get("description") or ""
        vid = d.get("vid") or ""
        print(f"  {d['port']}{flag}  {desc}  {vid}")
    return 0


def _cmd_boards(args) -> int:
    # boards get ENV
    if getattr(args, "boards_cmd", None) == "get":
        from meshtastic_mcp import boards as _boards

        try:
            result = _boards.get_board(args.env)
        except Exception as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        _print_result(result, getattr(args, "json", False))
        return 0

    # boards list
    from meshtastic_mcp import boards as _boards

    board_list = _boards.list_boards(
        architecture=args.arch,
        query=args.query,
        actively_supported_only=args.supported,
    )
    if not board_list:
        print("no boards matched")
        return 0
    if args.json:
        print(_json_mod.dumps(board_list, indent=2, default=str))
        return 0
    print(f"  {'env':<30} {'arch':<12} {'display_name'}")
    print("  " + "-" * 70)
    for b in board_list:
        arch = b.get("architecture") or ""
        print(f"  {b['env']:<30} {arch!s:<12} {b.get('display_name', '')}")
    return 0


def _cmd_info(args) -> int:
    from meshtastic_mcp import info as _info

    try:
        result = _info.device_info(args.port)
    except Exception as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    if args.json:
        print(_json_mod.dumps(result, indent=2, default=str))
        return 0
    # human-readable summary
    print(f"  port            {result.get('port')}")
    print(f"  hw_model        {result.get('hw_model')}")
    print(f"  firmware        {result.get('firmware_version')}")
    print(f"  region          {result.get('region')}")
    print(f"  node_num        {result.get('my_node_num')}")
    print(f"  long_name       {result.get('long_name')}")
    print(f"  short_name      {result.get('short_name')}")
    print(f"  primary_channel {result.get('primary_channel')}")
    print(f"  num_nodes       {result.get('num_nodes')}")
    return 0


def _cmd_nodes(args) -> int:
    from meshtastic_mcp import info as _info

    try:
        result = _info.list_nodes(args.port)
    except Exception as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    if args.json:
        print(_json_mod.dumps(result, indent=2, default=str))
        return 0
    print(
        f"  {'node_num':<12} {'short':<6} {'long_name':<30} {'hw_model':<25} {'snr':<6} last_heard"
    )
    print("  " + "-" * 95)
    for n in result:
        user = n.get("user") or {}
        ts = n.get("last_heard")
        heard = str(ts) if ts else "—"
        snr = n.get("snr") or "—"
        print(
            f"  {n.get('node_num', '')!s:<12} "
            f"{user.get('short_name', ''):<6} "
            f"{user.get('long_name', ''):<30} "
            f"{user.get('hw_model', ''):<25} "
            f"{snr!s:<6} "
            f"{heard}"
        )
    return 0


def _cmd_capture_stats(args) -> int:
    """Compute the realism stat schema for a capture (SQLite / JSONL / preset)."""
    from meshtastic_mcp.replay import capture as _capture
    from meshtastic_mcp.replay import metrics as _metrics
    from meshtastic_mcp.replay import sim as _sim

    src = args.source
    try:
        if src in _sim.PRESETS or src == "sim":
            profile = "meshcon" if src == "sim" else src
            cap = _sim.generate(
                nodes=args.sim_nodes, days=args.sim_days, seed=args.sim_seed, profile=profile
            )
        elif src.endswith(".jsonl"):
            cap = _capture.from_recorder_jsonl(src)
        else:
            cap = _capture.from_sqlite(src, limit_nodes=0)
    except Exception as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    stats = _metrics.capture_stats(cap)
    # observation-level extras only the SQLite packet_seen table carries
    if not (src in _sim.PRESETS or src == "sim" or src.endswith(".jsonl")):
        try:
            stats["observed"] = _metrics.sqlite_extra_stats(_capture._resolve_db(src))
        except Exception:
            pass
    if args.json:
        print(_json_mod.dumps(stats, indent=2, default=str))
        return 0
    dec = sum(stats["portnum_mix"].values()) or 1
    print(
        f"capture: {stats['label']}  ({stats['packets']} pkts, {stats['span_hours']} h, "
        f"{stats['nodes']['count']} nodes, {stats['pkts_per_hour']} pkts/hr)"
    )
    print(f"  encrypted: {stats['encrypted_fraction']}   tak_packets: {stats['tak_packets']}")
    print("  portnum mix:")
    for name, n in list(stats["portnum_mix"].items())[:10]:
        print(f"    {name:<16} {n:>8}  ({100 * n / dec:4.1f}%)")
    txt = stats["text"]["len"]
    print(
        f"  text: n={stats['text']['n']} p50={txt['p50']} p90={txt['p90']} max={txt['max']} "
        f"dm={stats['text']['dm_fraction']}"
    )
    print(
        f"  talker skew (top1/top10): {stats['talker_skew']['top1pct_share']} / "
        f"{stats['talker_skew']['top10pct_share']}"
    )
    print(f"  position interval p50: {stats['position']['interval_s']['p50']} s")
    tel = stats["telemetry"]
    print(f"  telemetry variants: {tel['variant_mix']}")
    ch = tel["chutil"]
    print(f"  chutil p50/p90/max: {ch['p50']}/{ch['p90']}/{ch['max']}")
    if tel["env_fields"]:
        print(f"  env fields: {tel['env_fields']}")
    rx = stats["rx"]
    if rx["rssi"]["n"]:
        print(f"  rx snr p50={rx['snr']['p50']}  rssi p50={rx['rssi']['p50']}")
    return 0


def _cmd_watch(args) -> int:
    """Live-tail a recorder JSONL stream. Ctrl-C to stop."""
    import time

    from meshtastic_mcp import log_query

    key = {"logs": "lines", "packets": "packets", "events": "events"}[args.stream]

    def query(start, end="now"):
        if args.stream == "logs":
            return log_query.logs_window(start=start, end=end)
        if args.stream == "packets":
            return log_query.packets_window(start=start, end=end)
        return log_query.events_window(start=start, end=end)

    print(f"Watching {args.stream} (Ctrl-C to stop)…", file=sys.stderr)
    seen: set[str] = set()
    try:
        # Prime with recent history so we don't replay the whole buffer.
        last = time.time()
        while True:
            window = query(start=last - args.interval - 1, end="now")
            for rec in window.get(key, []):
                # Dedupe by a stable signature (ts + a short content slice).
                sig = f"{rec.get('ts')}-{str(rec.get('line') or rec.get('id') or rec)[:60]}"
                if sig in seen:
                    continue
                seen.add(sig)
                line = (
                    rec.get("line") if args.stream == "logs" else _json_mod.dumps(rec, default=str)
                )
                print(line)
            # Bound the dedupe set so it doesn't grow without limit.
            if len(seen) > 5000:
                seen = set(list(seen)[-2000:])
            last = time.time()
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print("\nstopped.", file=sys.stderr)
        return 0


def _build_replay_session(args):
    """Resolve CLI args into a started-but-not-served ReplaySession (testable)."""
    from meshtastic_mcp.replay import ReplayParams, ReplaySession
    from meshtastic_mcp.replay import capture as replay_capture
    from meshtastic_mcp.replay import sim as replay_sim

    if args.source in ("sim", *replay_sim.PRESETS):
        import time as _t

        override = _json_mod.loads(args.profile) if args.profile else None
        preset = "meshcon" if args.source == "sim" else args.source
        prof = replay_sim.preset_profile(preset, override)
        start = int(_t.time()) - args.days * 86400  # end "now" like replay_start
        cap = replay_sim.generate(
            nodes=args.nodes, days=args.days, seed=args.seed, start=start, profile=prof
        )
    elif args.source.endswith(".jsonl"):
        cap = replay_capture.from_recorder_jsonl(args.source)
    else:
        cap = replay_capture.from_sqlite(args.source)

    params = ReplayParams(
        host=args.host,
        port=args.port,
        rate=args.rate,
        duration=args.duration,
        speed=args.speed,
        loop=args.loop,
        node_delay=args.node_delay,
        announce_interval=args.announce_interval,
        stats_interval=args.stats_interval,
        dupe_every=args.dupe_every,
        firmware_edition=args.edition,
        firmware_version=args.firmware_version,
        mdns=False if args.no_mdns else None,
        local_metrics_interval=args.local_metrics_interval,
        beacon_listen=getattr(args, "beacon_listen", False),
    )
    if args.fuzz:
        from meshtastic_mcp.replay import fuzz as replay_fuzz

        params.fuzz = replay_fuzz.from_spec(args.fuzz)
    return ReplaySession("cli", cap, params)


def _cmd_replay(args) -> int:
    """Serve a replay session in the foreground. Ctrl-C to stop."""
    import time

    from meshtastic_mcp.replay.engine import _status_dict

    try:
        sess = _build_replay_session(args)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    sess.start()
    st = _status_dict(sess)
    print(f"serving {st['capture']}: {st['packets_total']} packets, {st['nodes']} nodes")
    print(f"mode: {st['mode']}  loop: {st['loop']}")
    print(f"connect: {', '.join(st['connect'])}")
    if st["mdns"]:
        m = st["mdns"]
        label = m["display_name"] if m["advertised"] else f"off ({m['error']})"
        print(f"mdns: {label}")
    if st["local_metrics"]:
        print(f"local device metrics: every {int(st['local_metrics']['interval_s'])}s")
    # stdout is block-buffered when piped; surface the connect info immediately
    sys.stdout.flush()
    print("Ctrl-C to stop…", file=sys.stderr)
    try:
        while not sess.state.ended:
            time.sleep(args.status_interval)
            st = _status_dict(sess)
            print(
                _json_mod.dumps(
                    {
                        "connected": st["connected"],
                        "client": st["client"],
                        "packets_sent": st["packets_sent"],
                        "target_rate": st["target_rate"],
                        "achieved_rate": st["achieved_rate"],
                        "uptime_s": st["uptime_s"],
                    }
                ),
                flush=True,
            )
        print("replay complete.", file=sys.stderr)
        return 0
    except KeyboardInterrupt:
        print("\nstopped.", file=sys.stderr)
        return 0
    finally:
        sess.stop()


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _fmt_evidence(ev: dict, resolved: bool) -> str:
    """Why a node is a neighbour, counts first; the relay byte's resolver method last."""
    byte = f"0x{ev['relay_byte']:02x}"
    parts = []
    if resolved:
        p, d = ev["own_packets"], ev["own_packets_direct"]
        own = f"heard directly {d} of its {_plural(p, 'own packet', 'own packets')}"
        parts.append(own if p else "none of its own packets heard")
    parts.append(f"relayed {_plural(ev['relayed_copies'], 'copy', 'copies')}")
    if resolved:
        parts.append(f"in {_plural(ev['traceroute_copies'], 'traceroute', 'traceroutes')}")
    others = ", ".join(ev["shares_relay_byte_with"])
    if others:
        parts.append(
            f"shares relay byte {byte} with {others}" if resolved else f"{byte} candidates {others}"
        )
    to = f" -> {ev['relay_byte_resolved_id']}" if ev["relay_byte_resolved_id"] else ""
    if ev["relay_byte_split"]:
        to += f", split by {ev['relay_byte_split']}"
    return f"    evidence: {' / '.join(parts)}  (relay byte {byte}: {ev['relay_byte_method']}{to})"


def _fmt_snr(stats: dict | None) -> str:
    return "-" if not stats else f"{stats['mean']:+.1f} dB (n={stats['n']})"


def _fmt_hop_node(h: dict) -> str:
    """A route hop's node; an unknown one (a relay that did not add itself) as `unknown`, with
    its relay byte when that relay sent us the copy."""
    if h["node_id"]:
        return str(h["node_id"])
    return f"unknown(0x{h['relay_byte']:02x})" if "relay_byte" in h else "unknown"


def _fmt_hop_snr(snr: float | None) -> str:
    return "?" if snr is None else f"{snr:+.1f} dB"


def _fmt_pos(p: dict | None) -> str:
    if p is None:
        return ""
    at = (
        "(withheld; --precise shows it)"
        if p.get("withheld")
        else f"{p['latitude']:.5f},{p['longitude']:.5f}"
    )
    err = f" ±{p['uncertainty_m']:g} m" if p["uncertainty_m"] else ""
    age = ""
    if p["age_s"] is not None:
        age = f", {p['age_s'] / 60:.0f} min old" if p["age_s"] < 3600 else ""
        age = age or f", {p['age_s'] / 3600:.1f} h old"
    ahead = ", clock ahead" if p["clock_ahead"] else ""
    return f"  at {at}{err} ({p['source']}{age}{ahead})"


def _decimals(x: float) -> int:
    """Decimal places that keep one significant figure of `x` > 0."""
    return max(0, -math.floor(math.log10(x)))


def _edges(text: str) -> list[float]:
    """`--bands 10,40` as [10.0, 40.0]."""
    try:
        return [float(x) for x in text.split(",") if x.strip()]
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not a list of distances: {text!r}") from exc


def _fmt_km(m: float | None, err: float | None, units: str = "km") -> str:
    """A distance in metres shown in `units` (km or mi) to the uncertainty's scale; within
    ~err when err is at least the distance."""
    from meshtastic_mcp.meshmap import METRES_PER_UNIT

    if m is None:
        return "-"
    scale = METRES_PER_UNIT[units]
    if not err:
        return f"{m / scale:.2f} {units}"
    e = err / scale
    if err >= m:
        return f"within ~{e:.{_decimals(e)}f} {units}"
    places = min(3, _decimals(e))
    return f"{m / scale:.{places}f} {units} ±{e:.{places}f}"


def _fmt_fspl(k: dict) -> str:
    if k["fspl_db"] is not None:
        return f"{k['fspl_db']} dB"
    if k["fspl_db_range"] is not None:
        near, far = k["fspl_db_range"]
        return f"{near}-{far} dB"
    return "-"


def _relay_snr_flag(f: dict) -> str:
    if f["relay_snr_note"]:
        return f"  relay SNR {f['relay_snr_note']}"
    if not f["relay_snr_implausible"]:
        return ""
    heard = [c for c in f["relay_candidate_snrs"] if c["id"] != f["relay_resolved_id"]]
    others = "".join(f", {c['id']} at {c['own_snr_db']:+g} dB" for c in heard)
    named = (
        f"{f['relay_resolved_id']} reaches us at {f['relay_own_snr_db']:+g} dB"
        if f["relay_own_snr_db"] is not None
        else "no node on its byte fits"
    )
    return f"  RELAY SNR IMPLAUSIBLE: {named}, this frame {f['snr']:+g} dB{others}"


def _meshmap_text(cmd: str, r: dict) -> None:
    for note in r.get("notes", []):
        print(f"note: {note}")
    if cmd == "summary":
        print(f"{r['db']}  schema v{r['schema_version']}  {r['span_hours']} h")
        for s in r["sessions"]:
            print(
                f"  session {s['started_at']}: {s['our_node_id']} fw {s['firmware']} "
                f"{s['region_name']} {s['modem_preset_name'] or 'custom'} "
                f"SF{s['spread_factor']} {s['bandwidth_khz']:g} kHz 4/{s['coding_rate']}"
            )
        print(f"  tables: {r['tables']}")
        print(
            f"  frames: {r['frames_by_decoded']}  senders: {r['senders']}  self: {r['self_frames']}"
        )
    elif cmd == "nodes":
        for n in r["nodes"]:
            old = " pre-2.3" if n["pre_2_3"] else ""
            kind = "neighbour" if n["neighbour"] else "mqtt-only" if n["mqtt_only"] else "origin"
            if n["via_mqtt_frames"]:
                old += f"  via mqtt {n['via_mqtt_frames']}"
            print(
                f"  {n['node_id']}  {n['role_name'] or '?':<12} "
                f"{kind:<9}  "
                f"originated {n['frames_originated']:>6} hops {n['origin_hops']}  "
                f"direct {n['direct']['count']:>5} {_fmt_snr(n['direct']['snr'])}  "
                f"relayed {n['relayed_copies']:>5}  fail {n['decode_failures']}{old}"
                f"{_fmt_pos(n['position'])}"
            )
    elif cmd == "links":
        for k in r["links"]:
            src = k["src_id"] or "/".join(c["node_id"] for c in k.get("candidates", [])) or "?"
            how = f" ({k['method']})" if "method" in k else ""
            flag = "  POSSIBLE COLLISION" if k.get("possible_collision") else ""
            print(
                f"  {k['evidence']:<10} {src}{how} -> {k['dst_id'] or 'us'}  "
                f"samples {k['samples']:>5}  {_fmt_snr(k['snr'])}{flag}"
            )
    elif cmd == "relays":
        for e in r["relays"]:
            who = e["resolved_id"] or "/".join(c["node_id"] for c in e["candidates"]) or "unknown"
            flag = "  POSSIBLE COLLISION" if e["possible_collision"] else ""
            if e["split_nodes"]:
                parts = ", ".join(f"{s['node_id']} {s['copies']}" for s in e["split_nodes"])
                flag = f"  SPLIT by {e['split']}: {parts}"
            elif e["outlier_copies"]:
                flag += f" ({e['outlier_copies']} outlier copies)"
            if e["collision_proven"]:
                flag += f"  PROVEN: repeated in {e['repeat_in_packet']['packets']} packets"
            if e["via_mqtt_copies"]:
                flag += f"  via mqtt {e['via_mqtt_copies']} ({e['via_mqtt_airtime_ms']} ms)"
            if e["route_append"] in ("never", "mixed"):
                flag += (
                    f"  TRACEROUTE: {e['route_append'].upper()} adds itself"
                    f" ({e['traceroutes_not_appended']} not, {e['traceroutes_appended']} did"
                    + "".join(f" {n}" for n in e["traceroutes_appended_by"])
                    + ")"
                )
            print(
                f"  0x{e['relay_byte']:02x} {who} ({e['method']})  copies {e['copies']}  "
                f"first {e['first_copies']} (sole {e['sole_copies']})  "
                f"redundant {e['redundant_copies']} (after strong "
                f"{e['redundant_after_strong']})  self {e['self_echoes']}  "
                f"corrupt {e['corrupt_copies']}  "
                f"airtime {e['airtime_ms']} ms (redundant {e['redundant_airtime_ms']}){flag}"
            )
    elif cmd == "topology":
        print(f"  nodes: {r['node_counts']}")
        for n in r["nodes"]:
            name = n["short_name"] or n["long_name"] or ""
            print(
                f"  {n['kind']:<19} {n['id']:<12} {name:<6} {n['role_name'] or ''}"
                f"{_fmt_pos(n['position'])}"
            )
            if "neighbour_evidence" in n:
                print(_fmt_evidence(n["neighbour_evidence"], n["nodenum"] is not None))
        for k in r["links"]:
            if k["kind"] == "neighbour":
                flag = ""
                if k.get("split"):
                    flag = f"  split from 0x{k['relay_byte']:02x} by {k['split']}"
                elif k["possible_collision"]:
                    flag = f"  POSSIBLE COLLISION, {k['outlier_frames']} outlier frames"
                print(
                    f"  {k['source']} -> {k['target']}  heard {k['frames']}  "
                    f"in {_fmt_snr(k['snr'])}  out {_fmt_snr(k['outbound_snr'])}  "
                    f"echoes {k['self_echoes']}"
                    f"  {_fmt_km(k['distance_m'], k['distance_uncertainty_m'])}{flag}"
                )
            elif k["kind"] == "mqtt":
                print(f"  {k['source']} ~> {k['target']}  mqtt  count {k['count']}  ({k['note']})")
            elif k["kind"] == "observed":
                print(
                    f"  {k['source']} .> {k['target']}  observed {k['count']}  "
                    f"snr {_fmt_snr(k['snr'])}  reverse {_fmt_snr(k['reverse_snr'])}"
                    f"  {_fmt_km(k['distance_m'], k['distance_uncertainty_m'])}"
                )
            else:
                print(
                    f"  {k['source']} => {k['target']}  count {k['count']}  hops {k['hops_used']}"
                    f"  {_fmt_km(k['distance_m'], k['distance_uncertainty_m'])}"
                )
    elif cmd == "link_quality":
        print(f"  floor {r['floor_db']} dB ({r['floor_source']}), SF{r['spread_factor']}")
        for k in r["links"]:
            s, rssi = k["snr"], k["rssi"]
            med = "-" if s is None else f"{s['median']:+.2f} dB sd {k['snr_stddev']}"
            print(
                f"  {k['id']:<12} {k['short_name'] or '':<6} frames {k['frames']:>5}  "
                f"snr {med}  rssi {'-' if rssi is None else rssi['median']} dBm  "
                f"{'SATURATED ' if k['saturated'] else ''}margin {k['margin_db']}  "
                f"out {_fmt_snr(k['outbound_snr'])}  asym {k['asymmetry_db']}  "
                f"dist {_fmt_km(k['distance_m'], k['distance_uncertainty_m'])}  "
                f"fspl {_fmt_fspl(k)}"
                f"{'  COLLISION PROVEN' if k['collision_proven'] else ''}"
                f"{'  OUTBOUND ONLY' if k['outbound_only'] else ''}"
                + "".join(f"  cr 4/{c['cr']} x{c['frames']}" for c in k["coding_rates"])
            )
            print(_fmt_evidence(k["neighbour_evidence"], k["nodenum"] is not None))
    elif cmd == "noise_floor":
        print(f"  copies below {r['snr_below']:g} dB: {r['copies']}  overall {r['noise_dbm']}")
        for b in r["buckets"]:
            n = b["noise_dbm"]
            print(
                f"  {b['start_iso']}  median {n['median']} dBm  [{n['min']}, {n['max']}]"
                f"  n={n['n']}"
            )
    elif cmd == "mqtt":
        print(
            f"  via-MQTT copies {r['copies']}  packets {r['packets']}  mqtt-only origins"
            f" {r['mqtt_only_origins']}  also over RF {r['also_rf_origins']}"
        )
        for g in r["gateways"]:
            name = f" {g['short_name']}" if g["short_name"] else ""
            print(
                f"  gateway {g['id']}{name} (0x{g['relay_byte']:02x} {g['method']})"
                f"  {g['confidence'].upper()}  packets {g['packets']} ({g['share']:.0%})"
                f"  origins {g['origins']}  hops used {g['hops_used']}"
                f" (uplink >= {g['uplink_hops_min']}): {g['note']}"
            )
            if g["nonstandard_hops"]:
                print(f"    NONSTANDARD HOPS: {g['nonstandard_packets']} entered with no hops used")
            if g["reinjections"]["packets"]:
                n = g["reinjections"]["packets"]
                print(f"    reinjections: {n} packet{'s' if n != 1 else ''}")
            for o in g["mqtt_only"]:
                print(f"    mqtt-only {o['id']} {o['short_name'] or ''}  packets {o['packets']}")
            for o in g["also_rf"]:
                print(
                    f"    also RF   {o['id']} {o['short_name'] or ''}  packets {o['packets']}"
                    f"  ({o['rf']})"
                )
        for a in r["airtime"]:
            share = "-" if a["airtime_share"] is None else f"{a['airtime_share']:.0%}"
            print(
                f"  relay 0x{a['relay_byte']:02x} {a['resolved_id'] or '?'}  via mqtt"
                f" {a['via_mqtt_copies']}/{a['copies']} copies  airtime"
                f" {a['via_mqtt_airtime_ms']}/{a['airtime_ms']} ms ({share})"
            )
        for b in r["buckets"]:
            gws = ", ".join(f"{x['id']} {x['packets']}" for x in b["by_gateway"])
            print(f"  {b['start_iso']}  copies {b['copies']}  packets {b['packets']}  via {gws}")
    elif cmd == "reach":
        tz = r["tz_offset_min"]
        zone = "local time" if tz is None else f"UTC{tz / 60:+g}h"
        labels = [b["label"] for b in r["bands"]]
        origin = r["mode"] == "origin"
        print(f"  {r['mode_label']}")
        if len(r["dbs"]) > 1:
            for d in r["dbs"]:
                print(f"  db {d['db']}: {d['frames']} frames, {d['first_iso']} to {d['last_iso']}")
        who = "origins" if origin else "senders"
        print(
            f"  {who} {r['senders_total']}  packets {r['packets_total']}  unplaced"
            f" {r['unplaced_senders']}  hours: {zone}"
        )
        key = "packets" if origin else "frames"
        width = 16 if origin else 12
        tail = "origins/packets hops min-median" if origin else "senders/frames"
        print("  hour  " + "".join(f"{x:>{width}}" for x in [*labels, "unplaced"]) + f"   {tail}")

        def cell(c: dict) -> str:
            text = f"{c['senders']}/{c[key]}"
            if origin and c["hops_min"] is not None:
                text += f" {c['hops_min']}-{c['hops_median']:g}"
            return f"{text:>{width}}"

        for h in r["hours"]:
            counts = [*h["bands"], h["unplaced"]]
            if not any(c["frames"] for c in counts):
                continue
            print(f"  {h['hour']:02d}    {''.join(cell(c) for c in counts)}")
        for e in r["senders"]:
            flag = "  (near an edge)" if e["band_uncertain"] else ""
            hops = (
                f"  hops {e['hops_min']}-{e['hops_median']:g}"
                if origin and e["hops_min"] is not None
                else ""
            )
            print(
                f"  {e['id']:<12} {e['short_name'] or '':<6} "
                f"{_fmt_km(e['distance_m'], e['distance_uncertainty_m'], r['units']):<20} "
                f"{e['band'] or 'unplaced':<10} "
                + (f"packets {e['packets']}  " if origin else "")
                + f"frames {e['frames']}{hops}{flag}"
            )
    elif cmd == "mobility":
        known = r["known_fixed"]
        if known:
            names = ", ".join(k["id"] + ("" if k["heard"] else " (not heard)") for k in known)
            print(f"  declared fixed: {names}")
        for e in r["nodes"]:
            spread = "-" if e["spread_db"] is None else f"{e['spread_db']:g} dB"
            conf = e["confidence"]
            sure = f" ({conf} confidence)" if conf else ""
            print(
                f"  {e['id']:<12} {e['short_name'] or '':<6} {e['verdict'].upper():<16} "
                f"by {e['basis']}{sure}  {e['metric']} spread {spread}  frames {e['frames']}  "
                f"covered {e['covered_h']:g} h{'  ' + e['role_name'] if e['role_hint'] else ''}"
            )
            for line in e["evidence"]:
                print(f"    {line}")
            if e["caveat"]:
                print(f"    caveat: {e['caveat']}")
    elif cmd == "packet":
        print(
            f"  {r['sender_id']} {r['packet_id_hex']}  copies {r['copy_count']}  "
            f"extra {r['extra_copies']}{'  (ours)' if r['self'] else ''}"
        )
        for c in r["copies"]:
            relay = c["relay"]
            via = (
                "direct"
                if c["direct"]
                else f"0x{relay['relay_byte']:02x} {relay['resolved_id'] or '?'}"
                if relay
                else "?"
            )
            print(
                f"  {c['rx_time_iso']}  +{c['delay_ms']} ms  {via:<22} "
                f"hops {c['hops_used']}  snr {c['snr']}  {'mqtt' if c['via_mqtt'] else ''}"
            )
    elif cmd == "redundancy":
        print(f"  {r['summary_line']}")
        print(f"  copies per packet: {r['copies_histogram']}")
        for p in r["packet_list"]:
            relays = ",".join(f"0x{b:02x}" for b in p["relay_bytes"])
            print(
                f"  {p['sender_id']} {p['packet_id_hex']}  copies {p['copies']}  "
                f"direct {p['direct_copies']}  relays {relays}{'  (ours)' if p['self'] else ''}"
            )
    elif cmd == "traceroutes":
        from meshtastic_mcp.meshmap import iso_ms

        for t in r["trips"]:
            print(
                f"  {t['origin_id']} -> {t['destination_id']}  request {t['request_id']}  "
                f"{'answered' if t['answered'] else 'unanswered'}  copies {t['copies']} "
                f"(request {t['request_copies']}, reply {t['reply_copies']})  "
                f"{iso_ms(t['last_ms'])}"
            )
            for way, start in (("forward", t["origin_id"]), ("back", t["destination_id"])):
                if t[way] is not None:
                    hops = " > ".join(
                        f"{'us' if h['source'] == 'rx_frame' else _fmt_hop_node(h)}"
                        f" ({_fmt_hop_snr(h['snr_db'])})"
                        for h in t[way]
                    )
                    partial = "  (partial, overheard)" if way == "forward" and t["partial"] else ""
                    print(f"    {way:<7} {start} > {hops}{partial}")
        for c in r.get("copies", []):
            for way in ("towards", "back"):
                route = c[way]
                if route is not None:
                    hops = " ".join(_fmt_hop_node(h) for h in route["hops"])
                    print(f"  copy {c['packet_id']} {way:<7} {route['origin_id']} {hops}")
    elif cmd == "fei":
        print(
            f"  LoRa copies {r['frames']} ({r['frames_with_fei']} with fei)  CRC-failed"
            f" {r['corrupt']} ({r['corrupt_with_fei']} with fei)  common offset"
            f" {r['common_offset_hz']} Hz"
        )
        for t in r["transmitters"]:
            who = (
                t["node_id"]
                if t["kind"] == "direct"
                else f"relay 0x{t['relay_byte']:02x} -> {t['resolved_id'] or '?'}"
            )
            f = t["fei_hz"] or {}
            c = t["corrupt_fei_hz"] or {}
            print(
                f"  {who}: {t['frames']} good, median {f.get('median')} Hz, stdev"
                f" {f.get('stdev')}, offset {t['offset_from_common_hz']}"
                + "".join(
                    f"  cr 4/{b['cr']} {b['fei_hz']['median']} Hz x{b['frames']}"
                    for b in t["by_cr"]
                    if b["fei_hz"]
                )
                + (
                    f"  | {t['corrupt_frames']} failed, median {c.get('median')} Hz"
                    f" ({t['corrupt_minus_good_median_hz']:+} vs good)"
                    if t["corrupt_frames"] and t["corrupt_minus_good_median_hz"] is not None
                    else f"  | {t['corrupt_frames']} failed"
                    if t["corrupt_frames"]
                    else ""
                )
            )
    elif cmd == "frame_rssi":
        d = r["corrupt_minus_good_median_db"]
        print(
            f"  LoRa copies {r['frames']} ({r['frames_sampled']} sampled)  CRC-failed"
            f" {r['corrupt']} ({r['corrupt_sampled']} sampled)  corrupt - good median: rise"
            f" {d['rise']} dB, span {d['span']} dB"
        )
        for label, a in (("good", r["good"]), ("failed", r["corrupt_frames"])):
            rise, span = a["rise_db"] or {}, a["span_db"] or {}
            print(
                f"  {label}: rise median {rise.get('median')} max {rise.get('max')}, span"
                f" median {span.get('median')} max {span.get('max')}"
            )
        for t in r["transmitters"]:
            who = (
                t["node_id"]
                if t["kind"] == "direct"
                else f"relay 0x{t['relay_byte']:02x} -> {t['resolved_id'] or '?'}"
            )
            rise, crise = t["rise_db"] or {}, t["corrupt_rise_db"] or {}
            print(
                f"  {who}: {t['frames']} good, rise median {rise.get('median')}"
                + (
                    f"  | {t['corrupt_frames']} failed, rise median {crise.get('median')}"
                    if t["corrupt_frames"]
                    else ""
                )
            )
    elif cmd == "sampled_noise":
        n = r["noise_dbm"] or {}
        print(
            f"  {r['samples']} samples in {r['buckets_sampled']} buckets: min {n.get('min')}"
            f" mean {n.get('mean')} max {n.get('max')} dBm  LoRa copies {r['frames']}"
            f"  CRC-failed {r['corrupt']}"
        )
        for q in r["by_noise_max"]:
            print(
                f"  quartile {q['quartile']} (max {q['noise_max_dbm']['min']}.."
                f"{q['noise_max_dbm']['max']} dBm): {q['buckets']} buckets, {q['frames']} good,"
                f" {q['corrupt']} failed, ratio {q['corrupt_ratio']}"
            )
        for b in r["buckets"]:
            d = b["noise_dbm"]
            noise = f"{d['min']}/{d['mean']}/{d['max']} dBm" if d else "not sampled"
            print(f"  {b['start_iso']}  {noise}  good {b['frames']}  failed {b['corrupt']}")
    elif cmd == "corrupt":
        t, p = r["tiers"], r["patterns"]
        print(
            f"  matched {t['matched']}  unverified {t['unverified']}  header errors "
            f"{t['header_error']}  no bytes {t['no_bytes']}"
        )
        print(
            f"  burst {p['burst']}  scattered {p['scattered']}  mixed {p['mixed']}  "
            f"clean {p['clean']}  same-packet colliders {r['same_packet_colliders']}"
        )
        if r["near_misses_by_relay_byte"]:
            print(f"  near misses by relay byte: {r['near_misses_by_relay_byte']}")
        if r["baseline_start_ms"] is not None:
            whole = ", whole database" if r["baseline_hours"] == 0 else ""
            print(
                f"  relay SNR baselines: {r['baseline_start_iso']} to {r['baseline_end_iso']}"
                f" ({r['baseline_span_h']:g} h{whole})"
            )
        for b in r["buckets"]:
            print(
                f"  {b['start_iso']}  corrupt {b['corrupt']}  good {b['good']}  "
                f"ratio {b['corrupt_ratio']}"
            )
        for f in r["frames"]:
            if f["tier"] == "matched":
                blocks = ",".join(str(b["block"]) for b in f["blocks"])
                print(
                    f"  {f['rx_time_iso']}  {f['sender_id']} {f['packet_id_hex']}  "
                    f"{f['error_bits']} bits (header {f['header_error_bits']})  blocks [{blocks}]  "
                    f"{f['pattern'] or '?'}  relay 0x{f['relay_byte']:02x}"
                    f"{' NEAR MISS' if f['near_miss'] else ''}  collider "
                    f"{'n/a (noise-like)' if f['collider'] == 'n/a' else f['collider'] or '-'}"
                    f"{_relay_snr_flag(f)}"
                )
            else:
                m = f["maybe"]
                who = f"{m['from_id']}? {m['packet_id_hex']}?" if m else "?"
                failed = [k for k, v in f["checks"].items() if v is not True]
                phy = {True: "PHY header ok", False: "PHY header error", None: "PHY header ?"}
                why, b = f["reason"], f["best"]
                if b is not None:
                    why += (
                        f": best {b['sender_id']} {b['packet_id_hex']} {b['error_bits']}/"
                        f"{b['compared_bits']} bits = {f['best_error_fraction']:g}"
                        f" {'>' if why == 'too_far' else '<='} {f['max_error_fraction']:g}"
                    )
                if f["reason"] == "ambiguous" and f["runner_up_ratio"] is not None:
                    why += (
                        f", runner-up {f['runner_up_ratio']:g}x as far, needs"
                        f" {f['runner_up_factor']}x"
                    )
                print(
                    f"  {f['rx_time_iso']}  unverified ({why})  {who}  "
                    f"{phy[f['header_valid']]}  failed checks: {', '.join(failed) or 'none'}"
                    f"{_relay_snr_flag(f)}"
                )
    elif cmd == "query":
        print("\t".join(r["columns"]))
        for row in r["rows"]:
            print("\t".join("" if v is None else str(v) for v in row))
    else:
        _print_result(r, as_json=False)
    if r.get("truncated"):
        listed = {
            "redundancy": "packet_list",
            "link_quality": "links",
            "corrupt": "frames",
            "fei": "transmitters",
            "frame_rssi": "transmitters",
            "sampled_noise": "buckets",
        }.get(cmd, cmd)
        shown = r.get("row_count") or len(r.get(listed, []))
        print(f"(showing {shown} of {r.get('total', 'more')}; raise --limit)")


def _cmd_meshmap_record(args) -> int:
    """Record in the foreground, printing a status line every `--interval` seconds."""
    import time

    from meshtastic_mcp import meshmap_record as mr

    try:
        recording = mr.start(args.port, args.db)
    except (mr.RecordError, ConnectionError, OSError) as exc:
        print(f"meshmap record: {exc}", file=sys.stderr)
        return 1
    print(f"recording {recording.port} into {recording.db}; Ctrl-C stops", file=sys.stderr)
    end = time.monotonic() + args.duration if args.duration else None
    died = False
    try:
        while recording.running and (end is None or time.monotonic() < end):
            wait = args.interval if end is None else min(args.interval, end - time.monotonic())
            time.sleep(max(0.1, wait))
            _print_record_status(recording.status(), args.json)
        died = not recording.running
    except KeyboardInterrupt:
        pass
    finally:
        mr.stop(recording.port)
    st = recording.status()
    _print_record_status(st, args.json)
    if died:
        # Nobody asked it to stop: exit non-zero so a restart loop or service manager sees it.
        print(
            f"meshmap record: the recording ended by itself"
            f" ({st['last_error'] or 'no error recorded'})",
            file=sys.stderr,
        )
        return 1
    return 0


def _print_record_status(st: dict, as_json: bool) -> None:
    import time

    if as_json:
        print(_json_mod.dumps(st), flush=True)
        return
    state = "connected" if st["connected"] else f"not connected ({st['last_error'] or 'starting'})"
    print(
        f"{time.strftime('%H:%M:%S')} {state}: {st['reports']} reports ({st['repeats']} repeats),"
        f" {st['traceroutes']} traceroutes, {st['remote_reports']} remote reports,"
        f" {st['route_hops']} route hops, {st['positions']} positions,"
        f" {st['reports_lost']} reports lost"
        + (
            " (subscription refused)"
            if st["subscribed"] and not st["subscribed"]["rx_reports"]
            else ""
        ),
        flush=True,
    )


def _cmd_meshmap(args) -> int:
    """Run one MeshMap analysis and print it."""
    from meshtastic_mcp import meshmap as mm

    cmd = args.meshmap_cmd.replace("-", "_")
    if cmd == "record":
        return _cmd_meshmap_record(args)
    try:
        if cmd == "snapshot":
            result = mm.snapshot(args.db, args.dest)
        elif cmd == "summary":
            result = mm.run(lambda m: m.summary(), args.db)
        elif cmd == "query":
            result = mm.run(lambda m: m.query(args.sql, args.limit), args.db)
        elif cmd == "traceroutes":
            result = mm.run(
                lambda m: m.traceroutes(
                    args.since, args.until, args.limit, args.unknown_only, args.per_copy
                ),
                args.db,
            )
        elif cmd == "topology":
            result = mm.run(lambda m: m.topology(args.since, args.until, args.precise), args.db)
        elif cmd == "link_quality":
            result = mm.run(
                lambda m: m.link_quality(args.since, args.until, args.limit, args.precise), args.db
            )
        elif cmd == "packet":
            result = mm.run(lambda m: m.packet(args.sender, args.packet_id), args.db)
        elif cmd == "mobility":
            result = mm.run(
                lambda m: m.mobility(
                    args.since, args.until, args.limit, args.bucket_s, args.known_fixed
                ),
                args.db,
            )
        elif cmd == "mqtt":
            result = mm.run(
                lambda m: m.mqtt(args.since, args.until, args.bucket_s, args.limit), args.db
            )
        elif cmd == "reach":
            result = mm.run_merged(
                lambda m: m.reach(
                    args.since,
                    args.until,
                    args.bands,
                    args.tz_offset_min,
                    "direct" if args.direct else "origin",
                    args.units,
                    args.bands_km,
                    args.precise,
                ),
                args.db,
            )
        elif cmd == "noise_floor":
            result = mm.run(
                lambda m: m.noise_floor(args.since, args.until, args.snr_below, args.bucket_s),
                args.db,
            )
        elif cmd == "fei":
            result = mm.run(
                lambda m: m.fei(args.since, args.until, args.limit, args.min_frames), args.db
            )
        elif cmd == "frame_rssi":
            result = mm.run(
                lambda m: m.frame_rssi(args.since, args.until, args.limit, args.min_frames),
                args.db,
            )
        elif cmd == "sampled_noise":
            result = mm.run(
                lambda m: m.sampled_noise(args.since, args.until, args.bucket_s, args.limit),
                args.db,
            )
        elif cmd == "corrupt":
            result = mm.run(
                lambda m: m.corrupt(
                    args.since,
                    args.until,
                    args.limit,
                    args.match_window_s,
                    args.max_error_fraction,
                    args.bucket_s,
                    args.baseline_hours,
                ),
                args.db,
            )
        else:
            result = mm.run(lambda m: getattr(m, cmd)(args.since, args.until, args.limit), args.db)
    except mm.MeshMapError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(_json_mod.dumps(result, indent=2, default=str))
    else:
        _meshmap_text(cmd, result)
    return 0


def _cmd_completion(args) -> int:
    """Print a shell completion script for bash or zsh."""
    cmds = (
        "install uninstall doctor skills provision devices boards info nodes "
        "watch replay capture-stats meshmap serve completion"
    )
    if args.shell == "bash":
        print(f"""# meshtastic-mcp bash completion
# Add to ~/.bashrc:  eval "$(meshtastic-mcp completion bash)"
_meshtastic_mcp() {{
    local cur="${{COMP_WORDS[COMP_CWORD]}}"
    if [ "$COMP_CWORD" -eq 1 ]; then
        COMPREPLY=( $(compgen -W "{cmds}" -- "$cur") )
    fi
}}
complete -F _meshtastic_mcp meshtastic-mcp""")
    else:  # zsh
        print(f"""# meshtastic-mcp zsh completion
# Add to ~/.zshrc:  eval "$(meshtastic-mcp completion zsh)"
_meshtastic_mcp() {{
    local -a cmds
    cmds=({cmds})
    _describe 'command' cmds
}}
compdef _meshtastic_mcp meshtastic-mcp""")
    return 0


def main(argv=None) -> None:
    _load_env_files()
    p = argparse.ArgumentParser(
        prog="meshtastic-mcp",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = p.add_subparsers(dest="cmd")

    doc = sub.add_parser("doctor", help="probe external deps + how to acquire missing ones")
    doc.add_argument("--json", action="store_true", help="emit machine-readable JSON")

    sk = sub.add_parser("skills", help="manage bundled agent skills")
    sksub = sk.add_subparsers(dest="skills_cmd", required=True)
    inst = sksub.add_parser("install", help="copy bundled skills into the skills dir")
    inst.add_argument("--dest", type=Path, default=_DEFAULT_SKILLS_DEST)
    skun = sksub.add_parser("uninstall", help="remove the bundled skills from the skills dir")
    skun.add_argument("--dest", type=Path, default=_DEFAULT_SKILLS_DEST)

    def _env_kv(s: str) -> tuple[str, str]:
        k, _, v = s.partition("=")
        return (k, v)

    _CLIENTS = ("claude-code", "claude-desktop", "cursor", "windsurf")
    ins = sub.add_parser("install", help="register this server in an MCP client config")
    ins.add_argument("--client", choices=_CLIENTS, default="claude-code")
    ins.add_argument("--scope", choices=("user", "project"), default="user")
    ins.add_argument("--config", default=None, metavar="PATH", help="explicit config file to edit")
    ins.add_argument("--name", default="meshtastic", help="server name in the config")
    ins.add_argument(
        "--local",
        action="store_true",
        help="register the current interpreter (python -m) instead of uvx",
    )
    ins.add_argument(
        "--env",
        action="append",
        type=_env_kv,
        metavar="KEY=VALUE",
        help="env var to bake into the entry (repeatable)",
    )
    ins.add_argument("--no-skills", action="store_true", help="don't also install the skills")
    ins.add_argument("--skills-dest", type=Path, default=_DEFAULT_SKILLS_DEST)
    ins.add_argument("--print", action="store_true", help="print the JSON snippet, edit nothing")
    ins.add_argument("--dry-run", action="store_true", help="show what would change, write nothing")

    uns = sub.add_parser("uninstall", help="remove this server's MCP client registration")
    uns.add_argument("--client", choices=_CLIENTS, default="claude-code")
    uns.add_argument("--scope", choices=("user", "project"), default="user")
    uns.add_argument("--config", default=None, metavar="PATH")
    uns.add_argument("--name", default="meshtastic")
    uns.add_argument("--purge-skills", action="store_true", help="also remove installed skills")
    uns.add_argument("--skills-dest", type=Path, default=_DEFAULT_SKILLS_DEST)

    prov = sub.add_parser(
        "provision",
        help="clone missing source repos (firmware/android/apple) and print export commands",
    )
    prov.add_argument(
        "--dir",
        type=Path,
        default=None,
        metavar="DIR",
        help=f"base directory for cloned repos (default: {_default_provision_dir()})",
    )

    # --- read-only device / hardware queries ---
    dev = sub.add_parser("devices", help="list connected Meshtastic devices")
    dev.add_argument("--all", action="store_true", help="include non-Meshtastic serial ports")
    dev.add_argument("--json", action="store_true", help="emit JSON")

    brd = sub.add_parser("boards", help="list / inspect PlatformIO board environments")
    brd.add_argument("--arch", default=None, help="filter by architecture (esp32s3, nrf52840 …)")
    brd.add_argument("--query", default=None, metavar="Q", help="substring filter on name/env")
    brd.add_argument("--supported", action="store_true", help="only actively-supported boards")
    brd.add_argument("--json", action="store_true", help="emit JSON")
    brdsub = brd.add_subparsers(dest="boards_cmd")
    brdget = brdsub.add_parser("get", help="full metadata for one board env")
    brdget.add_argument("env", help="PlatformIO env name (e.g. heltec-v3)")
    brdget.add_argument("--json", action="store_true", help="emit JSON")

    inf = sub.add_parser("info", help="device firmware/region/node info")
    inf.add_argument("port", help="serial port or tcp://host:port")
    inf.add_argument("--json", action="store_true", help="emit JSON")

    nod = sub.add_parser("nodes", help="list mesh peers visible to this node")
    nod.add_argument("port", help="serial port or tcp://host:port")
    nod.add_argument("--json", action="store_true", help="emit JSON")

    wat = sub.add_parser("watch", help="live-tail recorder streams (logs/packets/events)")
    wat.add_argument(
        "stream",
        choices=("logs", "packets", "events"),
        help="which recorder stream to follow",
    )
    wat.add_argument("--interval", type=float, default=2.0, help="poll interval seconds")

    rpl = sub.add_parser(
        "replay",
        help="serve a capture or sim preset as a Meshtastic TCP device (foreground)",
        description=(
            "Serve a simulated Meshtastic TCP device in the foreground (Ctrl-C to stop). "
            "Apps connect to the printed address — or discover it via mDNS/Bonjour. "
            "Stress one-liner: meshtastic-mcp replay conference-stress "
            "--nodes 1600 --rate 140 --loop"
        ),
    )
    rpl.add_argument(
        "source",
        nargs="?",
        default="meshcon",
        help="sim preset (meshcon/burningman/defcon/conference-stress) or a *.db/*.jsonl capture",
    )
    rpl.add_argument("--host", default="0.0.0.0", help="bind address (default 0.0.0.0)")
    rpl.add_argument("--port", type=int, default=4403, help="listen port (0 = auto-pick)")
    rpl.add_argument("--rate", type=float, default=None, help="steady packets/sec")
    rpl.add_argument(
        "--duration", type=float, default=None, help="whole capture in N seconds (overrides rate)"
    )
    rpl.add_argument("--speed", type=float, default=1.0, help="cadence multiplier (default 1x)")
    rpl.add_argument("--loop", action="store_true", help="restart the stream at the end")
    rpl.add_argument("--nodes", type=int, default=800, help="sim node count (preset sources)")
    rpl.add_argument("--days", type=int, default=3, help="sim capture span (preset sources)")
    rpl.add_argument("--seed", type=int, default=1337, help="sim seed (preset sources)")
    rpl.add_argument(
        "--profile", default=None, metavar="JSON", help="inline profile-override JSON object"
    )
    rpl.add_argument("--fuzz", default=None, help="fuzz preset (light/parser/adversary/chaos)")
    rpl.add_argument(
        "--edition", default="VANILLA", help="firmware edition banner (e.g. DEFCON, VANILLA)"
    )
    rpl.add_argument(
        "--firmware-version",
        default=None,
        help="reported firmware build; default is the real event build for a configured "
        "--edition, else the historical placeholder",
    )
    rpl.add_argument(
        "--announce-interval",
        type=float,
        default=0.0,
        help="post in-app Replay Clock progress every N seconds (0 = off)",
    )
    rpl.add_argument(
        "--stats-interval",
        type=float,
        default=5.0,
        help=(
            "observer LocalStats cadence while packets flow "
            "(0 = initial and non-looping final snapshots only)"
        ),
    )
    rpl.add_argument(
        "--dupe-every",
        type=int,
        default=0,
        help="simulate a duplicate RX in LocalStats every Nth packet without sending it (0 = off)",
    )
    rpl.add_argument("--node-delay", type=float, default=0.005, help="node-DB pacing seconds")
    rpl.add_argument("--no-mdns", action="store_true", help="don't advertise via mDNS/Bonjour")
    rpl.add_argument(
        "--beacon-listen",
        action="store_true",
        help="advertise the mesh beacon module listening, so the app keeps MESH_BEACON_APP packets",
    )
    rpl.add_argument(
        "--local-metrics-interval",
        type=float,
        default=300.0,
        help="emit local device metrics (battery/chutil/uptime) every N s (0=off; default 300)",
    )
    rpl.add_argument(
        "--status-interval", type=float, default=30.0, help="status line cadence seconds"
    )

    cst = sub.add_parser(
        "capture-stats",
        help="compute realism statistics for a capture (SQLite/JSONL) or a sim preset",
    )
    cst.add_argument(
        "source",
        help="path to a *.db/*.db.gz/*.jsonl capture, or a sim preset (meshcon/burningman/defcon)",
    )
    cst.add_argument("--sim-nodes", type=int, default=800, help="nodes when source is a preset")
    cst.add_argument("--sim-days", type=int, default=3, help="days when source is a preset")
    cst.add_argument("--sim-seed", type=int, default=1337, help="seed when source is a preset")
    cst.add_argument("--json", action="store_true", help="emit JSON")

    mmp = sub.add_parser("meshmap", help="analyse meshtasticd's MeshMap database (read-only)")
    mmsub = mmp.add_subparsers(dest="meshmap_cmd", required=True)
    for name, text in (
        ("summary", "what the database holds"),
        ("nodes", "nodes heard, busiest first"),
        ("links", "directed links with their evidence and SNR"),
        ("relays", "relays ranked by redundant airtime"),
        ("traceroutes", "traceroute copies with their routes"),
        ("topology", "graph of us, our neighbours and the origins they carry"),
        ("link-quality", "each neighbour's SNR, RSSI, margin, delivery and asymmetry"),
        ("noise-floor", "RSSI - SNR over weak copies, per time bucket"),
        ("mobility", "whether each neighbour is stationary, signal varying, drifting or mobile"),
        ("mqtt", "via-MQTT traffic: its gateways, the nodes behind them, airtime share"),
        ("reach", "what reached us from how far, by local hour and distance band"),
        ("packet", "every copy of one packet"),
        ("redundancy", "copies per packet: how much was repeats"),
        ("corrupt", "CRC-failed frames: matched packet, error bits and blocks, colliders"),
        ("fei", "the radio's frequency error per transmitter, good and CRC-failed frames"),
        ("frame-rssi", "RSSI sampled during frames: good against CRC-failed, per transmitter"),
        ("sampled-noise", "sampled RSSI over time with CRC failures, by noise quartile"),
        ("query", "run one SELECT"),
        ("snapshot", "copy the database to a new file"),
    ):
        m = mmsub.add_parser(name, help=text)
        if name == "reach":
            m.add_argument(
                "--db",
                action="append",
                help="a meshmap database, or a directory of meshmap*.db; repeat to read several"
                " together (default: $MESHTASTIC_MCP_MESHMAP_DB)",
            )
        else:
            m.add_argument(
                "--db", help="meshmap.db or its directory (default: $MESHTASTIC_MCP_MESHMAP_DB)"
            )
        m.add_argument("--json", action="store_true", help="emit JSON")
        if name in (
            "nodes",
            "links",
            "relays",
            "traceroutes",
            "topology",
            "link-quality",
            "noise-floor",
            "mobility",
            "mqtt",
            "reach",
            "redundancy",
            "corrupt",
            "fei",
            "frame-rssi",
            "sampled-noise",
        ):
            m.add_argument(
                "--since",
                help="window start: 2h / 30m / 1d back from the newest frame (or --since=-2h),"
                " ISO 8601 (no zone = UTC), or epoch ms",
            )
            m.add_argument("--until", help="window end, same forms")
        if name in (
            "nodes",
            "links",
            "relays",
            "traceroutes",
            "link-quality",
            "mobility",
            "mqtt",
            "redundancy",
            "corrupt",
            "fei",
            "frame-rssi",
            "sampled-noise",
        ):
            m.add_argument("--limit", type=int, default=50, help="most entries (1-1000)")
        if name in ("topology", "link-quality", "reach"):
            m.add_argument(
                "--precise",
                action="store_true",
                help="full-precision distances (default: rounded to 0.5 km or mi, at least"
                " ±0.5, so several of them cannot locate us)",
            )
        if name == "noise-floor":
            m.add_argument(
                "--snr-below", type=float, default=-3.0, help="use copies below this SNR (dB)"
            )
        if name in ("noise-floor", "mobility", "mqtt"):
            m.add_argument("--bucket-s", type=int, default=3600, help="bucket width in seconds")
        if name == "mobility":
            m.add_argument(
                "--known-fixed",
                type=lambda text: [x.strip() for x in text.split(",") if x.strip()],
                action="extend",
                default=None,
                help="node ids known to be fixed, comma-separated (!0e807cf0,!e66788f0);"
                " merged with meshmap-known.json beside the database",
            )
        if name == "sampled-noise":
            m.add_argument(
                "--bucket-s", type=int, default=60, help="bucket width in seconds, multiple of 10"
            )
        if name in ("fei", "frame-rssi"):
            m.add_argument(
                "--min-frames",
                type=int,
                default=5,
                help="leave out transmitters with fewer good plus failed frames",
            )
        if name == "corrupt":
            m.add_argument(
                "--match-window-s",
                type=float,
                default=60.0,
                help="seconds either side to look for good copies",
            )
            m.add_argument(
                "--max-error-fraction",
                type=float,
                default=0.125,
                help="most error bits a match may have, as a share of the bits compared",
            )
            m.add_argument("--bucket-s", type=int, default=3600, help="bucket width in seconds")
            m.add_argument(
                "--baseline-hours",
                type=float,
                default=48.0,
                help="hours ending at the window's end that relay SNR baselines read"
                " (0: the whole database)",
            )
        if name == "reach":
            m.add_argument(
                "--direct",
                action="store_true",
                help="direct reach: frames heard straight from their sender (default: origin"
                " reach, packets that reached us via the mesh, by their origin's distance)",
            )
            m.add_argument(
                "--units", choices=("km", "mi"), default="km", help="distance units (default km)"
            )
            m.add_argument(
                "--bands",
                type=_edges,
                default=None,
                help="band edges in --units, comma-separated (default 10,40 km or 6,25 mi)",
            )
            m.add_argument(
                "--bands-km",
                type=_edges,
                default=None,
                help="band edges in km, comma-separated (with --units km)",
            )
            m.add_argument(
                "--tz-offset-min",
                type=int,
                default=None,
                help="minutes east of UTC for the hours (default: this machine's local time)",
            )
        if name == "packet":
            m.add_argument("sender", help="!89abcdef, 0x89abcdef or a node number")
            m.add_argument("packet_id", help="a number or 0x...")
        if name == "traceroutes":
            m.add_argument(
                "--unknown-only", action="store_true", help="only trips with unknown hops"
            )
            m.add_argument(
                "--per-copy", action="store_true", help="also list every traceroute copy heard"
            )
        if name == "query":
            m.add_argument("sql", help="one SELECT or WITH ... SELECT statement")
            m.add_argument("--limit", type=int, default=200, help="most rows (1-1000)")
        if name == "snapshot":
            m.add_argument("--dest", help="new file (default: under the MCP data dir)")
    rec = mmsub.add_parser(
        "record", help="record a meshmap database from a node's receive reports, until Ctrl-C"
    )
    rec.add_argument("--port", help="serial port or tcp://host[:port] (default: auto-select)")
    rec.add_argument(
        "--db", help="database to create or append to (default: under the MCP data dir)"
    )
    rec.add_argument(
        "--interval", type=float, default=60.0, help="seconds between status lines (default 60)"
    )
    rec.add_argument("--duration", type=float, help="stop after this many seconds")
    rec.add_argument("--json", action="store_true", help="status lines as JSON")

    comp = sub.add_parser("completion", help="print a shell completion script")
    comp.add_argument("shell", choices=("bash", "zsh"), help="target shell")

    srv = sub.add_parser(
        "serve",
        help="serve the MCP surface over HTTP with bearer-token auth (shared bench host)",
    )
    srv.add_argument("--host", default="127.0.0.1", help="bind address (default: loopback)")
    srv.add_argument("--port", type=int, default=8765)

    args = p.parse_args(argv)

    if args.cmd == "serve":
        from meshtastic_mcp import serve as serve_mod

        try:
            token = serve_mod.load_token()
        except serve_mod.TokenConfigError as exc:
            raise SystemExit(f"meshtastic-mcp serve: {exc}") from exc
        serve_mod.serve(args.host, args.port, token)
        raise SystemExit(0)

    if args.cmd == "doctor":
        from meshtastic_mcp import doctor

        rep = doctor.run()
        if args.json:
            print(_json_mod.dumps(rep.to_dict(), indent=2))
        else:
            print(doctor.report(rep))
        raise SystemExit(1 if rep.missing else 0)

    if args.cmd == "install":
        raise SystemExit(_install(args))

    if args.cmd == "uninstall":
        raise SystemExit(_uninstall(args))

    if args.cmd == "skills":
        if args.skills_cmd == "uninstall":
            raise SystemExit(_skills_uninstall(args.dest))
        raise SystemExit(_skills_install(args.dest))

    if args.cmd == "provision":
        base = args.dir or _default_provision_dir()
        print(f"Provisioning source repos under {base}")
        print()
        raise SystemExit(_provision(base))

    if args.cmd == "devices":
        raise SystemExit(_cmd_devices(args))

    if args.cmd == "boards":
        raise SystemExit(_cmd_boards(args))

    if args.cmd == "info":
        raise SystemExit(_cmd_info(args))

    if args.cmd == "nodes":
        raise SystemExit(_cmd_nodes(args))

    if args.cmd == "watch":
        raise SystemExit(_cmd_watch(args))

    if args.cmd == "replay":
        raise SystemExit(_cmd_replay(args))

    if args.cmd == "capture-stats":
        raise SystemExit(_cmd_capture_stats(args))

    if args.cmd == "meshmap":
        raise SystemExit(_cmd_meshmap(args))

    if args.cmd == "completion":
        raise SystemExit(_cmd_completion(args))

    # default: run the MCP server
    from meshtastic_mcp.server import app

    app.run()


if __name__ == "__main__":
    main()
