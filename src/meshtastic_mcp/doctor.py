# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Environment doctor: probe every external dependency and tell you how to get it.

`capabilities.detect()` answers *which capability groups light up*; this module answers
the follow-up an agent (or a human) actually needs: **for each missing dependency, the
exact, current command to acquire it on this platform.**

Design goals (dev + agent ergonomics):
- One call returns structured, machine-readable results *and* a human report — an agent
  can parse `run()` and self-provision, a dev can read `report()`.
- Acquisition commands are **platform-aware** (macOS/Homebrew vs Debian/apt) and reflect
  the hard-won, current reality (e.g. `idb_companion` lives in the `facebook/fb` tap, and
  `fb-idb` requires Python <= 3.12), not a stale README.
- Every check is non-fatal: probing never raises, so the doctor works on a bare install.

Exposed as the `doctor` MCP tool (`server.py`) and the `meshtastic-mcp doctor` CLI.
"""

from __future__ import annotations

import functools
import importlib.util
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import capabilities, config

# ---------------------------------------------------------------------------
# Platform-aware acquisition hints
# ---------------------------------------------------------------------------
_IS_MAC = sys.platform == "darwin"
_IS_LINUX = sys.platform.startswith("linux")
_IS_WINDOWS = sys.platform == "win32"


def _pkg(mac: str, debian: str = "", *, note: str = "") -> str:
    """Pick the platform-appropriate install command, with an optional note."""
    cmd = mac if _IS_MAC else (debian or mac)
    return f"{cmd}{'  # ' + note if note else ''}"


def _android_cli_install() -> str:
    """Google `android` CLI install (the run/layout/screen tool used by `avd`)."""
    base = "https://dl.google.com/android/cli/latest"
    slug = "darwin_arm64" if _IS_MAC else "linux_x86_64"
    return f"curl -fsSL {base}/{slug}/install.sh | bash"


# ---------------------------------------------------------------------------
# Result model
# ---------------------------------------------------------------------------
STATUS_OK = "ok"
STATUS_MISSING = "missing"
STATUS_DEGRADED = "degraded"  # present but with a caveat (e.g. wrong Python for fb-idb)


@dataclass
class Check:
    """One probed dependency."""

    name: str
    group: str  # core | firmware | android | apple | observability
    status: str  # STATUS_*
    needed_for: str
    detail: str = ""
    fix: str = ""  # the command to acquire it (empty when ok)
    env_override: str = ""  # env var that can point at a custom path/binary

    @property
    def ok(self) -> bool:
        return self.status == STATUS_OK


@dataclass
class DoctorReport:
    platform: str
    capabilities: str
    checks: list[Check] = field(default_factory=list)

    @property
    def missing(self) -> list[Check]:
        return [c for c in self.checks if c.status == STATUS_MISSING]

    @property
    def degraded(self) -> list[Check]:
        return [c for c in self.checks if c.status == STATUS_DEGRADED]

    def to_dict(self) -> dict:
        return {
            "platform": self.platform,
            "capabilities": self.capabilities,
            "ok": not self.missing,
            "checks": [asdict(c) for c in self.checks],
            "missing": [c.name for c in self.missing],
            "degraded": [c.name for c in self.degraded],
            "fix_commands": [c.fix for c in self.checks if c.fix and not c.ok],
        }


# ---------------------------------------------------------------------------
# Probes
# ---------------------------------------------------------------------------
def _which(name: str) -> str | None:
    return shutil.which(name)


def _bin_check(
    name: str,
    group: str,
    needed_for: str,
    fix: str,
    *,
    env_override: str = "",
) -> Check:
    path = _which(name)
    if path:
        return Check(name, group, STATUS_OK, needed_for, detail=path, env_override=env_override)
    return Check(name, group, STATUS_MISSING, needed_for, fix=fix, env_override=env_override)


def _repo_root_check(
    name: str,
    group: str,
    needed_for: str,
    root_or_none_fn,  # callable: () -> Path | None
    env_var: str,
    clone_url: str,
    clone_dir_hint: str,
) -> Check:
    """Generic repo-root check: present + valid → ok; missing → missing with clone hint."""
    root = root_or_none_fn()
    if root:
        return Check(name, group, STATUS_OK, needed_for, detail=str(root), env_override=env_var)
    value = os.environ.get(env_var)
    return Check(
        name,
        group,
        STATUS_MISSING,
        needed_for,
        detail=f"{env_var}={value} is not a {clone_dir_hint} checkout"
        if value
        else f"{env_var} not set",
        fix=(
            f"git clone --recurse-submodules {clone_url} {clone_dir_hint} && "
            f"export {env_var}=$PWD/{clone_dir_hint}"
        ),
        env_override=env_var,
    )


def _firmware_check() -> Check:
    root = config.firmware_root_or_none()
    if root:
        return Check(
            "firmware-tree",
            "firmware",
            STATUS_OK,
            "build / flash / boards / userprefs",
            detail=str(root),
            env_override="MESHTASTIC_FIRMWARE_ROOT",
        )
    return Check(
        "firmware-tree",
        "firmware",
        STATUS_MISSING,
        "build / flash / boards / userprefs",
        detail="no platformio.ini above cwd",
        fix="git clone https://github.com/meshtastic/firmware && "
        "export MESHTASTIC_FIRMWARE_ROOT=$PWD/firmware",
        env_override="MESHTASTIC_FIRMWARE_ROOT",
    )


def _sdr_check() -> Check:
    """RF-compliance oracle (`rf_scan`/`rf_confirm_tx`): needs `pyrtlsdr` importable
    (the `sdr` extra) *and* librtlsdr on the system *and* an RTL-SDR attached.
    Reports the most specific missing piece rather than a generic "not available".
    """
    from . import sdr as sdr_mod

    try:
        from rtlsdr import RtlSdr  # noqa: F401
    except ImportError:
        return Check(
            "pyrtlsdr",
            "sdr",
            STATUS_MISSING,
            "RF-compliance oracle (rf_scan / rf_confirm_tx)",
            detail="pyrtlsdr not importable",
            fix="pip install 'meshtastic-mcp[sdr]'  # bundles pyrtlsdrlib (prebuilt librtlsdr)",
        )
    except Exception as exc:
        # `import rtlsdr` binds librtlsdr symbols at import time, so a wrong/old
        # system librtlsdr (e.g. Homebrew's osmocom fork, missing
        # rtlsdr_set_dithering) raises AttributeError here, not ImportError.
        return Check(
            "pyrtlsdr",
            "sdr",
            STATUS_MISSING,
            "RF-compliance oracle (rf_scan / rf_confirm_tx)",
            detail=f"pyrtlsdr installed but failed to bind librtlsdr: {exc}",
            fix="pip install pyrtlsdrlib  # prebuilt librtlsdr with the ABI pyrtlsdr "
            "expects; preferred over a system librtlsdr (e.g. Homebrew's) that lacks "
            "rtlsdr_set_dithering",
        )
    try:
        devices = sdr_mod.list_devices()
    except sdr_mod.SdrError as exc:
        # librtlsdr already imported/bound OK above, so this is a USB
        # enumeration failure (libusb) — a device/permissions problem, not a
        # missing library. Don't re-suggest installing librtlsdr here.
        return Check(
            "rtl-sdr-device",
            "sdr",
            STATUS_MISSING,
            "RF-compliance oracle (rf_scan / rf_confirm_tx)",
            detail=str(exc),
            fix=_pkg(
                "no RTL-SDR found — plug one in and check the USB connection",
                "no RTL-SDR found — plug one in; on Linux you may need udev rules "
                "(plugdev group / an SDR rules file) for non-root access",
            ),
        )
    if not devices:
        return Check(
            "rtl-sdr-device",
            "sdr",
            STATUS_MISSING,
            "RF-compliance oracle (rf_scan / rf_confirm_tx)",
            detail="pyrtlsdr + librtlsdr present, but no RTL-SDR attached",
            fix="plug in an RTL-SDR (e.g. a NooElec NESDR) and retry",
        )
    return Check(
        "rtl-sdr-device",
        "sdr",
        STATUS_OK,
        "RF-compliance oracle (rf_scan / rf_confirm_tx)",
        detail=f"{len(devices)} device(s): {', '.join(devices)}",
    )


def _power_meter_check() -> Check:
    """PA-calibration bench (`pa_meter_status`/`pa_measure`/`pa_sweep`): needs an
    ImmersionRC RF Power Meter v2 (USB CDC, VID 0x04D8/PID 0x000A) attached and
    powered on. No pip extra — the driver is pure `pyserial` (a core dep).
    """
    from . import power_meter

    needed = "PA-calibration bench (pa_meter_status / pa_measure / pa_sweep)"
    meters = power_meter.list_meters()
    if meters:
        return Check(
            "rf-power-meter",
            "power_meter",
            STATUS_OK,
            needed,
            detail=f"{len(meters)} meter(s): {', '.join(meters)}",
        )
    return Check(
        "rf-power-meter",
        "power_meter",
        STATUS_MISSING,
        needed,
        detail="no ImmersionRC meter (VID 0x04D8/PID 0x000A) found",
        fix=_pkg(
            "plug in an ImmersionRC RF Power Meter v2 and power it on "
            "(it auto-powers-off on a battery timeout and drops off USB)",
            "plug in an ImmersionRC RF Power Meter v2 and power it on; on Linux you may "
            "need dialout-group / udev access to the CDC port",
        ),
    )


def _tak_check() -> Check:
    """TAKPacketV2 wire compression (replay sim `profile tak.wire="v2"`): needs the
    meshtastic-tak SDK (the `tak` dependency group). Optional — the sim emits legacy
    uncompressed TAKPacket without it.
    """
    from .replay import tak

    if tak.available():
        return Check(
            "meshtastic-tak",
            "tak",
            STATUS_OK,
            'TAKPacketV2 zstd wire compression (replay sim tak.wire="v2")',
            detail="meshtastic-tak importable",
        )
    return Check(
        "meshtastic-tak",
        "tak",
        STATUS_MISSING,
        'TAKPacketV2 zstd wire compression (replay sim tak.wire="v2")',
        detail="meshtastic-tak not importable (legacy TAKPacket still works)",
        fix=tak.INSTALL_HINT,
    )


def _sdk_cli_check() -> Check:
    """Kotlin-SDK device-IO bridge (`sdk_*` tools): needs the meshtastic-sdk sample
    CLI resolvable via $MESHTASTIC_MCP_SDK_CLI or a $MESHTASTIC_SDK_ROOT checkout
    with its executable jar built, and Java to run that jar. Experimental / opt-in.
    """
    from . import sdk_cli

    needed_for = (
        "experimental Kotlin-SDK device-IO bridge (sdk_status / sdk_device_info / "
        "sdk_list_nodes / sdk_send_text)"
    )
    path = sdk_cli.cli_path()
    if path is None:
        return Check(
            "sdk-cli",
            "sdk",
            STATUS_MISSING,
            needed_for,
            detail="cli not resolvable",
            fix=(
                "git clone https://github.com/meshtastic/meshtastic-sdk && "
                f"cd meshtastic-sdk && {sdk_cli.BUILD_COMMAND}, then set "
                "MESHTASTIC_SDK_ROOT to that checkout (or MESHTASTIC_MCP_SDK_CLI to the jar)"
            ),
            env_override=sdk_cli.CLI_ENV,
        )
    jdk = sdk_cli.JAVA_VERSION
    jdk_fix = _pkg(f"brew install --cask temurin@{jdk}", f"apt install openjdk-{jdk}-jdk")
    try:
        argv = sdk_cli.launch_argv(path)
    except sdk_cli.SdkCliError:
        return Check(
            "sdk-cli",
            "sdk",
            STATUS_MISSING,
            needed_for,
            detail=f"{path} needs Java, and none is on PATH or in JAVA_HOME",
            fix=jdk_fix,
            env_override="JAVA_HOME",
        )
    if len(argv) > 1:
        major, line = _java_version(argv[0])
        if major is None and line:
            return Check(
                "sdk-cli",
                "sdk",
                STATUS_DEGRADED,
                needed_for,
                detail=f"{argv[0]} printed no Java version: {line}",
                fix=jdk_fix,
                env_override="JAVA_HOME",
            )
        if major is not None and major < jdk:
            return Check(
                "sdk-cli",
                "sdk",
                STATUS_DEGRADED,
                needed_for,
                detail=f"JDK {major} found at {argv[0]}; the SDK CLI's jar needs ≥{jdk}",
                fix=jdk_fix,
                env_override="JAVA_HOME",
            )
    return Check(
        "sdk-cli",
        "sdk",
        STATUS_OK,
        needed_for,
        detail=" ".join(argv),
        env_override=sdk_cli.CLI_ENV,
    )


def _discord_check() -> Check:
    """Read-only Discord source (`discord_*` tools): needs a bot token via
    $DISCORD_BOT_TOKEN or the token file. Validated with one GET /users/@me/guilds.
    """
    from . import discord

    needed = (
        "read-only Discord source (discord_search / discord_read / discord_thread / …), "
        "served by meshtastic-mcp-discord"
    )
    if not discord.available():
        return Check(
            "discord",
            "discord",
            STATUS_MISSING,
            needed,
            detail="no bot token",
            fix=(
                f"save a read-only bot token to {discord.token_path()} (chmod 600) "
                f"or export {discord.TOKEN_ENV}, then register meshtastic-mcp-discord "
                "(`meshtastic-mcp install --discord`) — see docs/discord.md"
            ),
            env_override=discord.TOKEN_ENV,
        )
    rep = discord.status()
    if not rep.get("ok"):
        return Check(
            "discord",
            "discord",
            STATUS_DEGRADED,
            needed,
            detail=str(rep.get("error", "")),
            fix=(
                "reset the token in the Discord Developer Portal, or have a server admin "
                "invite the bot"
            ),
            env_override=discord.TOKEN_ENV,
        )
    guilds = ", ".join(g["name"] for g in rep.get("guilds", [])) or "(no guild)"
    op = rep.get("operator")
    who = (
        f" · operator {op['username']}"
        if op
        else f" · no operator (set ${discord.USER_ENV} or save one to "
        f"{discord.user_path()} for 'me')"
    )
    if rep.get("warning"):
        who = f" · {rep['warning']}"
    return Check(
        "discord",
        "discord",
        STATUS_OK,
        needed,
        detail=f"{rep['token_source']} → {guilds}{who}",
        env_override=discord.TOKEN_ENV,
    )


# Headers the Portduino `native` / `native-macos` meshtasticd build needs. The env's build_flags in
#   variants/native/portduino/platformio.ini already point at the Homebrew prefixes, so the only
#   failure mode is the package not being installed — which surfaces as a bare `fatal error: 'x.h'
#   file not found` several minutes into a build. Probe up front instead.
# Each entry: (brew formula, header path relative to the Homebrew prefix).
# Prefix-relative, not absolute: Homebrew is /opt/homebrew on Apple silicon and /usr/local on
# Intel, so a hard-coded prefix reports every formula missing on an Intel Mac even when all of
# them are installed — telling the user to install what they already have.
_MESHTASTICD_DEPS_MAC: tuple[tuple[str, str], ...] = (
    ("argp-standalone", "opt/argp-standalone/include/argp.h"),
    ("yaml-cpp", "opt/yaml-cpp/include/yaml-cpp/yaml.h"),
    ("jsoncpp", "opt/jsoncpp/include/json/json.h"),
    ("libuv", "include/uv.h"),
    ("openssl@3", "opt/openssl@3/include/openssl/ssl.h"),
)

# Debian: (apt package, header path relative to an include root).
# argp is part of glibc on Debian, so argp.h comes from libc6-dev — there is no libargp-dev to
# install, and naming one would make the fix line fail with "Unable to locate package". The
# standalone formula only exists where the platform libc lacks argp, which is why macOS needs it.
#
# Root-relative for the same reason the macOS entries are prefix-relative: hard-coding
# /usr/include reports every package missing on any toolchain that keeps its headers elsewhere —
# Nix, Homebrew-on-Linux, a --prefix build, a cross sysroot — and then tells the user to install
# what they already have. Resolved against _c_include_dirs().
_MESHTASTICD_DEPS_DEBIAN: tuple[tuple[str, str], ...] = (
    ("libc6-dev", "argp.h"),
    ("libyaml-cpp-dev", "yaml-cpp/yaml.h"),
    ("libjsoncpp-dev", "jsoncpp/json/json.h"),
    ("libuv1-dev", "uv.h"),
    ("libssl-dev", "openssl/ssl.h"),
)

# The FHS roots every Linux toolchain searches without being told.
_DEFAULT_INCLUDE_DIRS: tuple[str, ...] = ("/usr/include", "/usr/local/include")

# Environment variables GCC and Clang read as bare directory lists (os.pathsep-separated).
_INCLUDE_PATH_VARS: tuple[str, ...] = ("CPATH", "CPLUS_INCLUDE_PATH", "C_INCLUDE_PATH")

# Environment variables carrying compiler *flags*, from which include dirs must be parsed.
# NIX_CFLAGS_COMPILE is how a Nix shell hands its headers to the wrapped compiler; it is a
# plain string of `-isystem <dir>` pairs and nothing else on PATH reveals those directories.
_INCLUDE_FLAG_VARS: tuple[str, ...] = ("NIX_CFLAGS_COMPILE", "CXXFLAGS", "CFLAGS")

# Flags that take the directory as the FOLLOWING argument, rather than glued on as -I<dir>.
_INCLUDE_FLAGS_WITH_ARG: frozenset[str] = frozenset({"-I", "-isystem", "-idirafter", "-iquote"})


def _c_include_dirs() -> list[Path]:
    """Include roots a C/C++ compile on this machine would actually search.

    The FHS defaults plus anything the environment adds, because "is the header installed"
    and "is the header at /usr/include" are not the same question. Order is preserved and
    duplicates dropped so the result reads like a real search path.

    Deliberately environment-only: no compiler is spawned. This runs on every `doctor` call,
    must never raise, and a subprocess would add a failure mode (and a timeout) to a probe
    whose whole job is to be cheap and reliable.
    """
    found: list[Path] = [Path(d) for d in _DEFAULT_INCLUDE_DIRS]

    for var in _INCLUDE_PATH_VARS:
        # Empty components are dropped on purpose. GCC does read them as "the current working
        # directory" (verified: `CPATH=:/other` resolves <probe.h> from the compile's cwd), but
        # the cwd that would matter is PlatformIO's during `pio run`, not this process's when
        # someone happens to run `doctor`. Honouring it here would resolve against the wrong
        # directory and make the probe answer differently depending on where it was invoked
        # from — green inside any tree that vendors a yaml-cpp/, while the build still fails.
        found.extend(Path(e) for e in os.environ.get(var, "").split(os.pathsep) if e)

    for var in _INCLUDE_FLAG_VARS:
        try:
            tokens = shlex.split(os.environ.get(var, ""))
        except ValueError:
            # Unbalanced quotes in someone's CFLAGS must not take the whole doctor down.
            continue
        expect_dir = False
        for token in tokens:
            if expect_dir:
                found.append(Path(token))
                expect_dir = False
            elif token in _INCLUDE_FLAGS_WITH_ARG:
                expect_dir = True
            elif token.startswith("-I"):
                found.append(Path(token[2:]))

    return list(dict.fromkeys(found))


def _brew_prefix() -> Path | None:
    """Homebrew's install prefix, or None when brew is not on PATH.

    /opt/homebrew on Apple silicon, /usr/local on Intel. Asking brew is the only reliable way,
    and this module already shells out to `brew --prefix` elsewhere for the same reason.
    """
    brew = _which("brew")
    if not brew:
        return None
    try:
        out = subprocess.run(
            [brew, "--prefix"], capture_output=True, text=True, timeout=10, check=True
        )
    except (subprocess.SubprocessError, OSError):
        return None
    prefix = out.stdout.strip()
    return Path(prefix) if prefix else None


def _meshtasticd_build_check() -> Check:
    """Native `meshtasticd` build prerequisites (the hardware-free virtual-radio path).

    `scripts/build_meshtasticd.sh` compiles real firmware for the host so tests can drive a real
    AdminModule over TCP with no radio attached. On macOS that needs four Homebrew formulae
    supplying glibc-isms and libraries Apple does not ship; missing any one fails the build
    partway through with an unexplained missing-header error.
    """
    name, group = "meshtasticd-build-deps", "firmware"
    needed = "build native meshtasticd (hardware-free virtual radio)"

    if _IS_MAC:
        prefix = _brew_prefix()
        if prefix is None:
            return Check(
                name,
                group,
                STATUS_MISSING,
                needed,
                detail="Homebrew is not installed, so the build prerequisites cannot be probed "
                "or acquired.",
                fix='/bin/bash -c "$(curl -fsSL '
                'https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"',
            )
        missing = [f for f, rel in _MESHTASTICD_DEPS_MAC if not (prefix / rel).exists()]
        installer, env = "brew install", "native-macos"
    else:
        # Probe on Linux too. Returning ok unconditionally made this a check in name only: a
        # Debian user missing a package got a green tick and then the exact missing-header build
        # failure this exists to pre-empt.
        #
        # Searched across the real include path, not just /usr/include — see _c_include_dirs.
        include_dirs = _c_include_dirs()
        missing = [
            pkg
            for pkg, header in _MESHTASTICD_DEPS_DEBIAN
            if not any((root / header).exists() for root in include_dirs)
        ]
        installer, env = "sudo apt install", "native"

    if not missing:
        return Check(name, group, STATUS_OK, needed)
    return Check(
        name,
        group,
        STATUS_MISSING,
        needed,
        detail=f"missing: {', '.join(missing)}. "
        f"Without these `pio run -e {env}` fails with a missing-header error.",
        fix=f"{installer} {' '.join(missing)}",
    )


def _pio_check() -> Check:
    try:
        path = config.pio_bin()
        return Check(
            "platformio",
            "firmware",
            STATUS_OK,
            "build / flash native + embedded targets",
            detail=str(path),
            env_override="MESHTASTIC_PIO_BIN",
        )
    except config.ConfigError as exc:
        return Check(
            "platformio",
            "firmware",
            STATUS_MISSING,
            "build / flash native + embedded targets",
            detail=str(exc),
            fix="pipx install platformio  # or `pip install platformio`",
            env_override="MESHTASTIC_PIO_BIN",
        )


def _idb_interpreter_version() -> tuple[int, int] | None:
    """Best-effort: the Python (major, minor) behind the `idb` console script.

    `idb` is typically a pipx console script whose shebang points at its own venv
    interpreter — *not* the meshtastic-mcp server interpreter — so that's the version that
    actually matters for the fb-idb asyncio breakage. Returns None if undeterminable.
    """
    exe = _which("idb")
    if not exe:
        return None
    try:
        with open(exe, encoding="utf-8", errors="replace") as fh:
            first = fh.readline()
    except OSError:
        return None
    if not first.startswith("#!"):
        return None
    interp = first[2:].strip().split()[0]
    try:
        out = subprocess.run(
            [interp, "-c", "import sys;print(sys.version_info[0],sys.version_info[1])"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        major, minor = (int(x) for x in out.stdout.split())
        return major, minor
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _fbidb_check() -> Check:
    """fb-idb (the `idb` client) breaks on Python 3.14 (asyncio.get_event_loop removed)."""
    if _which("idb") is None:
        return Check(
            "fb-idb",
            "apple",
            STATUS_MISSING,
            "iOS Simulator UI dump + tap/text (the adb analog)",
            fix=_pkg(
                "brew install python@3.12 && "
                "pipx install --python $(brew --prefix)/bin/python3.12 fb-idb",
                note="fb-idb needs Python <= 3.12",
            ),
        )
    # Inspect the interpreter the `idb` script actually runs under (not the server's).
    ver = _idb_interpreter_version()
    if ver is not None and ver >= (3, 14):
        return Check(
            "fb-idb",
            "apple",
            STATUS_DEGRADED,
            "iOS Simulator UI dump + tap/text",
            detail=f"idb runs under Python {ver[0]}.{ver[1]}; fb-idb uses the removed "
            "asyncio.get_event_loop and will crash. Reinstall under <=3.12.",
            fix="pipx reinstall fb-idb --python $(brew --prefix)/bin/python3.12",
        )
    detail = _which("idb") or ""
    if ver is not None:
        detail += f"  (python {ver[0]}.{ver[1]})"
    return Check("fb-idb", "apple", STATUS_OK, "iOS Simulator UI dump + tap/text", detail=detail)


def _ocr_check() -> Check:
    """OCR is optional; report the active backend or how to get one."""
    have_tesseract = _which("tesseract") is not None
    try:
        import pytesseract  # noqa: F401

        have_pytesseract = True
    except Exception:
        have_pytesseract = False
    try:
        import easyocr  # noqa: F401

        have_easyocr = True
    except Exception:
        have_easyocr = False

    if have_easyocr or (have_pytesseract and have_tesseract):
        backend = "easyocr" if have_easyocr else "pytesseract+tesseract"
        return Check(
            "ocr",
            "observability",
            STATUS_OK,
            "OLED screen-capture text extraction",
            detail=f"backend={backend}",
            env_override="MESHTASTIC_UI_OCR_BACKEND",
        )
    return Check(
        "ocr",
        "observability",
        STATUS_MISSING,
        "OLED screen-capture text extraction (optional)",
        detail="no OCR backend importable",
        fix=_pkg(
            "pip install 'meshtastic-mcp[ocr]'  # or brew install tesseract",
            "pip install 'meshtastic-mcp[ocr]'  # or apt install tesseract-ocr",
        ),
        env_override="MESHTASTIC_UI_OCR_BACKEND",
    )


def _java_check() -> Check:
    """JDK 17+, which an app version from before the Kotlin Toolchain needs for Gradle."""
    java = _which("java")
    if not java:
        return Check(
            "java",
            "android",
            STATUS_MISSING,
            "build an APK older than 2.8.6 from source (Gradle, JDK 17+)",
            fix=_pkg(
                "brew install --cask temurin@21",
                "apt install openjdk-21-jdk  # or use SDKMAN: sdk install java 21-tem",
            ),
            env_override="JAVA_HOME",
        )
    major, ver_line = _java_version(java)
    if major is not None and major < 17:
        return Check(
            "java",
            "android",
            STATUS_DEGRADED,
            "build APK from source",
            detail=f"JDK {major} found at {java}; Gradle needs ≥17",
            fix=_pkg(
                "brew install --cask temurin@21",
                "apt install openjdk-21-jdk",
            ),
            env_override="JAVA_HOME",
        )
    detail = f"{java}  ({ver_line})" if ver_line else java
    return Check("java", "android", STATUS_OK, "build an older APK from source", detail=detail)


def _java_version(java: str) -> tuple[int | None, str]:
    """The major version and the line of `java -version` that carries it, best effort.

    With no version on any line the major is `None` and the line is the first
    one printed, or empty when `java` printed nothing or could not be run.
    """
    try:
        out = subprocess.run([java, "-version"], capture_output=True, text=True, timeout=5)
    except Exception:
        return None, ""
    lines = (out.stderr or out.stdout).splitlines()
    # e.g. 'openjdk version "21.0.3" ...' or 'java version "17.0.10" ...'; a
    # 'Picked up JAVA_TOOL_OPTIONS: ...' line comes first when that variable is set.
    for line in lines:
        m = re.search(r'"(\d+)(?:\.(\d+))?', line)
        if not m:
            continue
        major = int(m.group(1))
        # Java 9+: version string is just the major (11, 17, 21…)
        # Java 8: "1.8.0_xxx", so major==1 and minor==8
        if major == 1 and m.group(2):
            major = int(m.group(2))
        return major, line
    return None, lines[0] if lines else ""


def _android_sdk_check() -> Check:
    """Android SDK (ANDROID_HOME / ANDROID_SDK_ROOT) the app build needs."""
    sdk = os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT")
    if not sdk:
        # Try well-known defaults before flagging missing.
        candidates = [
            Path.home() / "Library" / "Android" / "sdk",  # macOS / Android Studio
            Path.home() / "Android" / "Sdk",  # Linux / Android Studio
        ]
        for c in candidates:
            if c.is_dir():
                sdk = str(c)
                break
    if sdk and Path(sdk).is_dir():
        return Check(
            "android-sdk",
            "android",
            STATUS_OK,
            "build APK from source (ANDROID_HOME)",
            detail=sdk,
            env_override="ANDROID_HOME",
        )
    return Check(
        "android-sdk",
        "android",
        STATUS_MISSING,
        "build APK from source (ANDROID_HOME)",
        fix=_pkg(
            "brew install --cask android-studio  # sets up SDK automatically",
            "apt install android-sdk  # or install Android Studio from developer.android.com",
        ),
        env_override="ANDROID_HOME",
    )


def _gh_auth_check() -> Check:
    """gh presence AND a live login — the FleetSuite nightly posts its bake
    report as a GitHub issue via the operator's gh keyring auth."""
    needed = "FleetSuite nightly report delivery (gh issue create)"
    path = _which("gh")
    if not path:
        return Check(
            "gh-auth",
            "nightly-report",
            STATUS_MISSING,
            needed,
            fix=_pkg("brew install gh", "apt install gh  # or: https://cli.github.com"),
        )
    # Distinguish a genuine "not logged in" (→ gh auth login) from a timeout or
    # exec failure (→ different remediation), so the operator isn't sent to an
    # ineffective command.
    try:
        res = subprocess.run([path, "auth", "status"], capture_output=True, text=True, timeout=10)
    except subprocess.TimeoutExpired:
        return Check(
            "gh-auth",
            "nightly-report",
            STATUS_DEGRADED,
            needed,
            detail="`gh auth status` timed out — check network / gh config",
            fix="gh auth status  # investigate the hang",
        )
    except OSError as exc:
        return Check(
            "gh-auth",
            "nightly-report",
            STATUS_DEGRADED,
            needed,
            detail=f"could not run gh: {exc}",
            fix="gh auth status  # verify the gh install",
        )
    if res.returncode != 0:
        return Check(
            "gh-auth",
            "nightly-report",
            STATUS_DEGRADED,
            needed,
            detail=(res.stderr or res.stdout or "gh is installed but not logged in").strip()[:200],
            fix="gh auth login",
        )
    return Check("gh-auth", "nightly-report", STATUS_OK, needed, detail=path)


