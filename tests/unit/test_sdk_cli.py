# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Tests for the Kotlin-SDK CLI device-IO bridge (`sdk_cli`).

The real `cli` is a JVM binary; these exercise the bridge against the documented
NDJSON envelope contract using a tiny fake launcher or a fake `java`, so they're
deterministic and need neither a JVM nor a device.
"""

from __future__ import annotations

import os
import stat
import textwrap

import pytest
from fastmcp.exceptions import ToolError

from meshtastic_mcp import capabilities, sdk_cli
from meshtastic_mcp.tools import sdk as sdk_tools

# The unit tier's fixture replaces this, so a `cli` on the host's PATH is never resolved.
_launcher_on_path = sdk_cli._launcher_on_path


def test_normalize_transport_forms():
    assert sdk_cli.normalize_transport("tcp:host:4403") == "tcp:host:4403"
    assert sdk_cli.normalize_transport("serial:/dev/ttyUSB0") == "serial:/dev/ttyUSB0"
    assert sdk_cli.normalize_transport("ble:Trav") == "ble:Trav"
    assert sdk_cli.normalize_transport("tcp://meshtastic.local") == "tcp:meshtastic.local"
    assert sdk_cli.normalize_transport("/dev/ttyUSB1") == "serial:/dev/ttyUSB1"
    with pytest.raises(sdk_cli.SdkCliError):
        sdk_cli.normalize_transport("wat")


def test_parse_envelopes_skips_junk():
    stdout = textwrap.dedent(
        """\
        not json
        {"type":"info","ts":1,"data":{"nodeCount":3}}

        {"type":"done","ts":2,"data":{"reason":"ok","exit":0}}
        """
    )
    envs = sdk_cli.parse_envelopes(stdout)
    assert [e["type"] for e in envs] == ["info", "done"]


def test_available_mirrors_path(monkeypatch):
    monkeypatch.delenv(sdk_cli.CLI_ENV, raising=False)
    monkeypatch.delenv(sdk_cli.ROOT_ENV, raising=False)
    monkeypatch.setattr(sdk_cli.shutil, "which", lambda _: None)
    assert sdk_cli.available() is False
    assert capabilities.has_sdk_cli() is False


def _write_fake_cli(tmp_path, body: str) -> str:
    p = tmp_path / "cli"
    p.write_text("#!/usr/bin/env bash\n" + body)
    p.chmod(p.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return str(p)


def test_run_success_against_fake_cli(tmp_path, monkeypatch):
    # Fake launcher: assert it received --json/--transport, emit an info + done envelope.
    cli = _write_fake_cli(
        tmp_path,
        textwrap.dedent(
            """\
            echo "$@" >&2
            echo '{"type":"info","ts":1,"data":{"transport":"tcp host:4403","nodeCount":2}}'
            echo '{"type":"done","ts":2,"data":{"reason":"ok","exit":0}}'
            """
        ),
    )
    monkeypatch.setenv(sdk_cli.CLI_ENV, cli)
    assert sdk_cli.available() is True

    res = sdk_cli.device_info("tcp://host:4403")
    assert res["ok"] is True
    assert res["exit"] == 0
    assert res["info"]["nodeCount"] == 2
    assert res["error"] is None
    # The normalized transport flag reached the launcher (echoed to stderr).
    assert "tcp:host:4403" in (res["stderr"] or "")
    assert "--json" in (res["stderr"] or "")


def test_run_error_envelope_is_not_ok(tmp_path, monkeypatch):
    cli = _write_fake_cli(
        tmp_path,
        textwrap.dedent(
            """\
            echo '{"type":"error","ts":1,"data":{"code":"timeout","message":"handshake"}}'
            echo '{"type":"done","ts":2,"data":{"reason":"timeout","exit":3}}'
            exit 3
            """
        ),
    )
    monkeypatch.setenv(sdk_cli.CLI_ENV, cli)
    res = sdk_cli.list_nodes("serial:/dev/ttyUSB0")
    assert res["ok"] is False
    assert res["exit"] == 3
    assert res["error"]["code"] == "timeout"
    assert res["nodes"] == []


def test_run_missing_cli_raises(monkeypatch):
    monkeypatch.delenv(sdk_cli.CLI_ENV, raising=False)
    monkeypatch.delenv(sdk_cli.ROOT_ENV, raising=False)
    monkeypatch.setattr(sdk_cli.shutil, "which", lambda _: None)
    with pytest.raises(sdk_cli.SdkCliError):
        sdk_cli.run(["info"], "tcp:host")


def test_root_env_resolution(tmp_path, monkeypatch):
    base = tmp_path / "samples" / "cli" / "build" / "install" / "cli" / "bin"
    base.mkdir(parents=True)
    launcher = base / "cli"
    launcher.write_text("#!/usr/bin/env bash\n:")
    launcher.chmod(launcher.stat().st_mode | stat.S_IEXEC)
    monkeypatch.delenv(sdk_cli.CLI_ENV, raising=False)
    monkeypatch.setenv(sdk_cli.ROOT_ENV, str(tmp_path))
    assert sdk_cli.cli_path() == str(launcher)
    assert os.path.isfile(sdk_cli.cli_path())


def _empty_jar(tmp_path) -> str:
    jar = tmp_path / "cli-jvm-executable.jar"
    jar.write_bytes(b"")
    return str(jar)


def test_a_jar_runs_under_java(tmp_path, monkeypatch):
    java = tmp_path / "jdk" / "bin" / "java"
    java.parent.mkdir(parents=True)
    java.write_text(
        textwrap.dedent(
            """\
            #!/usr/bin/env bash
            echo "$@" >&2
            echo '{"type":"info","ts":1,"data":{"nodeCount":2}}'
            echo '{"type":"done","ts":2,"data":{"reason":"ok","exit":0}}'
            """
        )
    )
    java.chmod(0o755)
    jar = _empty_jar(tmp_path)
    monkeypatch.setenv("JAVA_HOME", str(tmp_path / "jdk"))
    monkeypatch.setenv(sdk_cli.CLI_ENV, jar)
    res = sdk_cli.device_info("tcp://host:4403")
    assert res["ok"] is True
    assert (res["stderr"] or "").startswith(f"-jar {jar} --json info ")


def test_a_jar_without_java_says_what_to_install(tmp_path, monkeypatch):
    monkeypatch.setenv(sdk_cli.CLI_ENV, _empty_jar(tmp_path))
    monkeypatch.delenv("JAVA_HOME", raising=False)
    monkeypatch.setattr(sdk_cli.shutil, "which", lambda _: None)
    with pytest.raises(sdk_cli.SdkCliError, match="JAVA_HOME"):
        sdk_cli.run(["info"], "tcp:host")


def test_a_toolchain_checkout_resolves_its_jar_and_never_a_stale_launcher(tmp_path, monkeypatch):
    # `project.yaml` marks a Kotlin Toolchain checkout; a launcher in its build is a Gradle leftover.
    (tmp_path / "project.yaml").write_text("modules: []\n")
    stale = tmp_path / "samples" / "cli" / "build" / "install" / "cli" / "bin" / "cli"
    stale.parent.mkdir(parents=True)
    stale.write_text("#!/usr/bin/env bash\n:")
    stale.chmod(0o755)
    monkeypatch.delenv(sdk_cli.CLI_ENV, raising=False)
    monkeypatch.setenv(sdk_cli.ROOT_ENV, str(tmp_path))
    monkeypatch.setattr(sdk_cli.shutil, "which", lambda _: None)
    assert sdk_cli.cli_path() is None
    jar = tmp_path / "build" / "tasks" / "_cli_executableJarJvm" / "cli-jvm-executable.jar"
    jar.parent.mkdir(parents=True)
    jar.write_bytes(b"")
    assert sdk_cli.cli_path() == str(jar)


def test_java_comes_from_path_when_java_home_holds_none(tmp_path, monkeypatch):
    monkeypatch.setenv("JAVA_HOME", str(tmp_path / "no-jdk-here"))
    monkeypatch.setattr(
        sdk_cli.shutil, "which", lambda name: "/opt/jdk/bin/java" if name == "java" else None
    )
    jar = _empty_jar(tmp_path)
    assert sdk_cli.launch_argv(jar) == ["/opt/jdk/bin/java", "-jar", jar]


def test_a_cli_on_path_counts_only_as_an_install_launcher(tmp_path, monkeypatch):
    monkeypatch.setattr(sdk_cli, "_launcher_on_path", _launcher_on_path)
    stray = tmp_path / "tools" / "bin" / "cli"
    launcher = tmp_path / "install" / "cli" / "bin" / "cli"
    for path, jar in ((stray, "clikt-jvm-5.0.3.jar"), (launcher, "cli-0.1.1-SNAPSHOT.jar")):
        path.parent.mkdir(parents=True)
        path.write_text("#!/bin/sh\n")
        path.chmod(0o755)
        (path.parent.parent / "lib").mkdir()
        (path.parent.parent / "lib" / jar).write_bytes(b"")
    linked = tmp_path / "home" / "bin" / "cli"
    linked.parent.mkdir(parents=True)
    linked.symlink_to(launcher)
    alone = tmp_path / "local" / "bin" / "cli"
    alone.parent.mkdir(parents=True)
    alone.write_text("#!/bin/sh\n")
    found = {"cli": str(alone)}
    monkeypatch.setattr(sdk_cli.shutil, "which", found.get)
    assert sdk_cli.cli_path() is None
    found["cli"] = str(stray)
    assert sdk_cli.cli_path() is None
    found["cli"] = str(launcher)
    assert sdk_cli.cli_path() == str(launcher)
    found["cli"] = str(linked)
    assert sdk_cli.cli_path() == str(linked)


@pytest.mark.parametrize(
    "call",
    [
        lambda: sdk_tools.sdk_device_info("tcp:host"),
        lambda: sdk_tools.sdk_list_nodes("tcp:host"),
        lambda: sdk_tools.sdk_send_text("tcp:host", "hi"),
    ],
    ids=["sdk_device_info", "sdk_list_nodes", "sdk_send_text"],
)
def test_an_sdk_tool_without_the_cli_is_a_tool_error(call):
    with pytest.raises(ToolError, match=sdk_cli.CLI_ENV):
        call()


def test_a_cli_that_cannot_be_executed_is_a_tool_error(tmp_path, monkeypatch):
    launcher = tmp_path / "cli"
    launcher.write_text("#!/bin/sh\n")
    launcher.chmod(0o644)
    monkeypatch.setenv(sdk_cli.CLI_ENV, str(launcher))
    with pytest.raises(ToolError, match="could not be started"):
        sdk_tools.sdk_device_info("tcp:host")


@pytest.mark.parametrize(
    "to",
    [3267957622, "3267957622", "!c2c91376", "0xC2C91376", "0XC2C91376", -1027009674],
    ids=["int", "decimal", "bang-hex", "0x-hex", "0X-hex", "signed"],
)
def test_a_node_number_goes_to_the_cli_as_hex(to):
    # 0xc2c91376 is 3267957622, past the signed Int the CLI's decimal --to reads.
    assert sdk_cli.destination(to) == "0xc2c91376"


@pytest.mark.parametrize(
    ("to", "sent"),
    [(-(2**31), "0x80000000"), (2**32 - 1, "0xffffffff")],
    ids=["lowest-signed", "highest"],
)
def test_the_ends_of_the_32_bit_range_are_node_numbers(to, sent):
    assert sdk_cli.destination(to) == sent


@pytest.mark.parametrize(
    ("to", "sent"),
    [(None, "BROADCAST"), ("", "BROADCAST"), ("^all", "BROADCAST"), ("Base", "Base"), ("²", "²")],
    ids=["none", "empty", "all", "name", "non-ascii-digit"],
)
def test_a_destination_that_is_not_a_number_is_a_broadcast_or_left_to_the_cli(to, sent):
    assert sdk_cli.destination(to) == sent


@pytest.mark.parametrize(
    "to",
    ["!zz", "0xzz", 2**32, "4294967296", -(2**31) - 1, "!-1", "!c2_c9", "!1ffffffff"],
    ids=[
        "bang-junk",
        "0x-junk",
        "33-bit",
        "33-bit-decimal",
        "below-signed",
        "signed-hex",
        "underscored-hex",
        "33-bit-hex",
    ],
)
def test_a_destination_that_is_no_node_number_is_refused(to):
    with pytest.raises(sdk_cli.SdkCliError, match="is not a node"):
        sdk_cli.destination(to)


def test_sdk_send_text_sends_a_node_id_as_hex(tmp_path, monkeypatch):
    cli = _write_fake_cli(
        tmp_path,
        textwrap.dedent(
            """\
            echo "$@" >&2
            echo '{"type":"done","ts":2,"data":{"reason":"ok","exit":0}}'
            """
        ),
    )
    monkeypatch.setenv(sdk_cli.CLI_ENV, cli)
    res = sdk_tools.sdk_send_text("tcp:host", "hi", to="!c2c91376")
    assert "--to 0xc2c91376" in (res["stderr"] or "")
