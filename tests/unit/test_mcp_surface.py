# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Guards for the MCP surface: new tools, resources, and prompts stay registered + annotated."""

from __future__ import annotations

import asyncio

import pytest
from fastmcp.exceptions import NotFoundError

from meshtastic_mcp.tools import android as tools_android
from meshtastic_mcp.tools import replay as tools_replay


@pytest.fixture
def server():
    # Deferred import: importing `server` autostarts the recorder, which binds a pubsub
    # topic's arg-spec to the first subscriber — a module-top import races the session
    # log-mirror fixture. Import inside the fixture instead (matches test_tool_annotations).
    from meshtastic_mcp import server as server_mod

    return server_mod


def _registered_tools(app) -> dict[str, object]:
    return {tool.name: tool for tool in asyncio.run(app.list_tools())}


def _component_uris(app, kind: str) -> set[str]:
    if kind == "resource":
        return {str(r.uri) for r in asyncio.run(app.list_resources())}
    if kind == "template":
        return {t.uri_template for t in asyncio.run(app.list_resource_templates())}
    if kind == "prompt":
        return {p.name for p in asyncio.run(app.list_prompts())}
    raise ValueError(kind)


def test_android_docs_tools_registered_and_readonly(server) -> None:
    # android_docs_* tools are capability-gated: they only register when the
    # android capability is active (android CLI + adb present). In CI and on
    # machines without android tooling they are intentionally absent.
    tools = _registered_tools(server.app)
    if not server.CAPS.android:
        pytest.skip("android capability inactive — android_docs tools not registered")
    for name in ("android_docs_search", "android_docs_fetch"):
        assert name in tools, f"{name} not registered"
        ann = tools[name].annotations
        assert ann is not None and ann.read_only_hint and ann.open_world_hint


def test_android_driving_tools_registered(server) -> None:
    tools = _registered_tools(server.app)
    if not server.CAPS.android:
        pytest.skip("android capability inactive — driving tools not registered")
    expected_read_only = {
        "android_ui_dump",
        "android_resolve",
        "android_find_text",
        "android_poll_for_text",
        "android_read_logcat",
    }
    expected_destructive = {
        "android_screenshot",
        "android_tap",
        "android_swipe",
        "android_type_text",
        "android_clear_logcat",
    }
    for name in expected_read_only | expected_destructive:
        assert name in tools, f"{name} not registered"
    for name in expected_read_only:
        assert tools[name].annotations.read_only_hint, f"{name} should be read-only"
    for name in expected_destructive:
        assert tools[name].annotations.destructive_hint, f"{name} should be destructive"


@pytest.mark.parametrize("bad", ["../escape", "/abs/path", "a/b", "..", ".", "", "x\x00y"])
def test_cot_relay_rejects_unsafe_session_names(server, bad) -> None:
    # `session` names a subdir under the capture root; separators/traversal/
    # absolute paths must be rejected so a capture can't be written outside it.
    with pytest.raises(ValueError, match="invalid session"):
        tools_replay._safe_session_name(bad)


def test_cot_relay_accepts_plain_session_name(server) -> None:
    assert tools_replay._safe_session_name("run-2026-08-20") == "run-2026-08-20"


def test_android_type_text_passes_raw(server, monkeypatch) -> None:
    # The tool passes the raw string to avd.type_text; the `%s` space-encoding
    # for the `adb input text` path lives inside avd.type_text's fallback branch
    # (encoding it here would paste a literal "%s" via the uiautomator2 fast path).
    calls = []
    monkeypatch.setattr(
        "meshtastic_mcp.emulator.avd.type_text",
        lambda text, serial=None: calls.append(text),
    )
    tools_android.android_type_text("hello world", serial="emulator-5554")
    assert calls == ["hello world"]


def test_android_poll_for_text_rejects_bad_timeout_and_interval(server) -> None:
    with pytest.raises(ValueError, match="timeout"):
        tools_android.android_poll_for_text("token", timeout=-1)
    with pytest.raises(ValueError, match="timeout"):
        tools_android.android_poll_for_text("token", timeout=float("inf"))
    with pytest.raises(ValueError, match="interval"):
        tools_android.android_poll_for_text("token", interval=0)
    with pytest.raises(ValueError, match="interval"):
        tools_android.android_poll_for_text("token", interval=-0.5)


def test_resources_registered(server) -> None:
    resources = _component_uris(server.app, "resource")
    templates = _component_uris(server.app, "template")
    assert "meshtastic://doctor" in resources
    assert "meshtastic://capabilities" in resources
    assert "meshtastic://e2e/{loop}" in templates