_VHFILTER_URL = "https://www.virtualhere.com/sites/default/files/usbserver/vhfilterexe/vhfilter.exe"


def _vhfilter_check(needed: str) -> Check:
    """Windows stand-in for the uhubctl check.

    uhubctl cannot switch port power on Windows at any version, so looking
    for it there only produces a misleading `apt install` hint. What is
    checked instead is VirtualHere's `vhfilter.exe` plus its kernel filter
    driver, which needs an elevated install and a reboot before it does
    anything — a binary on PATH alone is not enough, so a registered but
    not-yet-started service is reported as degraded rather than ok.
    """
    path = _which("vhfilter") or os.environ.get("MESHTASTIC_VHFILTER_BIN")
    install = (
        f"curl -o vhfilter.exe {_VHFILTER_URL}\n"
        "# then from an ELEVATED prompt:\n"
        "vhfilter --install-filter   # and reboot afterwards"
    )
    if not path:
        return Check(
            "vhfilter",
            "observability",
            STATUS_MISSING,
            needed,
            detail="uhubctl cannot drive port power on Windows; vhfilter replaces it",
            fix=install,
            env_override="MESHTASTIC_VHFILTER_BIN",
        )

    driver = Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32" / "drivers"
    if not (driver / "vhfilter.sys").is_file():
        return Check(
            "vhfilter",
            "observability",
            STATUS_DEGRADED,
            needed,
            detail=f"{path} found but the filter driver is not installed",
            fix="vhfilter --install-filter   # elevated, then reboot",
            env_override="MESHTASTIC_VHFILTER_BIN",
        )

    # The driver only attaches to the hub stack at boot, so a freshly
    # installed filter reports as present but switches nothing until then.
    # A probe that cannot run is not a healthy probe. Reporting ok here would
    # tell someone their power-cycle path is fine when it is unusable, which
    # is the one thing a doctor must not do.
    try:
        res = subprocess.run([path, "--list-hubs"], capture_output=True, text=True, timeout=20)
    except Exception as exc:
        return Check(
            "vhfilter",
            "observability",
            STATUS_DEGRADED,
            needed,
            detail=f"{path} could not be run: {type(exc).__name__}: {exc}".strip()[:300],
            fix="check MESHTASTIC_VHFILTER_BIN points at a working vhfilter.exe",
            env_override="MESHTASTIC_VHFILTER_BIN",
        )

    if res.returncode != 0:
        return Check(
            "vhfilter",
            "observability",
            STATUS_DEGRADED,
            needed,
            detail=(
                f"{path} --list-hubs exited {res.returncode}: "
                f"{(res.stderr or res.stdout or '').strip()[:200]}"
            ),
            fix="vhfilter --install-filter   # elevated, then reboot",
            env_override="MESHTASTIC_VHFILTER_BIN",
        )

    hub_lines = [ln for ln in res.stdout.splitlines() if ln.strip().startswith("USB\\")]
    if not hub_lines:
        return Check(
            "vhfilter",
            "observability",
            STATUS_OK,
            needed,
            detail=f"{path} (no PPPS-capable hub detected — plug one in to use)",
            env_override="MESHTASTIC_VHFILTER_BIN",
        )
    return Check(
        "vhfilter",
        "observability",
        STATUS_OK,
        needed,
        detail=f"{path} ({len(hub_lines)} PPPS hub(s) visible)",
        env_override="MESHTASTIC_VHFILTER_BIN",
    )


