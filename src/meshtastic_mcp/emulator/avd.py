# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Android app-plane control for hardware-free (AVD) and physical-device e2e.

Wraps the `android` CLI (AVD lifecycle, emulator UI dump/screenshot) and `adb`
(input, install, TCP-connect nav).  Physical USB-attached devices are supported
alongside emulators:

  Emulator topology
    App inside AVD → ``10.0.2.2:<port>`` → host meshtasticd native node.

  Physical-device topology
    ``adb reverse tcp:<port> tcp:<port>`` tunnels host meshtasticd back to the
    phone; app connects to ``127.0.0.1:<port>``.

UI observation falls back from the emulator-specific ``android layout`` command
to ``adb exec-out uiautomator dump`` for physical devices; the returned dicts
share the same schema (text, interactions, center) so all helpers are
device-agnostic.

Requires ``adb`` on PATH (always).  The ``android`` CLI is only required for
AVD lifecycle operations; physical-device paths use only ``adb``.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from . import u2

# Host-loopback alias as seen from inside the Android emulator.
EMULATOR_HOST_ALIAS = "10.0.2.2"
DEFAULT_TCP_PORT = 4403

# Cache of the most recent annotate=True screenshot per serial (or "" for the
# default device), keyed the same way the rest of this module keys per-device
# state. Populated by screenshot(); read by resolve_label().
_LAST_ANNOTATED: dict[str, dict[str, Any]] = {}

# Known Meshtastic-Android applicationIds, most-specific first. This order only breaks
# ties: resolve_package() prefers the most recently updated install. The foss debug
# build is the build_android_apk.sh default (no Play Services deps); it was called fdroid
# before 2.8.6.
KNOWN_PACKAGES = (
    "com.geeksville.mesh.foss.debug",
    "com.geeksville.mesh.fdroid.debug",
    "com.geeksville.mesh.google.debug",
    "com.geeksville.mesh",
)

# meshtastic://meshtastic/{path} and https://meshtastic.org/{path} both resolve
# through the same in-app DeepLinkRouter (core/navigation). The custom scheme
# needs no App Link verification and is the fastest way to drive navigation from
# adb/automation. See docs/en/developer/navigation-and-deep-links.md.
DEEPLINK_SCHEME = "meshtastic://meshtastic"

# The app's internal "no device selected" sentinel — passing this as the
# `?address=` value on the /connections deep link disconnects instead of
# connecting (added alongside the connect-by-address deep link).
NO_DEVICE_SELECTED = "n"

# Fully-qualified launcher activity — needed for `am start -n <pkg>/<activity>`
# with intent extras (the onboarding-skip affordance below). Stable across the
# applicationId variants in KNOWN_PACKAGES (they share one app module).
MAIN_ACTIVITY = "org.meshtastic.app.MainActivity"
# Debug builds' shell-only activity alias; current apps honor the automation extras
# (skip_onboarding, skip_connect_confirm) only when launched through it.
AUTOMATION_LAUNCHER = "org.meshtastic.app.AutomationLauncher"

# Debug-build intent extra that skips the first-run intro flow on a fresh install
# (Meshtastic-Android#6044): `am start -n <pkg>/<activity> --ez skip_onboarding true`
# calls onAppIntroCompleted() straight away. BuildConfig.DEBUG-gated in the app —
# a no-op on release/Play builds. Pair with grant_runtime_permissions() to also
# skip the permission dialogs. Requires an app built at or after that PR.
EXTRA_SKIP_ONBOARDING = "skip_onboarding"

# Debug-build extra that applies a `/connections?address=` deep link without the
# "Connect to this device?" dialog (Meshtastic-Android#7375). Honored only through
# AUTOMATION_LAUNCHER.
EXTRA_SKIP_CONNECT_CONFIRM = "skip_connect_confirm"

# Every runtime permission the app's manifest declares. Pre-granting them with `pm grant`
# pre-accepts the permission dialogs so a fresh-install automation run lands straight on the
# main screen. POST_NOTIFICATIONS is API 33+ and ACCESS_LOCAL_NETWORK (TCP, mDNS and the TAK
# server) API 37+; on older devices their grant fails, and grants are best-effort.
ONBOARDING_PERMISSIONS = (
    "android.permission.BLUETOOTH_SCAN",
    "android.permission.BLUETOOTH_CONNECT",
    "android.permission.ACCESS_FINE_LOCATION",
    "android.permission.ACCESS_COARSE_LOCATION",
    "android.permission.POST_NOTIFICATIONS",
    "android.permission.CAMERA",
    "android.permission.ACCESS_LOCAL_NETWORK",
)


class EmulatorError(RuntimeError):
    pass


# The CLI's own switch: "Disable Android CLI metrics collection by using the --no-metrics flag."
_NO_METRICS = "--no-metrics"


def _android_bin() -> str:
    exe = shutil.which("android")
    if not exe:
        raise EmulatorError("`android` CLI not found on PATH (install the Android CLI)")
    return exe


def _sdk_root() -> Path | None:
    """Resolve the Android SDK root: env → `android info` → macOS/Linux defaults."""
    for env in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        v = os.environ.get(env)
        if v and Path(v).is_dir():
            return Path(v)
    try:
        out = _run([_android_bin(), _NO_METRICS, "info"], timeout=30, check=False).stdout
        for line in out.splitlines():
            if line.lower().startswith("sdk:"):
                p = Path(line.split(":", 1)[1].strip())
                if p.is_dir():
                    return p
    except Exception:
        pass
    for default in (
        Path.home() / "Library" / "Android" / "sdk",
        Path.home() / "Android" / "Sdk",
    ):
        if default.is_dir():
            return default
    return None


def _adb_bin() -> str:
    exe = shutil.which("adb")
    if exe:
        return exe
    root = _sdk_root()
    if root:
        cand = root / "platform-tools" / "adb"
        if cand.is_file():
            return str(cand)
    raise EmulatorError(
        "`adb` not found on PATH, under ANDROID_HOME/platform-tools, or via `android info`"
    )


# Default ceiling so a wedged adb/android daemon can't block a tool or e2e loop
# forever. Long ops (install/start) pass their own larger explicit timeout.
_DEFAULT_TIMEOUT_S = 60.0


def _run(
    cmd: list[str], *, timeout: float | None = _DEFAULT_TIMEOUT_S, check: bool = True
) -> subprocess.CompletedProcess:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise EmulatorError(f"command timed out after {timeout}s: {' '.join(cmd)}") from exc
    if check and proc.returncode != 0:
        raise EmulatorError(
            f"command failed ({proc.returncode}): {' '.join(cmd)}\n"
            f"  stdout: {proc.stdout.strip()}\n  stderr: {proc.stderr.strip()}"
        )
    return proc


def android(
    *args: str, timeout: float | None = _DEFAULT_TIMEOUT_S, check: bool = True
) -> subprocess.CompletedProcess:
    return _run([_android_bin(), _NO_METRICS, *args], timeout=timeout, check=check)


def adb(
    *args: str,
    serial: str | None = None,
    timeout: float | None = _DEFAULT_TIMEOUT_S,
    check: bool = True,
) -> subprocess.CompletedProcess:
    pre = [_adb_bin()]
    if serial:
        pre += ["-s", serial]
    return _run([*pre, *args], timeout=timeout, check=check)


