# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Portable unit tests for the emulator AVD wrapper (no emulator/hardware needed)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from meshtastic_mcp.emulator import avd


def _cp(stdout: str, returncode: int = 0) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr="")


@pytest.fixture
def one_emulator(monkeypatch) -> None:
    """A screen read with no serial reads the one attached emulator."""
    monkeypatch.setattr(avd, "list_devices", lambda: [("emulator-5554", "device")])


def test_tcp_dut_address_uses_host_alias() -> None:
    assert avd.tcp_dut_address(4403) == "10.0.2.2:4403"
    assert avd.tcp_dut_address(4404) == "10.0.2.2:4404"
    assert avd.EMULATOR_HOST_ALIAS == "10.0.2.2"


def test_first_emulator_serial_parses_adb_devices(monkeypatch) -> None:
    out = "List of devices attached\nemulator-5554\tdevice\n127.0.0.1:6555\tdevice\n"
    monkeypatch.setattr(avd, "adb", lambda *a, **k: _cp(out))
    assert avd.first_emulator_serial() == "emulator-5554"


def test_first_emulator_serial_none_when_no_emulator(monkeypatch) -> None:
    monkeypatch.setattr(avd, "adb", lambda *a, **k: _cp("List of devices attached\n"))
    assert avd.first_emulator_serial() is None


def test_is_app_installed(monkeypatch) -> None:
    pkgs = "package:com.android.shell\npackage:com.geeksville.mesh\n"
    monkeypatch.setattr(avd, "adb", lambda *a, **k: _cp(pkgs))
    assert avd.is_app_installed("com.geeksville.mesh") is True
    assert avd.is_app_installed("com.example.absent") is False


def test_every_android_cli_call_opts_out_of_its_metrics(monkeypatch) -> None:
    runs = []
    monkeypatch.setattr(avd, "_android_bin", lambda: "android")
    monkeypatch.setattr(avd, "_run", lambda cmd, **k: runs.append(cmd) or _cp(""))
    avd.android("layout", "--device=s1")
    assert runs == [["android", "--no-metrics", "layout", "--device=s1"]]


@pytest.mark.usefixtures("one_emulator")
def test_ui_dump_parses_json(monkeypatch) -> None:
    monkeypatch.setattr(
        avd,
        "android",
        lambda *a, **k: _cp('[{"text": "Nodes 2/2", "center": "[100,200]"}]'),
    )
    els = avd.ui_dump()
    assert els[0]["text"] == "Nodes 2/2"


_DIALOG_DUMP = (Path(__file__).parent / "data" / "android_layout_connect_dialog.json").read_text()


@pytest.mark.usefixtures("one_emulator")
def test_ui_dump_flattens_windows_with_the_dialog_reachable(monkeypatch) -> None:
    """`android layout` nests elements under windows; a dialog's buttons sit in children."""
    monkeypatch.setattr(avd, "android", lambda *a, **k: _cp(_DIALOG_DUMP))
    els = avd.ui_dump()
    connect = next(el for el in els if el.get("text") == "Connect")
    assert connect["center"] == [754, 1431]
    assert connect["bounds"] == [686, 1405, 823, 1458]
    assert connect["window"] == "APPLICATION"
    assert "children" not in connect
    button = next(el for el in els if el.get("center") == [754, 1432])
    assert button["interactions"] == ["clickable", "focusable"]
    clock = next(el for el in els if el.get("resource_id") == "com.android.systemui:id/clock")
    assert clock["content_desc"]


@pytest.mark.usefixtures("one_emulator")
def test_ui_dump_lists_the_top_window_first(monkeypatch) -> None:
    dump = (
        '[{"type": "APPLICATION", "layer": 0, "content": [{"text": "OK", "center": "[1,1]"}]},'
        ' {"type": "DIALOG", "layer": 2, "content": [{"text": "OK", "center": "[9,9]"}]}]'
    )
    monkeypatch.setattr(avd, "android", lambda *a, **k: _cp(dump))
    assert avd._find_center(lambda el: el.get("text") == "OK") == (9, 9)


def test_a_phone_is_read_through_the_cli_while_its_helper_blocks_uiautomator(monkeypatch) -> None:
    # A Pixel 4a printed "Killed" for `uiautomator dump` while the CLI's input helper was running.
    monkeypatch.setattr(avd.u2, "available", lambda: False)
    monkeypatch.setattr(avd, "adb", lambda *a, **k: _cp("Killed \n"))
    layout_calls = []
    monkeypatch.setattr(avd, "android", lambda *a, **k: layout_calls.append(a) or _cp(_DIALOG_DUMP))
    els = avd.ui_dump(serial="11151JEC202246")
    assert any(el.get("text") == "Connect" for el in els)
    assert layout_calls[0] == ("layout", "--device", "11151JEC202246")