def _uhubctl_check() -> Check:
    """Check uhubctl presence *and* whether it works without root (udev rules)."""
    needed = "USB power-cycle fault injection / flash recovery (optional)"
    if _IS_WINDOWS:
        return _vhfilter_check(needed)

    path = _which("uhubctl") or os.environ.get("MESHTASTIC_UHUBCTL_BIN")

    if not path:
        return Check(
            "uhubctl",
            "observability",
            STATUS_MISSING,
            needed,
            fix=_pkg("brew install uhubctl", "apt install uhubctl"),
            env_override="MESHTASTIC_UHUBCTL_BIN",
        )

    # Binary found — now check whether it can actually enumerate hubs without root.
    # `uhubctl` exits non-zero and prints a permission error when udev rules are absent.
    if _IS_LINUX:
        try:
            res = subprocess.run(
                [path],
                capture_output=True,
                text=True,
                timeout=5,
            )
            permission_error = "permission" in (res.stderr + res.stdout).lower()
            no_devices = "no compatible" in (res.stderr + res.stdout).lower()

            if permission_error:
                udev_rule = (
                    "sudo curl -fsSL https://raw.githubusercontent.com/mvp/uhubctl/master"
                    "/udev/rules.d/52-usb.rules -o /etc/udev/rules.d/52-usb.rules "
                    "&& sudo udevadm trigger --attr-match=subsystem=usb"
                )
                if (
                    "dialout"
                    not in subprocess.run(["groups"], capture_output=True, text=True).stdout
                ):
                    udev_rule += "\nsudo usermod -a -G dialout $USER  # then log out + back in"
                return Check(
                    "uhubctl",
                    "observability",
                    STATUS_DEGRADED,
                    needed,
                    detail=f"{path} found but USB permission denied (udev rules missing)",
                    fix=udev_rule,
                    env_override="MESHTASTIC_UHUBCTL_BIN",
                )

            if no_devices:
                # Binary works (no permission error) but no supported hubs plugged in yet.
                return Check(
                    "uhubctl",
                    "observability",
                    STATUS_OK,
                    needed,
                    detail=f"{path} (no supported hub detected — plug one in to use)",
                    env_override="MESHTASTIC_UHUBCTL_BIN",
                )
        except Exception:
            pass

    return Check(
        "uhubctl",
        "observability",
        STATUS_OK,
        needed,
        detail=path,
        env_override="MESHTASTIC_UHUBCTL_BIN",
    )