# ---------------------------------------------------------------------------
# Knowledge + project introspection (android CLI; no device needed)
# ---------------------------------------------------------------------------
def docs_search(query: str, *, timeout: float = 90.0) -> str:
    """Search the Android Knowledge Base (`android docs search`). Returns ranked hits.

    Grounded, authoritative Android/Compose/API guidance — use instead of guessing
    when debugging the app or authoring a UI journey. First call may build the KB index.
    """
    return android("docs", "search", query, timeout=timeout).stdout.strip()


def docs_fetch(url: str, *, timeout: float = 90.0) -> str:
    """Fetch a Knowledge Base article by its `kb://...` URL (`android docs fetch`)."""
    return android("docs", "fetch", url, timeout=timeout).stdout.strip()


def describe_project(project_dir: str | Path, *, timeout: float = 120.0) -> str:
    """`android describe` — project metadata incl. build targets + APK output paths (JSON).

    The authoritative way to locate a build's artifacts (vs globbing `build/outputs/apk`).
    """
    return android("describe", "--project_dir", str(project_dir), timeout=timeout).stdout.strip()


def version_lookup(query: str, *, timeout: float = 60.0) -> str:
    """`android studio version-lookup` — latest maven artifact / Android / tool versions."""
    return android("studio", "version-lookup", query, timeout=timeout).stdout.strip()


def render_compose_preview(
    file: str | Path,
    *,
    preview: str | None = None,
    out: str | Path | None = None,
    timeout: float = 180.0,
) -> str:
    """`android studio render-compose-preview` — render a @Preview to a PNG, no emulator.

    Fast Compose UI regression / screenshot-diff. Needs a running Android Studio (the CLI talks
    to it); `android studio check` reports instance status. Returns the CLI output (the PNG path).
    """
    args = ["studio", "render-compose-preview", str(file)]
    if preview:
        args += ["--preview", preview]
    if out:
        args += ["--output", str(out)]
    return android(*args, timeout=timeout).stdout.strip()


# ---------------------------------------------------------------------------
# Device-type detection
# ---------------------------------------------------------------------------
def is_emulator(serial: str) -> bool:
    """True when `serial` identifies an AVD (emulator-XXXX), False for physical."""
    return serial.startswith("emulator-")


def list_devices() -> list[tuple[str, str]]:
    """Return [(serial, state)] for all connected adb devices (emulators + physical)."""
    out = adb("devices").stdout
    result = []
    for line in out.splitlines()[1:]:
        parts = line.strip().split()
        if len(parts) >= 2 and parts[1] in ("device", "offline", "unauthorized"):
            result.append((parts[0], parts[1]))
    return result


def find_device_serial(*, physical_only: bool = False, emulator_only: bool = False) -> str | None:
    """Return the serial of the first ready adb device matching the filter.

    Args:
        physical_only: skip emulators (USB-attached phones only).
        emulator_only: skip physical devices (AVDs only).
    """
    for serial, state in list_devices():
        if state != "device":
            continue
        if physical_only and is_emulator(serial):
            continue
        if emulator_only and not is_emulator(serial):
            continue
        return serial
    return None


def running_emulators() -> dict[str, str]:
    """Return {serial: AVD name} for every ready emulator."""
    found = {}
    for serial, state in list_devices():
        if state == "device" and is_emulator(serial):
            out = adb("emu", "avd", "name", serial=serial, check=False).stdout or ""
            found[serial] = out.strip().splitlines()[0].strip() if out.strip() else ""
    return found


# ponytail: kept for callers that already use this name
def first_emulator_serial() -> str | None:
    """Return the serial of the first ready AVD. Use find_device_serial() for new code."""
    return find_device_serial(emulator_only=True)


# ---------------------------------------------------------------------------
# AVD lifecycle (emulator-only)
# ---------------------------------------------------------------------------
def list_avds() -> list[str]:
    out = android("emulator", "list").stdout.strip()
    return [ln.strip() for ln in out.splitlines() if ln.strip()]


def create_avd(profile: str = "medium_phone") -> None:
    """Create an AVD from a device profile (see `android emulator create --list-profiles`)."""
    android("emulator", "create", profile)


def start(
    avd: str, *, cold: bool = False, headless: bool | None = None, timeout: float = 300
) -> None:
    """Launch an AVD. `android emulator start` blocks until the device is ready.

    `headless` defaults to on for a Linux host with no display, where a windowed start fails.
    """
    args = ["emulator", "start"]
    if cold:
        args.append("--cold")
    if headless is None:
        headless = sys.platform.startswith("linux") and not (
            os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
        )
    if headless:
        args.append("--headless")
    args.append(avd)
    android(*args, timeout=timeout)


def stop(avd: str | None = None) -> None:
    android(*(["emulator", "stop"] + ([avd] if avd else [])), check=False)


def ensure_avd(profile: str = "medium_phone", name: str | None = None) -> str:
    """Return an available AVD name, creating one from `profile` if none match."""
    avds = list_avds()
    if name and name in avds:
        return name
    if not name and avds:
        return avds[0]
    create_avd(profile)
    avds = list_avds()
    if not avds:
        raise EmulatorError(f"AVD creation from profile {profile!r} produced no devices")
    return name if (name and name in avds) else avds[0]