def test_a_read_with_no_serial_reads_the_emulator_and_never_a_phone_beside_it(monkeypatch) -> None:
    # Without --device the CLI picks a device itself, which can be a phone another session drives.
    monkeypatch.setattr(avd.u2, "available", lambda: False)
    monkeypatch.setattr(
        avd, "list_devices", lambda: [("11151JEC202246", "device"), ("emulator-5554", "device")]
    )
    calls = _android_calls(monkeypatch, _DIALOG_DUMP)
    avd.ui_dump()
    assert calls[0] == ("layout", "--device", "emulator-5554")


@pytest.mark.usefixtures("one_emulator")
def test_ui_dump_retries_without_the_idle_wait(monkeypatch) -> None:
    calls: list[tuple[str, ...]] = []

    def fake(*args: str, **_: object) -> subprocess.CompletedProcess:
        calls.append(args)
        if "--no-idle" not in args:
            raise avd.EmulatorError("command timed out")
        return _cp(_DIALOG_DUMP)

    monkeypatch.setattr(avd, "android", fake)
    assert avd.find_text("Connect to this device?")
    assert calls[-1][-1] == "--no-idle"


# The shape `android layout --full` gave on a Pixel 4a for a list-detail pair: each
# destination's tag sits on a plain View with no interactions, under the app window.
_SCREENS_FULL = """[
 {"type": "SYSTEM", "layer": 1, "content": [
   {"class": "android.widget.TextView", "resource-id": "com.android.systemui:id/clock"}]},
 {"type": "APPLICATION", "layer": 0, "content": [
   {"class": "android.widget.FrameLayout", "resource-id": "android:id/content", "children": [
     {"class": "android.view.View", "resource-id": "screen:NodesRoute.Nodes", "children": [
       {"class": "android.widget.TextView", "text": "Base Camp"}]},
     {"class": "android.view.View", "resource-id": "screen:NodesRoute.NodeDetail"}]}]}]"""


def test_current_screens_reads_the_full_tree_and_names_each_route(monkeypatch) -> None:
    # Plain `android layout` leaves out the non-interactive node the tag is on.
    calls = _android_calls(monkeypatch, _SCREENS_FULL)
    assert avd.current_screens(serial="s1") == ["NodesRoute.Nodes", "NodesRoute.NodeDetail"]
    assert "--full" in calls[0]


def test_current_screens_refuses_a_read_with_no_app_window(monkeypatch) -> None:
    # A Pixel 4a frozen by a LeakCanary heap dump read as its two system windows only.
    system_only = _SCREENS_FULL.split(',\n {"type": "APPLICATION"')[0] + "]"
    _android_calls(monkeypatch, system_only)
    with pytest.raises(avd.EmulatorError, match="no app window"):
        avd.current_screens(serial="s1")


@pytest.mark.usefixtures("one_emulator")
def test_an_empty_layout_read_is_read_again(monkeypatch) -> None:
    outputs = ["", _DIALOG_DUMP]
    monkeypatch.setattr(avd, "android", lambda *a, **k: _cp(outputs.pop(0)))
    assert avd.find_text("Connect to this device?")
    assert outputs == []


@pytest.mark.usefixtures("one_emulator")
def test_tap_text_taps_a_dialog_button(monkeypatch) -> None:
    monkeypatch.setattr(avd, "android", lambda *a, **k: _cp(_DIALOG_DUMP))
    taps: list[tuple[int, int]] = []
    monkeypatch.setattr(avd, "tap", lambda x, y, serial=None: taps.append((x, y)))
    monkeypatch.setattr(avd.u2, "available", lambda: False)
    assert avd.tap_text("Connect", timeout=1.0)
    assert taps == [(754, 1431)]


@pytest.mark.usefixtures("one_emulator")
def test_find_text(monkeypatch) -> None:
    monkeypatch.setattr(avd, "android", lambda *a, **k: _cp('[{"text": "E2E-123"}]'))
    assert avd.find_text("E2E-123") is True
    assert avd.find_text("nope") is False


# ---------------------------------------------------------------------------
# Fresh-install launch (meshtastic/Meshtastic-Android#6044, skip_onboarding)
# ---------------------------------------------------------------------------
def test_grant_runtime_permissions_grants_full_set(monkeypatch) -> None:
    calls = []
    monkeypatch.setattr(
        avd, "resolve_package", lambda serial=None: "com.geeksville.mesh.fdroid.debug"
    )
    monkeypatch.setattr(avd, "adb", lambda *a, **k: calls.append(a) or _cp(""))
    avd.grant_runtime_permissions()
    granted = [a[-1] for a in calls]
    assert granted == list(avd.ONBOARDING_PERMISSIONS)
    assert all(a[0:3] == ("shell", "pm", "grant") for a in calls)
    # package is the 4th token: pm grant <pkg> <perm>
    assert all(a[3] == "com.geeksville.mesh.fdroid.debug" for a in calls)


def test_grant_runtime_permissions_noop_when_no_package(monkeypatch) -> None:
    calls = []
    monkeypatch.setattr(avd, "resolve_package", lambda serial=None: None)
    monkeypatch.setattr(avd, "adb", lambda *a, **k: calls.append(a) or _cp(""))
    avd.grant_runtime_permissions()
    assert calls == []  # nothing to grant against