def _ble_sniffer_check() -> Check:
    """Off-device BLE capture (`ble_sniff_start`/`_poll`/`_stop`): needs an nRF Sniffer
    dongle attached *and* Nordic's `nrfutil-ble-sniffer` plugin binary. Reports the
    more specific missing piece; `ble_sniff_status` stays available either way and
    returns the same detail.
    """
    from . import ble_sniffer

    needed = "off-device BLE capture of the phone-to-node link (ble_sniff_start / _poll / _stop)"
    sniffers = ble_sniffer.list_sniffers()
    binary = ble_sniffer.sniffer_bin_or_none()
    if not sniffers:
        return Check(
            "ble-sniffer-dongle",
            "ble_sniffer",
            STATUS_MISSING,
            needed,
            detail="no nRF Sniffer dongle (Nordic VID 0x1915, PID 0x522A) found",
            fix="flash an nRF52840 Dongle with the nRF Sniffer for Bluetooth LE firmware: "
            "https://www.nordicsemi.com/Products/Development-tools/nRF-Sniffer-for-Bluetooth-LE "
            "(the dongle must run the sniffer *application*, not its bootloader)",
        )
    ports = ", ".join(str(s["port"]) for s in sniffers)
    if binary is None:
        # The dongle is the hard-to-get half and it's already here — say so, so
        # this doesn't read as "no hardware".
        return Check(
            "nrfutil-ble-sniffer",
            "ble_sniffer",
            STATUS_DEGRADED,
            needed,
            detail=f"dongle present ({ports}) but the nrfutil-ble-sniffer plugin binary "
            "is not installed",
            fix="download nrfutil from "
            "https://www.nordicsemi.com/Products/Development-tools/nRF-Util "
            "&& nrfutil install ble-sniffer",
            env_override=ble_sniffer.SNIFFER_BIN_ENV,
        )
    return Check(
        "ble-sniffer-dongle",
        "ble_sniffer",
        STATUS_OK,
        needed,
        detail=f"{len(sniffers)} dongle(s): {ports}; plugin {binary}",
        env_override=ble_sniffer.SNIFFER_BIN_ENV,
    )