# ---------------------------------------------------------------------------
# Device readiness + app deploy
# ---------------------------------------------------------------------------
def wait_for_boot(serial: str | None = None, timeout: float = 180) -> str:
    """Block until the device reports sys.boot_completed=1; return its serial.

    Works for both emulators (AVDs) and physical devices.  For physical devices
    that are already running, this returns almost immediately.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        ser = serial or find_device_serial()
        if ser:
            r = adb("shell", "getprop", "sys.boot_completed", serial=ser, check=False)
            if r.stdout.strip() == "1":
                return ser
        time.sleep(2)
    raise EmulatorError(f"no booted device within {timeout}s")


def install_app(apks: list[str] | str, *, serial: str | None = None) -> None:
    """Deploy an APK to the target device.

    Emulator: uses ``android run --apks`` (handles split APKs + launch).
    Physical device: uses ``adb install`` / ``adb install-multiple``.
    """
    paths = [apks] if isinstance(apks, str) else list(apks)
    if serial and not is_emulator(serial):
        # Physical device path: adb install / adb install-multiple.
        if len(paths) == 1:
            adb("install", "-r", paths[0], serial=serial, timeout=300)
        else:
            adb("install-multiple", "-r", *paths, serial=serial, timeout=300)
    else:
        # Emulator path: android run handles split APKs and launches the app.
        args = ["run", "--apks", ",".join(paths)]
        if serial:
            args += ["--device", serial]
        android(*args, timeout=300)


def is_app_installed(package: str, serial: str | None = None) -> bool:
    out = adb("shell", "pm", "list", "packages", serial=serial, check=False).stdout
    return any(line.strip() == f"package:{package}" for line in out.splitlines())


PACKAGE_ENV = "MESHTASTIC_MCP_ANDROID_PACKAGE"
_LAST_UPDATE_RE = re.compile(r"^\s*lastUpdateTime=(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s*$", re.M)


def _last_update_time(package: str, serial: str | None = None) -> str | None:
    out = adb("shell", "dumpsys", "package", package, serial=serial, check=False).stdout
    m = _LAST_UPDATE_RE.search(out or "")
    return m.group(1) if m else None


def resolve_package(serial: str | None = None) -> str | None:
    """Find which Meshtastic-Android applicationId to drive on the device.

    `MESHTASTIC_MCP_ANDROID_PACKAGE`, when set and installed, wins. Otherwise the
    installed `KNOWN_PACKAGES` entry with the newest `lastUpdateTime` is used, so a
    freshly installed build beats a stale one; if any timestamp cannot be read the
    `KNOWN_PACKAGES` order decides (foss debug first). Returns None if none are
    installed. The app ships under several applicationIds (foss vs google, debug vs
    release) and a device may hold more than one side by side.
    """
    override = os.environ.get(PACKAGE_ENV, "").strip()
    if override and is_app_installed(override, serial=serial):
        return override
    installed = [p for p in KNOWN_PACKAGES if is_app_installed(p, serial=serial)]
    if len(installed) <= 1:
        return installed[0] if installed else None
    times = [_last_update_time(p, serial=serial) for p in installed]
    stamped = [(p, t) for p, t in zip(installed, times, strict=True) if t is not None]
    if len(stamped) < len(installed):
        return installed[0]
    # max() keeps the first of equal timestamps, i.e. KNOWN_PACKAGES order.
    return max(stamped, key=lambda it: it[1])[0]


# ---------------------------------------------------------------------------
# Fresh-install launch (skip onboarding + pre-grant permissions)
# ---------------------------------------------------------------------------
def grant_runtime_permissions(
    package: str | None = None,
    *,
    serial: str | None = None,
    permissions: Sequence[str] = ONBOARDING_PERMISSIONS,
) -> None:
    """Pre-grant the app's runtime permissions via `pm grant` (native, no app code).

    Pre-accepts the permission dialogs the app would otherwise raise during
    onboarding, so a fresh-install automation run isn't blocked on them. Each
    grant is best-effort (check=False): POST_NOTIFICATIONS only exists on API
    33+, and a permission the manifest doesn't declare errors out — neither
    should abort the rest. Pairs with `launch_app(skip_onboarding=True)`.
    """
    pkg = package or resolve_package(serial=serial)
    if not pkg:
        return
    for perm in permissions:
        adb("shell", "pm", "grant", pkg, perm, serial=serial, check=False)


def launch_app(
    package: str | None = None,
    *,
    serial: str | None = None,
    skip_onboarding: bool = False,
    activity: str = MAIN_ACTIVITY,
    skip_connect_confirm: bool = False,
    address: str | None = None,
) -> str:
    """Launch the app's main activity via `am start -n <pkg>/<activity>`; return the activity.

    `skip_onboarding=True` adds the debug-only `--ez skip_onboarding true` extra
    (Meshtastic-Android#6044), which calls onAppIntroCompleted() so a fresh
    install lands straight on the main Connection screen instead of the intro
    flow. That extra is BuildConfig.DEBUG-gated in the app — a harmless no-op on
    release/Play builds or on app versions predating the PR (they just show the
    intro, and the UI-tap 'Skip' fallback in connect_app_to_tcp still handles
    it). Pre-grant the permission dialogs with grant_runtime_permissions() for a
    fully hands-free fresh-install bring-up.

    `skip_connect_confirm=True` adds the debug-only extra that applies a connect deep link
    with no "Connect to this device?" dialog, and `address` (`t<host>:<port>`, `x<mac>`,
    `s<path>`, or `n` to disconnect) sends that `/connections?address=` link in the same
    launch. Both extras are honored only through the `AutomationLauncher` alias, which only
    the shell may start. An app with no alias is launched at `activity` with the same extras,
    which current apps ignore there: the returned activity says which one ran.
    """
    pkg = package or resolve_package(serial=serial)
    if not pkg:
        raise EmulatorError("no Meshtastic app installed to launch (see resolve_package)")
    extras: list[str] = []
    if skip_onboarding:
        extras += ["--ez", EXTRA_SKIP_ONBOARDING, "true"]
    if skip_connect_confirm:
        extras += ["--ez", EXTRA_SKIP_CONNECT_CONFIRM, "true"]
    if address:
        extras += [
            "-a",
            "android.intent.action.VIEW",
            "-d",
            shlex.quote(f"{DEEPLINK_SCHEME}/connections?address={address}"),
        ]
    # Apps that gate the extras on the alias ignore them on MainActivity; older apps
    # have no alias, and `am start` then fails, so fall back to MainActivity.
    if (
        extras
        and activity == MAIN_ACTIVITY
        and _am_start_error(["-n", f"{pkg}/{AUTOMATION_LAUNCHER}", *extras], serial) is None
    ):
        return AUTOMATION_LAUNCHER
    error = _am_start_error(["-n", f"{pkg}/{activity}", *extras], serial)
    if error:
        raise EmulatorError(f"`am start` could not launch {pkg}/{activity}: {error}")
    return activity


def _am_start_error(args: Sequence[str], serial: str | None) -> str | None:
    """Run `am start <args>`; return its error text, or None when it started the activity.

    `am start` exits 0 when it fails, so the output decides. The device shell re-parses the
    arguments: quote any that hold shell metacharacters (a URI with `&`).
    """
    proc = adb("shell", "am", "start", *args, serial=serial, check=False)
    out = f"{proc.stdout or ''}\n{proc.stderr or ''}"
    errors = [ln.strip() for ln in out.splitlines() if ln.strip().startswith("Error")]
    if proc.returncode != 0 or errors:
        return "; ".join(errors) or out.strip() or f"exit {proc.returncode}"
    return None


def prepare_fresh_install(
    package: str | None = None,
    *,
    serial: str | None = None,
) -> None:
    """One call to make a freshly-installed app automation-ready.

    Pre-grants runtime permissions, then launches skipping onboarding — the
    hands-free equivalent of clicking through the intro + accepting every
    permission dialog. After this, drive the app normally (e.g.
    connect_app_to_tcp / deeplink). Both steps are best-effort and degrade
    gracefully on app builds predating Meshtastic-Android#6044 (the UI-tap
    onboarding-skip in connect_app_to_tcp remains the fallback).
    """
    grant_runtime_permissions(package, serial=serial)
    launch_app(package, serial=serial, skip_onboarding=True)


# ---------------------------------------------------------------------------
# Deep links (fast, version-resilient navigation — prefer over UI taps)
# ---------------------------------------------------------------------------
def deeplink(
    path: str,
    *,
    serial: str | None = None,
    package: str | None = None,
    clear_task: bool = False,
) -> None:
    """Fire a Meshtastic-Android deep link via `am start -a VIEW`.

    `path` is the part after the host, e.g. `connections?address=t192.168.1.1:4403`,
    `nodes`, `map/3`, `settings/helpDocs`. See
    docs/en/developer/navigation-and-deep-links.md (or `DeepLinkRouter.route()`
    KDoc in the app source) for the full, current list of supported paths.

    Targets the resolved package explicitly (`resolve_package()` if not given)
    so the intent lands even when the app isn't already foregrounded. Safe to
    call before the app has completed first-run onboarding: the app applies a
    pending deep-link route once onboarding clears rather than dropping it
    (verified live against 2.8.0 fdroid debug, 2026-07-01) — no need to dismiss
    onboarding screens first. `clear_task` rebuilds the activity, so the screen opens
    with no scroll or other state left from an earlier visit; the radio connection
    lives in the service and survives it.
    """
    pkg = package or resolve_package(serial=serial)
    uri = f"{DEEPLINK_SCHEME}/{path.lstrip('/')}"
    # `skip_onboarding` skips the intro on debug builds that predate the
    # AutomationLauncher alias; current apps ignore it on MainActivity, and every
    # build ignores it once onboarding is done, so it is safe to send unconditionally.
    args = [
        "-a",
        "android.intent.action.VIEW",
        "--ez",
        "skip_onboarding",
        "true",
        "-d",
        shlex.quote(uri),
    ]
    if clear_task:
        args[0:0] = ["--activity-clear-task"]
    if pkg:
        args.append(pkg)
    error = _am_start_error(args, serial)
    if error:
        raise EmulatorError(f"deep link {uri} was not delivered: {error}")


def connect_app_via_deeplink(
    address: str, *, serial: str | None = None, package: str | None = None
) -> None:
    """Connect the app to a device by address via the `/connections?address=` deep link.

    `address` is the app's internal transport-prefixed format:
      - `t<host>:<port>` — TCP, e.g. `t192.168.1.168:4403` or `t127.0.0.1:4403`
      - `x<AA:BB:CC:DD:EE:FF>` — BLE MAC
      - `s<path>` — serial/USB, e.g. `s/dev/ttyUSB0`

    Requires Meshtastic-Android built from `main` @ 60119ce9d (2026-07-01,
    meshtastic/Meshtastic-Android#6036) or later. Older builds ignore the
    `address` param (deep link still opens the Connections screen, just
    doesn't auto-connect) — `connect_app_to_tcp()` falls back to UI taps in
    that case, so prefer that entry point unless you know the app is new
    enough.

    One shell call, no UI-tree parsing, no dependency on button positions/
    labels — use this instead of `connect_app_to_tcp`'s UI-tap fallback
    whenever the app build is known to include the address param.
    """
    deeplink(f"connections?address={address}", serial=serial, package=package)


def disconnect_app_via_deeplink(*, serial: str | None = None, package: str | None = None) -> None:
    """Disconnect the app's current device via `/connections?address=n`.

    `n` is the app's internal "no device selected" sentinel (`NO_DEVICE_SELECTED`).
    Same version requirement as `connect_app_via_deeplink`.
    """
    deeplink(f"connections?address={NO_DEVICE_SELECTED}", serial=serial, package=package)


# ---------------------------------------------------------------------------
# TCP connectivity
# ---------------------------------------------------------------------------
def adb_reverse(host_port: int, device_port: int, serial: str | None = None) -> None:
    """Set up an adb reverse tunnel: device's localhost:<device_port> → host:<host_port>.

    This is the physical-device equivalent of the emulator's 10.0.2.2 alias.
    After calling this, the app on the phone can connect to 127.0.0.1:<device_port>
    and reach the host's meshtasticd.
    """
    adb("reverse", f"tcp:{device_port}", f"tcp:{host_port}", serial=serial)


def tcp_dut_address(port: int = DEFAULT_TCP_PORT, *, serial: str | None = None) -> str:
    """Return the host:port the Meshtastic app should connect to for its DUT radio.

    Emulator: returns the AVD host-alias ``10.0.2.2:<port>`` (no tunnel needed).
    Physical device: sets up an adb reverse tunnel and returns ``127.0.0.1:<port>``.
    """
    if serial and not is_emulator(serial):
        adb_reverse(port, port, serial=serial)
        return f"127.0.0.1:{port}"
    return f"{EMULATOR_HOST_ALIAS}:{port}"


# ---------------------------------------------------------------------------
# UI observation — device-type-aware
# ---------------------------------------------------------------------------
def _parse_uiautomator_xml(xml_text: str) -> list[dict[str, Any]]:
    """Flatten uiautomator XML into the same dict schema as `android layout` JSON.

    Schema per element: text, interactions (list), center ([x, y]), and
    optionally content_desc / resource_id / bounds ([x1, y1, x2, y2]) / label
    (stable per-call int, assigned in walk order — only present alongside
    bounds). label is a local convention for the physical-device annotation
    path (Task 2); it has no relation to the emulator's own labeling.
    """
    nodes: list[dict[str, Any]] = []
    next_label = [1]

    def _walk(node: ET.Element) -> None:
        interactions = []
        if node.get("clickable") == "true" or node.get("long-clickable") == "true":
            interactions.append("clickable")
        if node.get("focusable") == "true":
            interactions.append("focusable")
        if node.get("scrollable") == "true":
            interactions.append("scrollable")

        center: list[int] | None = None
        bounds_rect: list[int] | None = None
        bounds = node.get("bounds", "")
        if bounds:
            # Allow negative coords: partially off-screen views report e.g.
            # "[-5,84][1080,210]". A bare \d+ would drop the leading pair and
            # silently leave the element with no tappable center.
            coords = re.findall(r"\[(-?\d+),(-?\d+)\]", bounds)
            if len(coords) == 2:
                x1, y1 = int(coords[0][0]), int(coords[0][1])
                x2, y2 = int(coords[1][0]), int(coords[1][1])
                center = [(x1 + x2) // 2, (y1 + y2) // 2]
                bounds_rect = [x1, y1, x2, y2]

        el: dict[str, Any] = {
            "text": node.get("text", ""),
            "interactions": interactions,
        }
        if center is not None:
            el["center"] = center
        if bounds_rect is not None:
            el["bounds"] = bounds_rect
            el["label"] = next_label[0]
            next_label[0] += 1
        if cd := node.get("content-desc", ""):
            el["content_desc"] = cd
        if rid := node.get("resource-id", ""):
            el["resource_id"] = rid
        nodes.append(el)
        for child in node:
            _walk(child)

    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        # Raise (don't return []) so a malformed/partial dump is distinguishable
        # from a genuinely empty screen — poll_for_text's except EmulatorError
        # then retries the transient mid-animation case, matching the emulator
        # (android layout) path which also raises on bad output.
        raise EmulatorError(f"uiautomator dump was not valid XML: {exc}") from exc
    for child in root:
        _walk(child)
    return nodes


def _ui_dump_physical(serial: str) -> list[dict[str, Any]]:
    """UI dump via uiautomator for physical (non-emulator) devices."""
    out = adb("exec-out", "uiautomator", "dump", "/dev/tty", serial=serial, timeout=30).stdout
    # uiautomator prepends "UI hierchary dumped to: /dev/tty\n" on some versions — strip it.
    xml_start = out.find("<?xml")
    if xml_start == -1:
        xml_start = out.find("<hierarchy")
    if xml_start > 0:
        out = out[xml_start:]
    # Some uiautomator versions (observed live on Pixel 6a / Android 17) also
    # append the same status message *after* the closing tag on the same line,
    # with no separating newline ("...</hierarchy>UI hierchary dumped to: ..."),
    # which trips ET.fromstring with "junk after document element". Truncate at
    # the true end of the XML document rather than trusting EOF.
    xml_end = out.rfind("</hierarchy>")
    if xml_end != -1:
        out = out[: xml_end + len("</hierarchy>")]
    return _parse_uiautomator_xml(out)


def _rect(value: Any) -> list[int] | None:
    """`"[x1,y1][x2,y2]"` or `"[x,y]"` as a list of ints; a list passes through."""
    if isinstance(value, list):
        return value
    if not isinstance(value, str):
        return None
    nums = [int(n) for n in re.findall(r"-?\d+", value)]
    return nums if len(nums) in (2, 4) else None


def _flatten_layout(tree: list[Any]) -> list[dict[str, Any]]:
    """Flatten `android layout` output into the documented element schema.

    The CLI returns one entry per window, each holding a `content` tree; a dialog
    is its own window. Windows are read top layer first, so the first match for a
    label is the one on top. A plain element list (older CLIs) is accepted too.
    """
    windows = [w for w in tree if isinstance(w, dict) and "content" in w]
    if not windows:
        windows = [{"content": tree}]
    windows.sort(key=lambda w: -int(w.get("layer") or 0))
    out: list[dict[str, Any]] = []
    for win in windows:
        stack = list(reversed(win.get("content") or []))
        while stack:
            node = stack.pop()
            if not isinstance(node, dict):
                continue
            el = {k: v for k, v in node.items() if k != "children"}
            for raw, alias in (("content-desc", "content_desc"), ("resource-id", "resource_id")):
                if raw in el:
                    el[alias] = el.pop(raw)
            for key in ("center", "bounds"):
                if key in el and (rect := _rect(el[key])) is not None:
                    el[key] = rect
            if isinstance(el.get("interactions"), list):
                el["interactions"] = [str(i).lower() for i in el["interactions"]]
            if "type" in win:
                el["window"] = win["type"]
            out.append(el)
            stack.extend(reversed(node.get("children") or []))
    return out


def ui_dump(serial: str | None = None, diff: bool = False) -> list[dict[str, Any]]:
    """Return a parsed UI element list for the target device.

    With the ``[android-fast]`` extra a resident uiautomator2 server answers in
    tens of ms (vs seconds for a one-shot dump) and works on animating screens;
    any failure falls back to the plain paths below. ``diff`` is accepted and
    ignored: the CLI made ``--diff`` a no-op.

    Emulator: uses ``android layout``, flattened across windows (a dialog's
    elements come first).
    Physical device: uses ``adb exec-out uiautomator dump``, then ``android layout``
    when the dump fails.
    """
    if u2.available():
        try:
            return u2.dump(serial)
        except Exception:
            u2.reset(serial)
    if serial and not is_emulator(serial):
        try:
            return _ui_dump_physical(serial)
        except EmulatorError:
            # The dump is killed while the Android CLI's input helper holds UI Automation, as it
            # does after a selector action; `android layout` reads through that helper.
            pass
    args = ["layout", "--device", target_device(serial)]
    try:
        out = android(*args, timeout=20.0).stdout.strip()
    except EmulatorError:
        out = ""
    if not out:
        # The idle wait never ends behind an animation (a spinner under a dialog). A screen always
        # has a status bar, yet one read in eight on a Pixel 4a came back empty.
        out = android(*args, "--no-idle").stdout.strip()
    try:
        return _flatten_layout(json.loads(out)) if out else []
    except json.JSONDecodeError as exc:
        raise EmulatorError(f"layout returned non-JSON (WebView/animation?): {exc}") from exc


SCREEN_TAG_PREFIX = "screen:"


def current_screens(serial: str | None = None) -> list[str]:
    """Return the routes of the app screens showing, such as `NodesRoute.Nodes`, top first.

    Meshtastic-Android tags each destination's root `screen:<route>` and shows test tags as
    resource ids. The tag sits on a non-interactive node, which only `android layout --full`
    reports. A list-detail layout shows two. None shows in an app build without the tags or
    on a screen still composing, as right after a cold start: read again. Raises
    when the read holds no app window, as when the app is frozen (a debug build's LeakCanary
    heap dump) or behind a system dialog.
    """
    args = ["layout", f"--device={target_device(serial)}", "--full"]
    try:
        out = android(*args, timeout=20.0).stdout.strip()
    except EmulatorError:
        out = ""
    if not out:
        out = android(*args, "--no-idle").stdout.strip()
    try:
        elements = _flatten_layout(json.loads(out)) if out else []
    except json.JSONDecodeError as exc:
        raise EmulatorError(f"layout returned non-JSON: {exc}") from exc
    if not any(el.get("window") == "APPLICATION" for el in elements):
        raise EmulatorError(
            "the screen read holds no app window: the app is frozen or not in front; take a "
            "screenshot to see which, and read again"
        )
    screens: list[str] = []
    for el in elements:
        rid = str(el.get("resource_id") or "")
        if rid.startswith(SCREEN_TAG_PREFIX) and rid[len(SCREEN_TAG_PREFIX) :] not in screens:
            screens.append(rid[len(SCREEN_TAG_PREFIX) :])
    return screens


def screenshot(out_path: str | Path, *, serial: str | None = None, annotate: bool = False) -> Path:
    """Capture a screenshot to `out_path`.

    Emulator: uses ``android screen capture`` (supports --annotate).
    Physical device: uses ``adb exec-out screencap -p``; when annotate=True,
    boxes are drawn ourselves via `annotate_screenshot` (the android CLI's
    --annotate is emulator-only).
    """
    out_path = Path(out_path)
    if serial and not is_emulator(serial):
        # Write to a temp sibling and os.replace only on success, so a failed or
        # timed-out screencap never leaves a zero-byte/partial PNG for a later
        # OCR/poll consumer to read.
        tmp = out_path.with_suffix(out_path.suffix + ".tmp")
        try:
            with tmp.open("wb") as fh:
                proc = subprocess.run(
                    [_adb_bin(), "-s", serial, "exec-out", "screencap", "-p"],
                    stdout=fh,
                    stderr=subprocess.PIPE,
                    timeout=_DEFAULT_TIMEOUT_S,
                )
        except subprocess.TimeoutExpired as exc:
            tmp.unlink(missing_ok=True)
            raise EmulatorError(f"screencap timed out after {_DEFAULT_TIMEOUT_S}s") from exc
        if proc.returncode != 0:
            tmp.unlink(missing_ok=True)
            raise EmulatorError(f"screencap failed: {proc.stderr.decode(errors='replace').strip()}")
        if annotate:
            elements = ui_dump(serial=serial)
            # Annotate the temp file (not the final path) so the existing
            # os.replace() below moves an already-annotated file into place
            # atomically — a crash/timeout mid-save never leaves a partially
            # annotated PNG at out_path.
            annotate_screenshot(tmp, elements)
            os.replace(tmp, out_path)
            _LAST_ANNOTATED[serial or ""] = {"screenshot": out_path, "elements": elements}
        else:
            os.replace(tmp, out_path)
            # A plain capture at this path/serial invalidates any cached
            # annotation — the file on disk is no longer what _LAST_ANNOTATED
            # describes, so resolve_label must not resolve against it.
            _LAST_ANNOTATED.pop(serial or "", None)
        return out_path
    args = ["screen", "capture", "-o", str(out_path)]
    if annotate:
        args.append("--annotate")
    if serial:
        args += ["--device", serial]
    android(*args)
    if annotate:
        _LAST_ANNOTATED[serial or ""] = {"screenshot": out_path, "elements": None}
    else:
        _LAST_ANNOTATED.pop(serial or "", None)
    return out_path


def annotate_screenshot(png_path: str | Path, elements: list[dict[str, Any]]) -> None:
    """Draw labeled bounding boxes onto `png_path` in place.

    Matches the `#<label>` convention `android screen resolve` uses on the
    emulator path. Used for physical devices only — the emulator path gets
    annotation for free from `android screen capture --annotate`. Requires
    the `[ui]` extra (Pillow); raises EmulatorError if unavailable.

    Only elements with visible content or interactivity — a non-empty
    `interactions` list, non-empty `text`, or non-empty `content_desc` — get a
    box drawn. A real uiautomator dump commonly has 50-150 elements, most of
    them purely structural containers (layout wrappers, a full-screen root)
    with no visible affordance; boxing all of them makes the image unreadable
    and defeats the point of annotation. This is a rendering choice only —
    every element with `bounds`+`label` is still labeled in the underlying
    element list (see `_parse_uiautomator_xml`), so `resolve_label` keeps
    working for labels whose box wasn't drawn.
    """
    try:
        from PIL import Image, ImageDraw
    except ImportError as exc:
        raise EmulatorError(
            "screenshot annotation needs Pillow — install the `[ui]` extra"
        ) from exc

    img = Image.open(png_path).convert("RGB")
    draw = ImageDraw.Draw(img)
    for el in elements:
        bounds = el.get("bounds")
        label = el.get("label")
        if bounds is None or label is None:
            continue
        if not (el.get("interactions") or el.get("text") or el.get("content_desc")):
            continue
        x1, y1, x2, y2 = bounds
        # Real devices can report inverted/malformed rects (e.g. partially
        # off-screen negative coords); normalize ordering so
        # ImageDraw.rectangle (which requires x1<=x2, y1<=y2) never raises.
        x1, x2 = sorted((x1, x2))
        y1, y2 = sorted((y1, y2))
        draw.rectangle([x1, y1, x2, y2], outline="red", width=3)
        draw.text((x1 + 2, y1 + 2), f"#{label}", fill="red")
    img.save(png_path, format="PNG")


def resolve_label(label: int, serial: str | None = None) -> tuple[int, int]:
    """Return (x, y) for a `#<label>` drawn by the most recent
    `screenshot(..., annotate=True)` call for `serial`.

    Emulator: delegates to `android screen resolve` against the cached
    screenshot path. Physical: looks up the label in the cached element
    list directly — no CLI round-trip, since we drew the boxes ourselves.
    """
    key = serial or ""
    cached = _LAST_ANNOTATED.get(key)
    if cached is None:
        raise EmulatorError(
            f"no annotated screenshot captured yet for serial={serial!r}; "
            "call screenshot(..., annotate=True) first"
        )
    if serial and not is_emulator(serial):
        for el in cached["elements"] or []:
            if el.get("label") == label:
                x1, y1, x2, y2 = el["bounds"]
                return ((x1 + x2) // 2, (y1 + y2) // 2)
        raise EmulatorError(f"label #{label} not found in last annotated screenshot")

    args = [
        "screen",
        "resolve",
        "--screenshot",
        str(cached["screenshot"]),
        "--string",
        f"#{label}",
    ]
    out = android(*args).stdout.strip()
    match = re.search(r"(-?\d+)\s+(-?\d+)\s*$", out)
    if not match:
        raise EmulatorError(f"could not parse coordinates from `android screen resolve`: {out!r}")
    return (int(match.group(1)), int(match.group(2)))


def find_text(token: str, serial: str | None = None) -> bool:
    """True when `token` appears anywhere in the current UI tree."""
    return any(token in json.dumps(el) for el in ui_dump(serial=serial))


def tap(x: int, y: int, serial: str | None = None) -> None:
    adb("shell", "input", "tap", str(x), str(y), serial=serial)


def tap_text(token: str, serial: str | None = None, *, timeout: float = 5.0) -> bool:
    """Atomic find-then-tap: resolve `token`'s element at action time and click it.

    Prefer this over dump-then-`tap(x, y)` across separate calls — layouts shift
    between the dump and the tap (a soft keyboard opening is the classic case)
    and stale coordinates land on the wrong widget. With the ``[android-fast]``
    extra the resident server waits for the element; the plain-adb path re-dumps
    once and taps the element's current center. Returns False when not found.

    A uiautomator2 failure is NOT retried on the adb path: a lost response after
    the device already registered the tap would double-tap (possibly a changed
    screen). The connection is reset and the error raised for the caller to
    decide — unlike the read-only :func:`ui_dump`, which falls back freely.
    """
    if u2.available():
        try:
            return u2.tap_text(token, serial, timeout=timeout)
        except Exception as exc:
            u2.reset(serial)
            raise EmulatorError(
                f"uiautomator2 tap_text failed (not retried on adb): {exc}"
            ) from exc
    # No fast path: poll + _find_center (handles center as [x,y] list OR "[x,y]"
    # string, the two forms the emulator/physical paths emit respectively).
    deadline = time.time() + timeout
    while time.time() < deadline:
        c = _find_center(lambda el: el.get("text") == token, serial=serial)
        if c is not None:
            tap(c[0], c[1], serial=serial)
            return True
        time.sleep(0.5)
    return False


def type_text(text: str, serial: str | None = None) -> None:
    """Type `text` into the focused field.

    With the ``[android-fast]`` extra this is Unicode-safe (clipboard-paste) and
    the raw string is sent as-is. The plain-adb fallback uses `input text`,
    which needs spaces as `%s` and runs through the device shell (so `&`, `;`,
    quotes etc. must be shell-quoted) — that encoding lives here, on the
    fallback branch only (encoding it before the fast path would paste a
    literal `%s`). Callers pass the raw text either way.

    Like :func:`tap_text`, a uiautomator2 failure is not retried on the adb path
    (a lost response could double-insert the text); the connection is reset and
    the error raised.
    """
    if u2.available():
        try:
            u2.send_keys(text, serial)
            return
        except Exception as exc:
            u2.reset(serial)
            raise EmulatorError(
                f"uiautomator2 type_text failed (not retried on adb): {exc}"
            ) from exc
    adb("shell", "input", "text", shlex.quote(text.replace(" ", "%s")), serial=serial)


def swipe(x1: int, y1: int, x2: int, y2: int, ms: int = 400, serial: str | None = None) -> None:
    adb("shell", "input", "swipe", str(x1), str(y1), str(x2), str(y2), str(ms), serial=serial)


# ---------------------------------------------------------------------------
# Selector input (`android input`): the element is found when the action runs, so a layout that
# moved since the last dump cannot redirect it, and a missing or ambiguous match acts on nothing.

# How long each `android input` call waits for its element to appear. The first call after the
# CLI installs its on-device helper can miss an element that is on screen without it.
_INPUT_WAIT_MS = 3000
# Under the MCP's 60 s call limit; the slowest call measured, a scroll to the end, took ~21 s.
_INPUT_TIMEOUT_S = 50.0
_SCROLL_END_RETRIES = 2


def target_device(serial: str | None) -> str:
    """`serial`, or the attached emulator; never a device the tool picks for itself.

    With several devices attached, an unqualified `android` or `adb` call either fails or
    acts on a phone another session is using.
    """
    if serial:
        return serial
    found = [s for s, state in list_devices() if state == "device" and is_emulator(s)]
    if not found:
        raise EmulatorError("no emulator is attached; pass the adb serial of the device to drive")
    if len(found) > 1:
        raise EmulatorError(
            f"{len(found)} emulators are attached ({', '.join(found)}); pass the serial to drive"
        )
    return found[0]


def _describe(el: dict[str, Any]) -> str:
    keys = ("text", "content-desc", "resource-id", "class")
    parts = [f"{k}={el[k]!r}" for k in keys if el.get(k)]
    return "{" + ", ".join(parts) + "}"


def _input_failure(selector: str, result: dict[str, Any]) -> EmulatorError:
    status = result.get("status")
    if status == "multiple_matches":
        found = "; ".join(_describe(m) for m in result.get("matches", [])[:8])
        return EmulatorError(
            f"`{selector}` matches more than one element, so nothing was done: {found}. "
            "Add keys to the selector (`text=...,clickable=true`) or pass match='first'."
        )
    if status == "no_matches":
        return EmulatorError(
            f"no element matches `{selector}`, so nothing was done. Text matches a whole label "
            "or one word of it, ignoring case; read the screen (ui_dump) and retry."
        )
    if status == "node_removed":
        return EmulatorError(
            f"the element `{selector}` was replaced while acting on it (a search bar that "
            "expands does this); read the screen again and target the new element."
        )
    return EmulatorError(f"`android input` on `{selector}`: {status}: {result.get('error')}")


def _input(subcommand: str, args: Sequence[str], *, serial: str | None) -> dict[str, Any]:
    """Run one `android input` action and return its result, whatever its status."""
    device = target_device(serial)
    proc = android(
        "input", f"--device={device}", subcommand, *args, timeout=_INPUT_TIMEOUT_S, check=False
    )
    out = proc.stdout
    start = out.find("{")
    try:
        results = json.loads(out[start:])["results"] if start >= 0 else None
    except (ValueError, KeyError, TypeError):
        results = None
    if not results:
        raise EmulatorError(
            f"`android input {subcommand}` gave no JSON result (exit {proc.returncode}); "
            "`android update` to 1.1.16919734 or later.\n"
            f"  stdout: {out.strip()[:400]}\n  stderr: {proc.stderr.strip()[:400]}"
        )
    return results[0]  # type: ignore[no-any-return]


def _selector_args(selector: str, match_first: bool) -> list[str]:
    args = [f"--wait={_INPUT_WAIT_MS}"]
    if match_first:
        args.append("--match=first")
    return [*args, selector]


def tap_selector(
    selector: str, serial: str | None = None, *, match_first: bool = False
) -> dict[str, Any]:
    """Tap the element `selector` names (`text=Save`, `desc=Settings,clickable=true`).

    Returns the element tapped. Raises when none or several match (unless `match_first`).
    """
    result = _input("tap", _selector_args(selector, match_first), serial=serial)
    if result.get("status") != "success":
        raise _input_failure(selector, result)
    return result.get("target", {})  # type: ignore[no-any-return]


def type_into(
    text: str,
    selector: str,
    serial: str | None = None,
    *,
    match_first: bool = False,
    submit: bool = False,
) -> dict[str, Any]:
    """Replace the contents of the field `selector` names with `text`, typed as-is.

    Spaces, quotes, Unicode and a leading `-` survive.
    """
    args = _selector_args(selector, match_first)
    if submit:
        args.insert(0, "--submit")
    result = _input("text", [*args[:-1], "--", text, args[-1]], serial=serial)
    if result.get("status") != "success":
        raise _input_failure(selector, result)
    return result.get("target", {})  # type: ignore[no-any-return]


def scroll(
    container: str,
    *,
    until: str | None = None,
    direction: str = "down",
    serial: str | None = None,
    match_first: bool = False,
) -> dict[str, Any]:
    """Scroll the container `container` names once, or until the element `until` names shows.

    Returns `{found}` with the element when `until` is given, else `{at_end}`, true when the
    container was already at its end. Raises when `until` is still not on screen with the
    container scrolled to its end.
    """
    args = [f"--dir={direction}", *_selector_args(container, match_first)]
    if until:
        args.insert(0, f"--until={until}")
    result = _input("scroll", args, serial=serial)
    # The CLI checks for `until` before its last scroll settles: on a Pixel 4a the first call
    # reported the end in 6 of 6 tries with the target on screen, and the next call found it in
    # 5 of 6. A call at the end returns in seconds, without scrolling.
    for _ in range(_SCROLL_END_RETRIES):
        if result.get("status") != "scrolled_to_end" or not until:
            break
        result = _input("scroll", args, serial=serial)
    if result.get("status") == "scrolled_to_end":
        if until:
            raise EmulatorError(
                f"scrolled `{container}` {direction} to its end and `{until}` never appeared"
            )
        return {"at_end": True}
    if result.get("status") != "success":
        raise _input_failure(container, result)
    return {"found": result.get("target")} if until else {"at_end": False}


def press_key(key: str, serial: str | None = None) -> None:
    """Press a key by name (`back`, `home`, `enter`, `recents`) or Android keycode."""
    result = _input("key", [key], serial=serial)
    if result.get("status") != "success":
        raise EmulatorError(f"`android input key {key}`: {result.get('error') or result}")


def poll_for_text(
    token: str, *, serial: str | None = None, timeout: float = 30, interval: float = 1.0
) -> bool:
    """Bounded poll of the UI tree for `token` (the app-plane oracle)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if find_text(token, serial=serial):
                return True
        except EmulatorError:
            pass  # transient WebView/animation; retry
        time.sleep(interval)
    return False


def clear_logcat(*, serial: str | None = None) -> None:
    """Flush the logcat ring buffer (call before a stimulus to scope the oracle)."""
    adb("logcat", "-c", serial=serial, check=False)


def read_logcat(
    *, serial: str | None = None, tags: list[str] | None = None, grep: str | None = None
) -> str:
    """Dump the current logcat buffer (`-d`), optionally tag-filtered / grepped.

    A lightweight app-event oracle for things that surface in logs but not the
    a11y tree (notifications, background workers, lifecycle). Pair with
    `clear_logcat()` before the stimulus to scope what you read. `grep` is a
    case-insensitive regex (Python `re`) over each line, the same contract as
    `logs_window`; an invalid pattern raises `ValueError` rather than matching
    nothing.
    """
    grep_re = _compile_grep(grep)
    args = ["logcat", "-d", "-v", "brief"]
    if tags:
        args += [*[f"{t}:V" for t in tags], "*:S"]
    out = adb(*args, serial=serial, check=False, timeout=20).stdout or ""
    if grep_re:
        out = "\n".join(ln for ln in out.splitlines() if grep_re.search(ln))
    return out


def _compile_grep(grep: str | None) -> re.Pattern[str] | None:
    if not grep:
        return None
    try:
        return re.compile(grep, re.IGNORECASE)
    except re.error as exc:
        raise ValueError(f"invalid grep regex {grep!r}: {exc}") from exc


def poll_logcat(
    token: str,
    *,
    serial: str | None = None,
    timeout: float = 30,
    interval: float = 1.0,
    tags: list[str] | None = None,
) -> str | None:
    """Bounded poll of logcat for `token`; returns the first matching line or None.

    The log-based app-event oracle (e.g. notification dispatch, geofence
    enter/exit). Call `clear_logcat()` first so a prior run can't false-positive.
    """
    deadline = time.time() + timeout
    needle = token.lower()
    while time.time() < deadline:
        for ln in read_logcat(serial=serial, tags=tags).splitlines():
            if needle in ln.lower():
                return ln.strip()
        time.sleep(interval)
    return None


def poll_notification(
    token: str, *, serial: str | None = None, timeout: float = 30, interval: float = 1.0
) -> str | None:
    """Bounded poll of `dumpsys notification` for `token` (the notification oracle).

    Returns the first matching title/text line, or None. Use for features that
    surface as system notifications (geofence enter/exit, message alerts) which
    don't appear in the foreground a11y tree.
    """
    deadline = time.time() + timeout
    needle = token.lower()
    while time.time() < deadline:
        out = (
            adb(
                "shell",
                "dumpsys",
                "notification",
                "--noredact",
                serial=serial,
                check=False,
                timeout=20,
            ).stdout
            or ""
        )
        for ln in out.splitlines():
            low = ln.lower()
            if needle in low and (
                "android.title" in low or "android.text" in low or "tickertext" in low
            ):
                return ln.strip()
        time.sleep(interval)
    return None


def _find_center(predicate, *, serial: str | None = None) -> tuple[int, int] | None:
    """Return the (x, y) center of the first UI element matching `predicate(el)`."""
    for el in ui_dump(serial=serial):
        if predicate(el):
            c = el.get("center")
            if isinstance(c, str):  # "[x,y]"
                x, y = (int(v) for v in c.strip("[]").split(","))
                return x, y
            if isinstance(c, (list, tuple)) and len(c) == 2:
                return int(c[0]), int(c[1])
    return None


def _tap_text(label: str, *, serial: str | None = None, contains: bool = False) -> bool:
    def pred(el):
        t = el.get("text") or ""
        return (label.lower() in t.lower()) if contains else (t == label)

    xy = _find_center(pred, serial=serial)
    if xy:
        tap(*xy, serial=serial)
        return True
    return False


def connect_app_to_tcp(
    host: str = EMULATOR_HOST_ALIAS,
    port: int = DEFAULT_TCP_PORT,
    *,
    serial: str | None = None,
    settle_s: float = 1.5,
    confirm_timeout_s: float = 20.0,
    prefer_deeplink: bool = True,
    force_reconnect: bool = False,
) -> bool:
    """Connect the app to a TCP node at `host:port`.

    For emulators, pass host=EMULATOR_HOST_ALIAS (default).
    For physical devices, call tcp_dut_address(serial=serial) first to set up the
    adb reverse tunnel, then pass host="127.0.0.1" (or any LAN-reachable host the
    phone can already route to — the reverse tunnel is only needed when the phone
    can't otherwise reach the host, e.g. no shared Wi-Fi).

    Fast path (`prefer_deeplink=True`, default): fires the `/connections?address=`
    deep link (meshtastic/Meshtastic-Android#6036, merged 2026-07-01) — one `adb
    shell am start`, no UI-tree parsing, works even mid-onboarding, version-
    resilient to layout changes. Falls back to the legacy UI-tap flow below if the
    "Not connected" label doesn't clear within `confirm_timeout_s` (covers app
    builds predating the deep link, or a slow/failed connection where the fallback
    won't help either — caller should still verify the final result via the
    device-plane oracle, e.g. `replay_status().connected`, which is authoritative;
    UI text is a best-effort signal only). `confirm_timeout_s` defaults generously
    (20s) because a real handshake + full NodeDB download over TCP visibly takes
    longer than a UI-animation settle — verified live: ~10-30s for a 20-40 node
    capture on a Pixel 6a, occasionally longer. Don't shrink this to `settle_s`-ish
    values; that just makes the (slower, less reliable) UI-tap fallback fire while
    the deep-link connect is still in flight. Note: the Connections screen's
    "Disconnect" button label is present regardless of connection state — don't
    use it as a connected signal, use the absence of "Not connected" instead
    (what this does).

    **Sticky address / auto-reconnect** (verified live 2026-07-01): once the app
    has an address configured, it keeps retrying that address indefinitely on its
    own — a dropped TCP session (e.g. the DUT/replay session restarting) gets
    silently reconnected with no further deep link needed. The converse: re-firing
    `?address=` with the *same* value the app is already using/retrying may be a
    Compose no-op (`LaunchedEffect(key.address)` doesn't restart for an unchanged
    key) — you can't tell from that call alone whether it did anything. Only an
    explicit `/connections?address=n` disconnect (`disconnect_app_via_deeplink`)
    stops the retries. Pass `force_reconnect=True` to disconnect first, guaranteeing
    a fresh, observable handshake even when reconnecting to the same address
    (e.g. after swapping which DUT/replay session is listening on that port).

    Legacy UI-tap flow (`prefer_deeplink=False`, or deep-link confirm timeout):
    codifies the navigation validated live 2026-06-24 against Meshtastic-Android 2.8:
      onboarding Skip ×3 → Connection screen → ensure TCP transport on →
      "Add device manually…" → type address (Port defaults to 4403) → Add.
    Best-effort + UI-driven; layout can shift between app versions, so callers should
    verify the result (e.g. `poll_for_text("Disconnect")` or the node short name).

    Returns True if a connect action was issued (deep link fired, or the UI Add
    action was issued) — not a guarantee of an established connection either way.
    """
    if prefer_deeplink:
        if force_reconnect:
            disconnect_app_via_deeplink(serial=serial)
            time.sleep(settle_s)
        connect_app_via_deeplink(f"t{host}:{port}", serial=serial)
        deadline = time.monotonic() + confirm_timeout_s
        while time.monotonic() < deadline:
            try:
                # Builds after 2.8.1 guard link-initiated connects with a trust
                # dialog ("Connect to this device?"); accept it. Exact-match
                # "Connect" hits the button, not the longer dialog title. While
                # the dialog is up the dump contains only dialog nodes, so the
                # absence of "Not connected" proves nothing — never judge
                # connectivity in the same poll that saw the dialog.
                if find_text("Connect to this device?", serial=serial):
                    _tap_text("Connect", serial=serial)
                elif not find_text("Not connected", serial=serial):
                    return True
            except EmulatorError:
                pass  # transient dump failure (mid-animation) — keep polling
            time.sleep(0.5)
        # Fall through to the UI-tap flow — either an old app build ignoring
        # `?address=`, or a still-in-flight/failed connection the caller must
        # verify regardless. Cheap to attempt; a harmless no-op if already wired.
    # 1. Dismiss onboarding permission pages (BLE/Location/Notifications) — Skip up to 4x.
    for _ in range(4):
        if not _tap_text("Skip", serial=serial):
            break
        time.sleep(settle_s)
    # 2. Ensure the TCP transport section is shown (the pill toggles the Network section).
    if not _find_center(
        lambda e: "add device manually" in (e.get("text") or "").lower(), serial=serial
    ):
        _tap_text("TCP", serial=serial)
        time.sleep(settle_s)
    # 3. Open the manual add dialog.
    if not _tap_text("Add device manually", serial=serial, contains=True):
        return False
    time.sleep(settle_s)
    # 4. Type the address into the focusable field above the (prefilled) port box.
    field = _find_center(
        lambda e: "focusable" in (e.get("interactions") or []) and not (e.get("text") or ""),
        serial=serial,
    )
    if field:
        tap(*field, serial=serial)
        time.sleep(0.5)
        type_text(host, serial=serial)
        time.sleep(0.5)
    # 5. Confirm.
    adb("shell", "input", "keyevent", "111", serial=serial, check=False)  # close keyboard
    time.sleep(0.5)
    return _tap_text("Add", serial=serial)