def test_launch_app_with_skip_onboarding_adds_extra(monkeypatch) -> None:
    calls = []
    monkeypatch.setattr(
        avd, "resolve_package", lambda serial=None: "com.geeksville.mesh.fdroid.debug"
    )
    monkeypatch.setattr(avd, "adb", lambda *a, **k: calls.append(a) or _cp(""))
    avd.launch_app(skip_onboarding=True)
    # The app honors the extra only through its debug automation alias.
    assert len(calls) == 1
    args = calls[0]
    assert args[0:4] == ("shell", "am", "start", "-n")
    assert args[4] == f"com.geeksville.mesh.fdroid.debug/{avd.AUTOMATION_LAUNCHER}"
    assert args[-2:] == (avd.EXTRA_SKIP_ONBOARDING, "true")


def test_launch_app_falls_back_to_main_activity_without_the_alias(monkeypatch) -> None:
    calls = []
    missing = "Error type 3\nError: Activity class {x/y} does not exist."
    monkeypatch.setattr(avd, "resolve_package", lambda serial=None: "com.geeksville.mesh")
    monkeypatch.setattr(
        avd, "adb", lambda *a, **k: calls.append(a) or _cp(missing if len(calls) == 1 else "")
    )
    assert avd.launch_app(skip_onboarding=True) == avd.MAIN_ACTIVITY
    assert len(calls) == 2
    assert calls[1][4] == f"com.geeksville.mesh/{avd.MAIN_ACTIVITY}"
    assert calls[1][-2:] == (avd.EXTRA_SKIP_ONBOARDING, "true")


def test_launch_app_raises_when_am_start_reports_an_error_with_exit_0(monkeypatch) -> None:
    # `am start` exits 0 on a failed launch; its output says "Error" (seen on a Pixel 4a).
    missing = "Error type 3\nError: Activity class {x/y} does not exist."
    monkeypatch.setattr(avd, "adb", lambda *a, **k: _cp(missing))
    with pytest.raises(avd.EmulatorError, match="does not exist"):
        avd.launch_app("com.geeksville.mesh", skip_onboarding=True)


def test_launch_app_without_skip_omits_extra(monkeypatch) -> None:
    calls = []
    monkeypatch.setattr(
        avd, "resolve_package", lambda serial=None: "com.geeksville.mesh.fdroid.debug"
    )
    monkeypatch.setattr(avd, "adb", lambda *a, **k: calls.append(a) or _cp(""))
    avd.launch_app()
    assert avd.EXTRA_SKIP_ONBOARDING not in calls[0]


def test_type_text_adb_fallback_encodes_spaces(monkeypatch) -> None:
    # Without the [android-fast] extra, type_text uses `adb input text`, which
    # needs spaces as %s. The encoding must happen HERE (not before the u2 fast
    # path, which pastes verbatim and would otherwise send a literal "%s").
    monkeypatch.setattr(avd.u2, "available", lambda: False)
    calls = []
    monkeypatch.setattr(avd, "adb", lambda *a, **k: calls.append(a) or _cp(""))
    avd.type_text("hello world", serial="emulator-5554")
    assert calls == [("shell", "input", "text", "hello%sworld")]


def test_type_text_raises_on_fast_path_failure_no_adb_replay(monkeypatch) -> None:
    # A uiautomator2 failure mid-type may have already inserted the text; the adb
    # path must NOT run (double-insert). Reset + raise instead of falling back.
    monkeypatch.setattr(avd.u2, "available", lambda: True)

    def _boom(text, serial=None):
        raise RuntimeError("u2 lost response")

    monkeypatch.setattr(avd.u2, "send_keys", _boom)
    reset_calls, adb_calls = [], []
    monkeypatch.setattr(avd.u2, "reset", lambda serial=None: reset_calls.append(serial))
    monkeypatch.setattr(avd, "adb", lambda *a, **k: adb_calls.append(a) or _cp(""))
    with pytest.raises(avd.EmulatorError, match="not retried on adb"):
        avd.type_text("secret", serial="emulator-5554")
    assert reset_calls == ["emulator-5554"]
    assert adb_calls == []  # never replayed


def test_launch_app_raises_when_no_package(monkeypatch) -> None:
    monkeypatch.setattr(avd, "resolve_package", lambda serial=None: None)
    with pytest.raises(avd.EmulatorError):
        avd.launch_app()


def test_prepare_fresh_install_grants_then_launches(monkeypatch) -> None:
    order = []
    monkeypatch.setattr(
        avd, "grant_runtime_permissions", lambda pkg=None, serial=None: order.append("grant")
    )
    monkeypatch.setattr(
        avd,
        "launch_app",
        lambda pkg=None, serial=None, skip_onboarding=False, **k: order.append(
            ("launch", skip_onboarding)
        ),
    )
    avd.prepare_fresh_install()
    assert order == ["grant", ("launch", True)]  # permissions first, then skip-onboarding launch