def _mvgrind_check() -> Check:
    """Vanity-identity grinding (`vanity_grind_*`): needs the `mvgrind` GPU grinder
    plus an OpenCL driver. Optional — `vanity_preview`/`vanity_apply` are core, so a
    key ground on another machine can still be inspected and written without this.
    """
    from . import vanity

    needed = "grind a vanity NodeNum / app colour (vanity_grind_start / _poll / _stop)"
    path = vanity.mvgrind_bin()
    if path:
        return Check(
            "mvgrind", "vanity", STATUS_OK, needed, detail=path, env_override=vanity.MVGRIND_ENV
        )
    # Upstream probes `__has_include(<sys/random.h>)` for getrandom(2); macOS ships that
    # header but declares only getentropy(), so a stock `make` fails to compile there.
    # Fix submitted as miketweaver/mvgrind#2; docs/vanity.md carries the patch meanwhile.
    # Keep any note LAST: the whole fix string is meant to be pasted into a shell.
    build = (
        "git clone --recursive https://github.com/miketweaver/mvgrind && cd mvgrind && make "
        f"&& export {vanity.MVGRIND_ENV}=$PWD/mvgrind"
    )
    if _IS_MAC:
        build += "  # macOS: patch the getrandom(2) probe first — docs/vanity.md (mvgrind#2)"
    return Check(
        "mvgrind",
        "vanity",
        STATUS_MISSING,
        needed,
        detail="mvgrind not on PATH",
        fix=build,
        env_override=vanity.MVGRIND_ENV,
    )