def test_prompts_registered(server) -> None:
    names = _component_uris(server.app, "prompt")
    assert {"triage_e2e_failure", "bringup_device", "inbound_loop"} <= names


def test_e2e_resource_serves_bundled_docs_and_rejects_traversal(server) -> None:
    assert "# Loop: inbound" in server._resource_e2e_loop("loop-inbound")
    # path-traversal / unknown is a not-found error naming the loops, never file contents
    with pytest.raises(NotFoundError, match="unknown loop") as caught:
        server._resource_e2e_loop("../../../../etc/passwd")
    assert "root:" not in str(caught.value)


def test_android_tap_by_selector_returns_the_tapped_center_as_ints(server, monkeypatch) -> None:
    # The CLI reports `center` as the string "[761,2164]".
    element = {"content-desc": "Settings", "center": "[761,2164]"}
    monkeypatch.setattr(
        "meshtastic_mcp.emulator.avd.tap_selector", lambda selector, serial, match_first: element
    )
    out = tools_android.android_tap(selector="desc=Settings", serial="s1")
    assert (out["x"], out["y"]) == (761, 2164)
    assert out["element"] == element


def test_android_selector_failures_are_tool_errors(server, monkeypatch) -> None:
    from fastmcp.exceptions import ToolError

    from meshtastic_mcp.emulator import avd

    def fail(*args, **kwargs):
        raise avd.EmulatorError("no element matches `text=Nope`")

    monkeypatch.setattr(avd, "tap_selector", fail)
    with pytest.raises(ToolError, match="no element matches"):
        tools_android.android_tap(selector="text=Nope", serial="s1")


def test_android_launch_without_a_serial_or_emulator_touches_no_device(server, monkeypatch) -> None:
    # An unqualified adb call fails with several devices attached, or reaches a phone in use.
    from fastmcp.exceptions import ToolError

    from meshtastic_mcp.emulator import avd

    calls = []
    monkeypatch.setattr(avd, "list_devices", lambda: [("11151JEC202246", "device")])
    monkeypatch.setattr(avd, "adb", lambda *a, **k: calls.append(a))
    with pytest.raises(ToolError, match="pass the adb serial"):
        tools_android.android_launch(address="mshowcase")
    assert calls == []


def test_android_launch_warns_when_the_app_has_no_automation_launcher(server, monkeypatch) -> None:
    from meshtastic_mcp.emulator import avd

    monkeypatch.setattr(avd, "resolve_package", lambda serial=None: "com.geeksville.mesh")
    monkeypatch.setattr(avd, "grant_runtime_permissions", lambda *a, **k: None)
    monkeypatch.setattr(avd, "launch_app", lambda *a, **k: avd.MAIN_ACTIVITY)
    out = tools_android.android_launch(serial="s1")
    assert out["activity"] == avd.MAIN_ACTIVITY
    assert "not skipped" in out["warning"]


def test_android_launch_with_an_address_restarts_the_app_first(server, monkeypatch) -> None:
    # A running app shows the trust dialog for an alias launch on builds before the
    # warm-launch fix; a cold launch applies the address on every debug build.
    from meshtastic_mcp.emulator import avd

    order = []
    monkeypatch.setattr(avd, "resolve_package", lambda serial=None: "com.geeksville.mesh")
    monkeypatch.setattr(avd, "grant_runtime_permissions", lambda *a, **k: None)
    monkeypatch.setattr(avd, "adb", lambda *a, **k: order.append(a[2]))
    monkeypatch.setattr(
        avd, "launch_app", lambda *a, **k: order.append("launch") or avd.AUTOMATION_LAUNCHER
    )
    tools_android.android_launch(serial="s1", address="mshowcase")
    assert order == ["force-stop", "launch"]


def test_android_tap_by_coordinates_without_a_serial_targets_the_emulator(
    server, monkeypatch
) -> None:
    from meshtastic_mcp.emulator import avd

    calls = []
    monkeypatch.setattr(
        avd, "list_devices", lambda: [("11151JEC202246", "device"), ("emulator-5554", "device")]
    )
    monkeypatch.setattr(avd, "adb", lambda *a, serial=None, **k: calls.append(serial))
    tools_android.android_tap(x=1, y=2)
    assert calls == ["emulator-5554"]