# ---------------------------------------------------------------------------
# Deep links (meshtastic/Meshtastic-Android#6036, connect-by-address)
# ---------------------------------------------------------------------------
FDROID = "com.geeksville.mesh.fdroid.debug"
GOOGLE = "com.geeksville.mesh.google.debug"


def _fake_dumpsys(monkeypatch, installed: dict[str, str]) -> None:
    """Mock adb(): `pm list packages` and `dumpsys package` with realistic output."""

    def fake_adb(*args, **kw):
        if args[:3] == ("shell", "pm", "list"):
            out = "".join(f"package:{p}\n" for p in installed)
        elif args[:3] == ("shell", "dumpsys", "package"):
            out = (
                f"Packages:\n  Package [{args[3]}] (abc):\n"
                "    firstInstallTime=2026-11-01 08:00:00\n"
                f"{installed[args[3]]}\n    installerPackageName=null\n"
            )
        else:
            raise AssertionError(args)
        return subprocess.CompletedProcess(args, 0, stdout=out, stderr="")

    monkeypatch.setattr(avd, "adb", fake_adb)
    monkeypatch.delenv("MESHTASTIC_MCP_ANDROID_PACKAGE", raising=False)


def test_resolve_package_prefers_newest_update(monkeypatch) -> None:
    _fake_dumpsys(
        monkeypatch,
        {
            FDROID: "    lastUpdateTime=2026-12-01 09:00:00",
            GOOGLE: "    lastUpdateTime=2026-12-03 12:34:56",
        },
    )
    assert avd.resolve_package() == GOOGLE


def test_resolve_package_finds_the_default_source_build(monkeypatch) -> None:
    foss = "com.geeksville.mesh.foss.debug"
    _fake_dumpsys(monkeypatch, {foss: "    lastUpdateTime=2026-12-01 09:00:00"})
    assert avd.resolve_package() == foss


def test_resolve_package_env_override_wins(monkeypatch) -> None:
    _fake_dumpsys(
        monkeypatch,
        {
            FDROID: "    lastUpdateTime=2026-12-03 12:34:56",
            GOOGLE: "    lastUpdateTime=2026-12-01 09:00:00",
        },
    )
    monkeypatch.setenv("MESHTASTIC_MCP_ANDROID_PACKAGE", GOOGLE)
    assert avd.resolve_package() == GOOGLE


def test_resolve_package_unparsable_dumpsys_keeps_known_order(monkeypatch) -> None:
    _fake_dumpsys(
        monkeypatch,
        {FDROID: "    lastUpdateTime=garbage", GOOGLE: "    lastUpdateTime=2026-12-03 12:34:56"},
    )
    assert avd.resolve_package() == FDROID


def test_resolve_package_none_when_nothing_installed(monkeypatch) -> None:
    monkeypatch.setattr(avd, "is_app_installed", lambda pkg, serial=None: False)
    assert avd.resolve_package() is None


def test_deeplink_fires_am_start_with_resolved_package(monkeypatch) -> None:
    calls = []
    monkeypatch.setattr(
        avd, "resolve_package", lambda serial=None: "com.geeksville.mesh.fdroid.debug"
    )
    monkeypatch.setattr(avd, "adb", lambda *a, **k: calls.append(a) or _cp(""))
    avd.deeplink("connections?address=t192.168.1.1:4403")
    assert len(calls) == 1
    args = calls[0]
    assert args[0:4] == ("shell", "am", "start", "-a")
    assert "android.intent.action.VIEW" in args
    assert "'meshtastic://meshtastic/connections?address=t192.168.1.1:4403'" in args
    assert args[-1] == "com.geeksville.mesh.fdroid.debug"  # explicit package targets the intent


def test_deeplink_quotes_the_uri_for_the_device_shell(monkeypatch) -> None:
    # adb shell joins its arguments and the device shell parses them again, so an unquoted `&`
    # backgrounds `am start` and drops the rest of the URI.
    calls = []
    monkeypatch.setattr(avd, "adb", lambda *a, **k: calls.append(a) or _cp("Starting: Intent"))
    avd.deeplink("nodes?a=1&b=2", package="p")
    assert "'meshtastic://meshtastic/nodes?a=1&b=2'" in calls[0]


def test_deeplink_raises_when_am_start_reports_an_error(monkeypatch) -> None:
    monkeypatch.setattr(
        avd, "adb", lambda *a, **k: _cp("Error: Activity not started, unable to resolve Intent")
    )
    with pytest.raises(avd.EmulatorError, match="unable to resolve"):
        avd.deeplink("nodes", package="p")


def test_connect_app_via_deeplink_builds_correct_uri(monkeypatch) -> None:
    seen = {}
    monkeypatch.setattr(
        avd, "deeplink", lambda path, serial=None, package=None: seen.update(path=path)
    )
    avd.connect_app_via_deeplink("t192.0.2.68:4403")
    assert seen["path"] == "connections?address=t192.0.2.68:4403"