# ---------------------------------------------------------------------------
# The server itself: which code it runs, and what its PATH hides
# ---------------------------------------------------------------------------
def _udisks_check() -> Check | None:
    """Linux only: may this server mount and eject a UF2 drive through udisks2?

    Normal flashing never needs it; only `nrf52_mount_uf2` and `nrf52_eject_uf2` do. A desktop
    session is allowed by udisks2's defaults; an SSH session or a systemd service needs a polkit
    rule. `pkcheck` answers for this process without prompting.
    """
    if not _IS_LINUX:
        return None
    from . import uf2_host

    needed = "nrf52_mount_uf2 / nrf52_eject_uf2 on a headless bench (optional)"
    pkcheck = _which("pkcheck")
    if _which("udisksctl") is None or pkcheck is None:
        return Check(
            "udisks",
            "observability",
            STATUS_OK,
            needed,
            detail="udisks2 not installed; mount UF2 drives by hand if the host does not",
        )
    refused = []
    for action in (uf2_host.MOUNT_ACTIONS[0], uf2_host.EJECT_ACTIONS[1]):
        try:
            res = subprocess.run(
                [pkcheck, "--action-id", action, "--process", str(os.getpid())],
                capture_output=True,
                text=True,
                timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired):
            return Check(
                "udisks", "observability", STATUS_OK, needed, detail="pkcheck did not answer"
            )
        if res.returncode != 0:
            refused.append(action)
    if not refused:
        return Check("udisks", "observability", STATUS_OK, needed, detail="mount and eject allowed")
    return Check(
        "udisks",
        "observability",
        STATUS_DEGRADED,
        needed,
        detail="polkit refuses UF2 mount/eject from this session (not the desktop seat)",
        fix=uf2_host.polkit_rule_command(uf2_host.POLKIT_ACTIONS),
    )