@pytest.mark.parametrize(
    ("url", "path"),
    [
        ("settings/about", "settings/about"),
        ("/nodes", "nodes"),
        ("meshtastic://meshtastic/nodes/1234", "nodes/1234"),
        ("https://meshtastic.org/messages", "messages"),
    ],
)
def test_android_open_url_takes_a_path_or_a_meshtastic_link(server, monkeypatch, url, path) -> None:
    from meshtastic_mcp.emulator import avd

    opened = []
    monkeypatch.setattr(avd, "deeplink", lambda p, **k: opened.append(p))
    assert tools_android.android_open_url(url, serial="s1")["path"] == path
    assert opened == [path]


def test_android_open_url_refuses_a_link_to_another_app(server, monkeypatch) -> None:
    from fastmcp.exceptions import ToolError

    from meshtastic_mcp.emulator import avd

    monkeypatch.setattr(avd, "deeplink", lambda p, **k: pytest.fail("opened"))
    with pytest.raises(ToolError, match="not a Meshtastic deep link"):
        tools_android.android_open_url("https://example.com/x", serial="s1")


# Serials `wait_for_boot` was asked about by the last `_fake_boot` run.
waited: list[str] = []


def _fake_boot(monkeypatch, avds: list[str], running: dict[str, str] | None = None) -> list[str]:
    from meshtastic_mcp.emulator import avd

    started: list[str] = []
    waited.clear()
    emulators = dict(running or {})
    monkeypatch.setattr(avd, "running_emulators", lambda: dict(emulators))
    monkeypatch.setattr(avd, "list_avds", lambda: avds)
    monkeypatch.setattr(avd, "ensure_avd", lambda profile, name=None: avds.append(name) or name)

    def start(name: str, cold: bool = False) -> None:
        started.append(name)
        emulators[f"emulator-{5554 + 2 * len(emulators)}"] = name

    monkeypatch.setattr(avd, "start", start)
    monkeypatch.setattr(avd, "wait_for_boot", lambda serial: waited.append(serial) or serial)
    return started


def test_android_boot_picks_a_phone_over_the_tv_avds_listed_first(server, monkeypatch) -> None:
    started = _fake_boot(monkeypatch, ["meshtastic-tv", "sofa-tv", "pixel_phone"])
    out = asyncio.run(tools_android.android_boot())
    assert started == ["pixel_phone"]
    assert out["serial"] == "emulator-5554" and out["avd"] == "pixel_phone"
    assert out["already_running"] is False and out["job_id"]


def test_android_boot_creates_a_phone_when_only_tvs_exist(server, monkeypatch) -> None:
    started = _fake_boot(monkeypatch, ["meshtastic-tv", "sofa-tv"])
    asyncio.run(tools_android.android_boot())
    assert started == ["medium_phone"]


def test_android_boot_reuses_a_running_emulator(server, monkeypatch) -> None:
    started = _fake_boot(monkeypatch, ["medium_phone"], running={"emulator-5556": "medium_phone"})
    out = asyncio.run(tools_android.android_boot())
    assert started == []
    assert out["serial"] == "emulator-5556" and out["already_running"] is True
    # adb lists an emulator as `device` before sys.boot_completed is set.
    assert waited == ["emulator-5556"]


def test_android_boot_boots_a_phone_beside_a_running_tv_and_returns_the_phone(
    server, monkeypatch
) -> None:
    started = _fake_boot(
        monkeypatch, ["meshtastic-tv", "medium_phone"], running={"emulator-5554": "meshtastic-tv"}
    )
    out = asyncio.run(tools_android.android_boot())
    assert started == ["medium_phone"]
    assert out["serial"] == "emulator-5556" and out["avd"] == "medium_phone"


def test_android_boot_creates_nothing_for_a_name_no_avd_has(server, monkeypatch) -> None:
    from fastmcp.exceptions import ToolError

    started = _fake_boot(monkeypatch, ["medium_phone"])
    with pytest.raises(ToolError, match=r"no AVD name contains 'tv'.*medium_phone"):
        asyncio.run(tools_android.android_boot(name_contains="tv"))
    assert started == []


def test_every_bundled_skill_is_listed_and_readable(server) -> None:
    from pathlib import Path

    from fastmcp import Client
    from fastmcp.skills import SkillsClientExtension

    root = Path(server.__file__).parent / "skills"

    async def fetch() -> tuple[set[str], str]:
        async with Client(server.app, extensions=[SkillsClientExtension()]) as client:
            listed = {skill.frontmatter.name for skill in await client.list_skills()}
            doc = await client.read_resource("skill://meshtastic-e2e/references/harness.md")
            return listed, doc[0].text

    listed, harness = asyncio.run(fetch())
    assert listed == {path.parent.name for path in root.glob("*/SKILL.md")}
    assert harness == (root / "meshtastic-e2e/references/harness.md").read_text(encoding="utf-8")