def test_disconnect_app_via_deeplink_uses_sentinel(monkeypatch) -> None:
    seen = {}
    monkeypatch.setattr(
        avd, "deeplink", lambda path, serial=None, package=None: seen.update(path=path)
    )
    avd.disconnect_app_via_deeplink()
    assert seen["path"] == f"connections?address={avd.NO_DEVICE_SELECTED}"
    assert avd.NO_DEVICE_SELECTED == "n"


def test_connect_app_to_tcp_deeplink_fast_path_confirms(monkeypatch) -> None:
    # "Not connected" is present for the first 2 polls, then clears -> success
    # without ever falling through to the legacy UI-tap flow. No trust dialog appears.
    calls = {"deeplink": 0, "tap": 0, "polls": 0}

    def _find_text(token, serial=None):
        if token == "Connect to this device?":
            return False
        calls["polls"] += 1
        return calls["polls"] <= 2

    monkeypatch.setattr(
        avd,
        "connect_app_via_deeplink",
        lambda addr, serial=None: calls.__setitem__("deeplink", calls["deeplink"] + 1),
    )
    monkeypatch.setattr(avd, "find_text", _find_text)
    monkeypatch.setattr(
        avd, "_tap_text", lambda *a, **k: calls.__setitem__("tap", calls["tap"] + 1) or True
    )
    monkeypatch.setattr(avd.time, "sleep", lambda s: None)  # don't actually wait in a unit test

    ok = avd.connect_app_to_tcp(host="192.0.2.68", port=4403, confirm_timeout_s=5.0)
    assert ok is True
    assert calls["deeplink"] == 1
    assert calls["tap"] == 0  # never fell through to the UI-tap fallback


def test_connect_app_to_tcp_accepts_the_trust_dialog(monkeypatch) -> None:
    # Builds after 2.8.1 guard link-initiated connects with a trust dialog; the fast
    # path taps its exact-match "Connect" button and the connection then completes.
    calls = {"taps": []}
    state = {"dialog": True, "connected": False}

    def _find_text(token, serial=None):
        if token == "Connect to this device?":
            return state["dialog"]
        return not state["connected"]  # "Not connected" until the dialog is accepted

    def _tap_text(text, serial=None, **kwargs):
        calls["taps"].append(text)
        if text == "Connect":
            state["dialog"] = False
            state["connected"] = True
        return True

    monkeypatch.setattr(avd, "connect_app_via_deeplink", lambda addr, serial=None: None)
    monkeypatch.setattr(avd, "find_text", _find_text)
    monkeypatch.setattr(avd, "_tap_text", _tap_text)
    monkeypatch.setattr(avd.time, "sleep", lambda s: None)

    ok = avd.connect_app_to_tcp(host="192.0.2.68", port=4403, confirm_timeout_s=5.0)
    assert ok is True
    assert calls["taps"] == ["Connect"]  # the dialog tap, and nothing else


def test_connect_app_to_tcp_never_succeeds_while_the_trust_dialog_blocks(monkeypatch) -> None:
    # While the dialog is up, the UI dump contains only dialog nodes, so "Not connected"
    # is absent — that absence must not read as success when the accept tap keeps failing.
    def _find_text(token, serial=None):
        return token == "Connect to this device?"  # dialog forever; nothing else visible

    monkeypatch.setattr(avd, "connect_app_via_deeplink", lambda addr, serial=None: None)
    monkeypatch.setattr(avd, "find_text", _find_text)
    monkeypatch.setattr(avd, "_tap_text", lambda *a, **k: False)  # taps never land
    monkeypatch.setattr(avd, "_find_center", lambda *a, **k: None)
    monkeypatch.setattr(avd.time, "sleep", lambda s: None)

    ok = avd.connect_app_to_tcp(host="192.0.2.68", port=4403, confirm_timeout_s=1.0)
    assert ok is False  # timed out into the fallback, which also failed — never a false success


def test_connect_app_to_tcp_falls_back_to_ui_taps_when_deeplink_never_confirms(monkeypatch) -> None:
    # "Not connected" never clears within the confirm window -> falls through to
    # the legacy UI-tap flow (covers app builds predating the deep link).
    monkeypatch.setattr(avd, "connect_app_via_deeplink", lambda addr, serial=None: None)
    monkeypatch.setattr(avd, "find_text", lambda token, serial=None: True)  # always "Not connected"
    monkeypatch.setattr(avd, "_tap_text", lambda *a, **k: False)  # "Skip" not found -> loop exits
    monkeypatch.setattr(
        avd, "_find_center", lambda *a, **k: None
    )  # "Add device manually" not found
    monkeypatch.setattr(avd.time, "sleep", lambda s: None)

    ok = avd.connect_app_to_tcp(host="192.0.2.68", port=4403, confirm_timeout_s=0.01)
    assert ok is False  # UI-tap flow ran but "Add device manually" was never found