def _installed_version() -> str:
    from importlib import metadata

    try:
        return metadata.version("meshtastic-mcp")
    except metadata.PackageNotFoundError:
        return ""


def _install_source() -> tuple[str, bool]:
    """`(label, editable)` for this package's install, from its PEP 610 `direct_url.json`."""
    from importlib import metadata

    try:
        raw = metadata.distribution("meshtastic-mcp").read_text("direct_url.json")
    except metadata.PackageNotFoundError:
        return "unknown", False
    if not raw:
        return "PyPI", False
    try:
        info = json.loads(raw)
    except json.JSONDecodeError:
        return "unknown", False
    url = str(info.get("url", ""))
    if info.get("dir_info", {}).get("editable"):
        return f"editable {url.removeprefix('file://')}", True
    if "vcs_info" in info:
        return f"git {url}@{info['vcs_info'].get('commit_id', '')[:9]}", False
    return url or "unknown", False


def _git_head(repo: Path) -> str:
    try:
        res = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return res.stdout.strip() if res.returncode == 0 else ""


def _checkout() -> Path | None:
    ws = os.environ.get("MESHTASTIC_WORKSPACE", "").strip()
    if not ws:
        return None
    path = Path(ws).expanduser() / "meshtastic-mcp"
    return path if (path / "pyproject.toml").is_file() else None


def _reinstall_fix() -> str:
    checkout = _checkout()
    if checkout is None:
        return "uv tool upgrade meshtastic-mcp"
    return f"uv tool install --force --editable '{checkout}[ui,tasks]'"


def _answers(url: str) -> bool:
    """Whether anything accepts a TCP connection at `url`'s host and port."""
    import socket
    from urllib.parse import urlparse

    parsed = urlparse(url)
    if not parsed.hostname:
        return False
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        with socket.create_connection((parsed.hostname, port), timeout=2):
            return True
    except OSError:
        return False


def _serve_version_check() -> Check:
    """The host's running `serve`, which every bridged client uses, against this install."""
    from . import bridge

    needed = "the shared server every bridged client on this host talks to"
    restart = "systemctl --user restart meshtastic-mcp.service  # or restart `meshtastic-mcp serve`"
    try:
        info = bridge.find_local()
    except Exception as exc:
        return Check("serve", "core", STATUS_DEGRADED, needed, detail=f"cannot check: {exc}")
    if not info:
        return Check("serve", "core", STATUS_OK, needed, detail="no serve runs on this host")
    url = str(info.get("url", ""))
    where = f"{url} (pid {info.get('pid', '?')})"
    if not _answers(url):
        return Check(
            "serve",
            "core",
            STATUS_DEGRADED,
            needed,
            detail=f"serve holds the host lock but does not answer at {where}",
            fix=restart,
        )
    theirs = str(info.get("version", ""))
    ours_src = bridge.source_commit()
    if ours_src is not None:
        # An editable install: the version string is frozen at install time, the commit is not.
        started = str(info.get("commit", ""))
        now = ours_src["commit"]
        if not started:
            return Check(
                "serve",
                "core",
                STATUS_DEGRADED,
                needed,
                detail=f"serve at {where} does not record its commit; the checkout is at "
                f"{now[:9]}, so a restart is the only way to know it runs that code",
                fix=restart,
            )
        if started != now:
            return Check(
                "serve",
                "core",
                STATUS_DEGRADED,
                needed,
                detail=f"serve at {where} started at {started[:9]}; the checkout is now at "
                f"{now[:9]}",
                fix=restart,
            )
        dirty = " with local changes" if info.get("dirty") else ""
        return Check("serve", "core", STATUS_OK, needed, detail=f"{where} runs {now[:9]}{dirty}")
    ours = _installed_version()
    if theirs and ours and theirs != ours:
        return Check(
            "serve",
            "core",
            STATUS_DEGRADED,
            needed,
            detail=f"serve at {where} runs {theirs}; this install is {ours}",
            fix=f"{_reinstall_fix()} && {restart}",
        )
    return Check("serve", "core", STATUS_OK, needed, detail=f"{where} runs {theirs or 'unknown'}")


def _install_source_check() -> Check | None:
    """A git or PyPI install next to a workspace checkout of other code; None with no checkout."""
    checkout = _checkout()
    if checkout is None:
        return None
    needed = "run the code in the workspace checkout"
    label, editable = _install_source()
    if editable:
        from . import bridge

        src = bridge.source_commit()
        at = f" at {src['commit'][:9]}" if src else ""
        return Check("install-source", "core", STATUS_OK, needed, detail=f"{label}{at}")
    ours = _installed_version()
    head = _git_head(checkout)
    m = re.search(r"\+g([0-9a-f]{7,})", ours)
    if m and head.startswith(m.group(1)):
        return Check("install-source", "core", STATUS_OK, needed, detail=f"{label}, {ours}")
    return Check(
        "install-source",
        "core",
        STATUS_DEGRADED,
        needed,
        detail=f"this install is {ours or 'unknown'} from {label}; the checkout at {checkout} "
        f"is at {head[:9] or 'an unknown commit'}",
        fix=_reinstall_fix(),
    )