def test_parse_uiautomator_xml_includes_bounds_and_label() -> None:
    xml = (
        '<?xml version="1.0"?><hierarchy>'
        '<node text="A" bounds="[10,20][110,220]">'
        '<node text="B" bounds="[10,20][60,70]" clickable="true"/>'
        "</node>"
        "</hierarchy>"
    )
    els = avd._parse_uiautomator_xml(xml)
    assert els[0]["text"] == "A"
    assert els[0]["bounds"] == [10, 20, 110, 220]
    assert els[0]["label"] == 1
    assert els[1]["text"] == "B"
    assert els[1]["bounds"] == [10, 20, 60, 70]
    assert els[1]["label"] == 2


def test_parse_uiautomator_xml_skips_label_without_bounds() -> None:
    xml = '<?xml version="1.0"?><hierarchy><node text="no-bounds"/></hierarchy>'
    els = avd._parse_uiautomator_xml(xml)
    assert "bounds" not in els[0]
    assert "label" not in els[0]


def test_annotate_screenshot_draws_boxes(tmp_path) -> None:
    pytest.importorskip("PIL")  # Pillow is the [ui] extra; skip when absent
    from PIL import Image

    png_path = tmp_path / "shot.png"
    Image.new("RGB", (200, 200), color="white").save(png_path)
    elements = [
        {"text": "Send", "bounds": [10, 10, 60, 40], "label": 1},
        {"text": "no-bounds-no-label"},
    ]
    avd.annotate_screenshot(png_path, elements)
    img = Image.open(png_path)
    # The box outline was drawn in red along the top edge of element 1's bounds.
    assert img.getpixel((10, 10))[0] > 200  # red channel high at the box corner
    assert img.getpixel((10, 10))[1] < 100  # green channel low (not white anymore)


@pytest.fixture(autouse=True)
def _clear_last_annotated():
    # _LAST_ANNOTATED is process-global cache state (keyed by serial); tests
    # in this module set arbitrary serials, but clear before each test so a
    # leftover key from one test can never leak into another's assertions.
    avd._LAST_ANNOTATED.clear()
    yield
    avd._LAST_ANNOTATED.clear()


def test_resolve_label_physical_uses_cached_elements(monkeypatch) -> None:
    avd._LAST_ANNOTATED["phys-serial"] = {
        "screenshot": "/tmp/whatever.png",
        "elements": [{"text": "Send", "bounds": [10, 10, 60, 40], "label": 1}],
    }
    assert avd.resolve_label(1, serial="phys-serial") == (35, 25)


def test_resolve_label_physical_missing_label_raises() -> None:
    avd._LAST_ANNOTATED["phys-serial"] = {
        "screenshot": "/tmp/whatever.png",
        "elements": [{"text": "Send", "bounds": [10, 10, 60, 40], "label": 1}],
    }
    with pytest.raises(avd.EmulatorError, match="not found"):
        avd.resolve_label(99, serial="phys-serial")


def test_resolve_label_no_screenshot_yet_raises() -> None:
    with pytest.raises(avd.EmulatorError, match="no annotated screenshot"):
        avd.resolve_label(1, serial="never-captured")


def _png_bytes() -> bytes:
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (200, 200), color="white").save(buf, format="PNG")
    return buf.getvalue()


def test_screenshot_plain_capture_invalidates_stale_annotation_cache(monkeypatch, tmp_path) -> None:
    pytest.importorskip("PIL")  # Pillow is the [ui] extra; skip when absent
    # Regression: a plain (annotate=False) capture at the same path/serial must
    # invalidate any cached annotation, or resolve_label keeps resolving against
    # stale/wrong content after the on-disk file is no longer annotated.
    serial = "R5CT80ABCDE"  # physical (non-emulator) serial
    png_bytes = _png_bytes()

    def fake_run(cmd, *, stdout, stderr, timeout):
        stdout.write(png_bytes)
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(avd, "_adb_bin", lambda: "adb")
    monkeypatch.setattr(avd.subprocess, "run", fake_run)
    monkeypatch.setattr(
        avd,
        "ui_dump",
        lambda serial=None: [
            {
                "text": "Send",
                "bounds": [10, 10, 60, 40],
                "label": 1,
                "interactions": ["clickable"],
            }
        ],
    )

    out_path = tmp_path / "shot.png"

    avd.screenshot(out_path, serial=serial, annotate=True)
    assert avd.resolve_label(1, serial=serial) == (35, 25)

    # A subsequent plain capture at the same serial must clear the cache.
    avd.screenshot(out_path, serial=serial, annotate=False)
    with pytest.raises(avd.EmulatorError, match="no annotated screenshot"):
        avd.resolve_label(1, serial=serial)


def test_resolve_label_emulator_shells_out_to_android_resolve(monkeypatch) -> None:
    avd._LAST_ANNOTATED["emulator-5554"] = {
        "screenshot": "/tmp/ui.png",
        "elements": None,
    }
    calls = []

    def fake_android(*args, **kwargs):
        calls.append(args)
        return _cp("input tap 500 1000")

    monkeypatch.setattr(avd, "android", fake_android)
    coords = avd.resolve_label(5, serial="emulator-5554")
    assert coords == (500, 1000)
    assert calls[0] == (
        "screen",
        "resolve",
        "--screenshot",
        "/tmp/ui.png",
        "--string",
        "#5",
    )


def test_read_logcat_grep_is_a_case_insensitive_regex(monkeypatch) -> None:
    out = "D/MNGATT  ( 1): sent 9 chunk(s)\nI/Other   ( 1): noise\nW/Router  ( 1): ack for 0x6e05ec6f\n"
    monkeypatch.setattr(avd, "adb", lambda *a, **k: _cp(out))
    assert avd.read_logcat(grep="mngatt|6e05ec6f").splitlines() == [
        "D/MNGATT  ( 1): sent 9 chunk(s)",
        "W/Router  ( 1): ack for 0x6e05ec6f",
    ]
    assert avd.read_logcat(grep=r"chunk\(s\)$") == "D/MNGATT  ( 1): sent 9 chunk(s)"
    assert avd.read_logcat() == out


def test_read_logcat_rejects_an_invalid_regex(monkeypatch) -> None:
    monkeypatch.setattr(avd, "adb", lambda *a, **k: _cp("I/x ( 1): y\n"))
    with pytest.raises(ValueError, match="invalid grep regex"):
        avd.read_logcat(grep="(")


# `android input` results below are the Android CLI 1.1.16919734's own stdout, captured on a
# Pixel 4a; the first call after the CLI installs its on-device helper prints a line before it.
_TAP_OK = """Installing layout instrumentation server...
{
  "results": [
    {
      "action": "tap",
      "status": "success",
      "target": {
        "class": "android.view.View",
        "content-desc": "Settings",
        "bounds": "[728,2131][794,2197]",
        "center": "[761,2164]"
      }
    }
  ]
}
"""
_TAP_AMBIGUOUS = """{ "results": [ { "action": "tap", "status": "multiple_matches",
 "error": "Multiple elements match the selector", "matches": [
 { "class": "android.view.View", "content-desc": "Search settings",
   "bounds": "[44,356][1036,510]", "center": "[540,433]" },
 { "class": "android.view.View", "content-desc": "Settings",
   "bounds": "[728,2131][794,2197]", "center": "[761,2164]" } ] } ] }"""
_SCROLLED_TO_END = """{ "results": [ { "action": "scroll", "status": "scrolled_to_end",
 "error": "Could not find specified element", "container": {
 "class": "android.widget.ScrollView", "interactions": [ "SCROLLABLE" ],
 "bounds": "[0,0][1080,2054]", "center": "[540,1027]" } } ] }"""
_SCROLL_OK = """{ "results": [ { "action": "scroll", "status": "success", "target": {
 "class": "android.widget.TextView", "text": "About",
 "bounds": "[179,1820][298,1883]", "center": "[238,1851]" } } ] }"""


def _android_calls(monkeypatch, *outputs: str, returncode: int = 0) -> list[tuple[str, ...]]:
    calls: list[tuple[str, ...]] = []
    queue = list(outputs)

    def fake(*args: str, **kwargs) -> subprocess.CompletedProcess:
        calls.append(args)
        return _cp(queue.pop(0), returncode=returncode)

    monkeypatch.setattr(avd, "android", fake)
    return calls


def test_selector_input_targets_the_emulator_and_never_lets_the_cli_pick(monkeypatch) -> None:
    # Without --device the CLI picks a device itself, which can be a phone another session drives.
    devices = [("11151JEC202246", "device")]
    monkeypatch.setattr(avd, "list_devices", lambda: devices)
    calls = _android_calls(monkeypatch, _TAP_OK)
    with pytest.raises(avd.EmulatorError, match="pass the adb serial"):
        avd.tap_selector("desc=Settings")
    assert calls == []
    devices.append(("emulator-5554", "device"))
    avd.tap_selector("desc=Settings")
    assert calls[0][:3] == ("input", "--device=emulator-5554", "tap")


def test_with_two_emulators_and_no_serial_nothing_is_driven(monkeypatch) -> None:
    monkeypatch.setattr(
        avd, "list_devices", lambda: [("emulator-5554", "device"), ("emulator-5556", "device")]
    )
    calls = _android_calls(monkeypatch, _TAP_OK)
    with pytest.raises(avd.EmulatorError, match="2 emulators"):
        avd.tap_selector("desc=Settings")
    assert calls == []


def test_running_emulators_names_each_by_its_avd(monkeypatch) -> None:
    monkeypatch.setattr(
        avd, "list_devices", lambda: [("emulator-5554", "device"), ("11151JEC202246", "device")]
    )
    asked = []
    monkeypatch.setattr(
        avd, "adb", lambda *a, serial=None, **k: asked.append(serial) or _cp("medium_phone\nOK\n")
    )
    assert avd.running_emulators() == {"emulator-5554": "medium_phone"}
    assert asked == ["emulator-5554"]