# Where a binary lives when a service's PATH (systemd's default has no sbin) leaves it out.
_EXTRA_BIN_DIRS: tuple[str, ...] = (
    "/usr/sbin",
    "/sbin",
    "/usr/local/sbin",
    "/opt/homebrew/bin",
    "/usr/local/bin",
)
# Check name -> the binary it looks for, for checks that are missing only when it is absent.
_PATH_BINARIES = {
    "android": "android",
    "adb": "adb",
    "xcrun": "xcrun",
    "idb_companion": "idb_companion",
    "ffmpeg": "ffmpeg",
    "uhubctl": "uhubctl",
    "gh": "gh",
    "platformio": "pio",
    "java": "java",
}


@functools.lru_cache(maxsize=1)
def _login_path_dirs() -> tuple[str, ...]:
    """The login shell's PATH, which a service started outside it does not inherit."""
    shell = os.environ.get("SHELL", "")
    if _IS_WINDOWS or not shell:
        return ()
    try:
        res = subprocess.run(
            [shell, "-lc", 'printf %s "$PATH"'],
            capture_output=True,
            text=True,
            timeout=5,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return ()
    return tuple(d for d in res.stdout.split(os.pathsep) if d)


def _off_path_location(binary: str) -> str | None:
    here = set(os.environ.get("PATH", "").split(os.pathsep))
    for d in (*_EXTRA_BIN_DIRS, *_login_path_dirs()):
        if d in here:
            continue
        candidate = Path(d) / binary
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def _apply_path_gaps(checks: list[Check]) -> None:
    """Turn `missing` into `degraded` for a binary that exists but is off this server's PATH."""
    for c in checks:
        binary = _PATH_BINARIES.get(c.name)
        if c.status != STATUS_MISSING or binary is None or _which(binary):
            continue
        found = _off_path_location(binary)
        if found is None:
            continue
        d = str(Path(found).parent)
        c.status = STATUS_DEGRADED
        c.detail = f"found at {found} but not on this server's PATH"
        c.fix = f'export PATH="$PATH:{d}"  # systemd unit: add {d} to an Environment=PATH= drop-in'


def run() -> DoctorReport:
    """Probe everything and return a structured report (never raises)."""
    caps = capabilities.detect()
    checks: list[Check] = [
        # firmware capability
        _firmware_check(),
        _pio_check(),
        _meshtasticd_build_check(),
        # android capability
        _repo_root_check(
            "android-source",
            "android",
            "build APK from source (scripts/build_android_apk.sh --source-dir)",
            config.android_root_or_none,
            "MESHTASTIC_ANDROID_ROOT",
            "https://github.com/meshtastic/Meshtastic-Android",
            "Meshtastic-Android",
        ),
        _java_check(),
        _android_sdk_check(),
        _bin_check(
            "android",
            "android",
            "Android AVD lifecycle + UI drive (the Google `android` CLI: run/layout/screen)",
            _android_cli_install(),
        ),
        _bin_check(
            "adb",
            "android",
            "Android device/emulator control (input, layout, install)",
            _pkg("brew install --cask android-platform-tools", "apt install android-tools-adb"),
        ),
        # apple capability
        _repo_root_check(
            "apple-source",
            "apple",
            "build iOS Simulator .app from source (scripts/build_apple.sh --source-dir)",
            config.apple_root_or_none,
            "MESHTASTIC_APPLE_ROOT",
            "https://github.com/meshtastic/Meshtastic-Apple",
            "Meshtastic-Apple",
        ),
        _bin_check(
            "xcrun",
            "apple",
            "iOS Simulator / macOS app lifecycle (simctl, build)",
            "xcode-select --install  # or install Xcode from the App Store",
        ),
        _bin_check(
            "idb_companion",
            "apple",
            "iOS Simulator backend for idb",
            "brew tap facebook/fb && brew trust facebook/fb "
            "&& brew install facebook/fb/idb-companion  # NOT the `companion` cask",
        ),
        _fbidb_check(),
        # observability / hardware-bench extras (optional)
        _bin_check(
            "ffmpeg",
            "observability",
            "OLED camera capture for firmware UI tests (optional)",
            _pkg("brew install ffmpeg", "apt install ffmpeg"),
            env_override="MESHTASTIC_UI_CAMERA_BACKEND",
        ),
        _uhubctl_check(),
        _ocr_check(),
        # org-knowledge skill
        _bin_check(
            "gh",
            "org-knowledge",
            "meshtastic-org-knowledge skill — repo/issue/PR/release queries via gh CLI",
            _pkg("brew install gh", "apt install gh  # or: https://cli.github.com"),
        ),
        # nightly-report (FleetSuite nightly bake → GitHub issue delivery); not in the wheel
        *([_gh_auth_check()] if importlib.util.find_spec("meshtastic_mcp.web") else []),
        # sdr capability (RF compliance oracle)
        _sdr_check(),
        # power_meter capability (ImmersionRC PA-calibration bench)
        _power_meter_check(),
        # tak capability (TAKPacketV2 wire compression for the replay sim)
        _tak_check(),
        # sdk capability (experimental Kotlin-SDK device-IO bridge)
        _sdk_cli_check(),
        # discord capability (read-only community-server source)
        _discord_check(),
        # ble_sniffer capability (off-device BLE capture of the app<->node link)
        _ble_sniffer_check(),
        # vanity capability (GPU NodeNum/colour grinding)
        _mvgrind_check(),
        # the server itself
        _serve_version_check(),
    ]
    source = _install_source_check()
    if source is not None:
        checks.append(source)
    udisks = _udisks_check()
    if udisks is not None:
        checks.append(udisks)
    _apply_path_gaps(checks)
    return DoctorReport(
        platform=f"{platform.system()} {platform.machine()} / Python {platform.python_version()}",
        capabilities=caps.summary(),
        checks=checks,
    )


def report(rep: DoctorReport | None = None) -> str:
    """Human-readable doctor output."""
    rep = rep or run()
    lines = [
        f"meshtastic-mcp doctor  —  {rep.platform}",
        f"active capabilities: {rep.capabilities}",
        "",
    ]
    icon = {STATUS_OK: "✓", STATUS_MISSING: "✗", STATUS_DEGRADED: "!"}
    by_group: dict[str, list[Check]] = {}
    for c in rep.checks:
        by_group.setdefault(c.group, []).append(c)
    for group, checks in by_group.items():
        lines.append(f"[{group}]")
        for c in checks:
            head = f"  {icon.get(c.status, '?')} {c.name:<14} {c.status}"
            if c.detail:
                head += f"  ({c.detail})"
            lines.append(head)
            if not c.ok and c.fix:
                lines.append(f"      → {c.fix}")
            if not c.ok and c.env_override:
                lines.append(f"      ↳ or set {c.env_override}")
        lines.append("")
    if rep.missing:
        lines.append(f"missing: {', '.join(c.name for c in rep.missing)}")
    if rep.degraded:
        lines.append(f"degraded: {', '.join(c.name for c in rep.degraded)}")
    if not rep.missing and not rep.degraded:
        lines.append("all probed dependencies satisfied.")
    return "\n".join(lines)