def test_tap_selector_reads_the_result_after_the_helper_install_line(monkeypatch) -> None:
    _android_calls(monkeypatch, _TAP_OK)
    target = avd.tap_selector("desc=Settings", serial="11151JEC202246")
    assert target["content-desc"] == "Settings"
    assert target["center"] == "[761,2164]"


def test_an_ambiguous_selector_raises_with_the_matches(monkeypatch) -> None:
    _android_calls(monkeypatch, _TAP_AMBIGUOUS, returncode=1)
    with pytest.raises(avd.EmulatorError, match="more than one element") as err:
        avd.tap_selector("desc=settings", serial="s1")
    assert "'Search settings'" in str(err.value)
    assert "match='first'" in str(err.value)


def test_type_into_passes_the_text_verbatim_ahead_of_the_selector(monkeypatch) -> None:
    # `--` ends the options, so text such as "-90" is typed instead of read as a flag.
    ok = _TAP_OK.replace('"tap"', '"text"')
    calls = _android_calls(monkeypatch, ok)
    avd.type_into("-90", "class=android.widget.EditText", serial="s1", submit=True)
    assert calls[0][-3:] == ("--", "-90", "class=android.widget.EditText")
    assert "--submit" in calls[0][3:-3]


def test_scroll_asks_again_when_the_cli_reports_the_end_too_early(monkeypatch) -> None:
    # The CLI checks for `until` before its last scroll settles: seen on a Pixel 4a, where a
    # second call found About without scrolling.
    calls = _android_calls(monkeypatch, _SCROLLED_TO_END, _SCROLL_OK)
    out = avd.scroll("scrollable=true", until="text=About", serial="s1")
    assert out["found"]["text"] == "About"
    assert len(calls) == 2


def test_scroll_fails_when_the_target_never_appears(monkeypatch) -> None:
    calls = _android_calls(monkeypatch, _SCROLLED_TO_END, _SCROLLED_TO_END, _SCROLLED_TO_END)
    with pytest.raises(avd.EmulatorError, match="never appeared"):
        avd.scroll("scrollable=true", until="text=Nope", serial="s1")
    assert len(calls) == 3


def test_a_plain_scroll_at_the_end_reports_it_instead_of_failing(monkeypatch) -> None:
    calls = _android_calls(monkeypatch, _SCROLLED_TO_END)
    assert avd.scroll("scrollable=true", serial="s1") == {"at_end": True}
    assert len(calls) == 1


def test_an_older_cli_without_json_output_is_named(monkeypatch) -> None:
    _android_calls(monkeypatch, "Tapped element: [ ... ]")
    with pytest.raises(avd.EmulatorError, match="android update"):
        avd.tap_selector("text=Save", serial="s1")


@pytest.mark.parametrize(
    ("platform", "env", "headless"),
    [
        ("linux", {}, True),
        ("linux", {"DISPLAY": ":0"}, False),
        ("linux", {"WAYLAND_DISPLAY": "wayland-0"}, False),
        ("darwin", {}, False),
    ],
)
def test_start_goes_headless_only_on_a_linux_host_without_a_display(
    monkeypatch, platform, env, headless
) -> None:
    # A windowed `android emulator start` fails on Linux with no display (Qt xcb plugin).
    monkeypatch.setattr(avd.sys, "platform", platform)
    for var in ("DISPLAY", "WAYLAND_DISPLAY"):
        monkeypatch.delenv(var, raising=False)
    for var, value in env.items():
        monkeypatch.setenv(var, value)
    calls = _android_calls(monkeypatch, "")
    avd.start("medium_phone")
    assert ("--headless" in calls[0]) is headless
    assert calls[0][-1] == "medium_phone"


def test_launch_sends_both_skips_and_the_connect_link_through_the_alias(monkeypatch) -> None:
    # MainActivity ignores both extras; only AutomationLauncher (debug manifest) honors them, and
    # without skip_connect_confirm a never-seen address stops on "Connect to this device?".
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(avd, "adb", lambda *a, **k: calls.append(a) or _cp("Starting: Intent"))
    assert (
        avd.launch_app(
            "com.geeksville.mesh.fdroid.debug",
            serial="s1",
            skip_onboarding=True,
            skip_connect_confirm=True,
            address="t10.0.2.2:4403",
        )
        == avd.AUTOMATION_LAUNCHER
    )
    assert len(calls) == 1
    cmd = calls[0]
    assert cmd[:5] == (
        "shell",
        "am",
        "start",
        "-n",
        "com.geeksville.mesh.fdroid.debug/org.meshtastic.app.AutomationLauncher",
    )
    assert cmd[5:8] == ("--ez", "skip_onboarding", "true")
    assert cmd[8:11] == ("--ez", "skip_connect_confirm", "true")
    assert cmd[11:] == (
        "-a",
        "android.intent.action.VIEW",
        "-d",
        "'meshtastic://meshtastic/connections?address=t10.0.2.2:4403'",
    )
