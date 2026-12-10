# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only
"""The SDK backend's long-lived `cli mcp` session: one connect, then reads on it."""

from __future__ import annotations

import asyncio
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from fastmcp.exceptions import ToolError

from meshtastic_mcp import backends, sdk_cli
from meshtastic_mcp.backends import sdk_session
from meshtastic_mcp.tools import core

FAKE = Path(__file__).parent / "data" / "fake_sdk_cli.py"


@pytest.fixture
def fake_cli(tmp_path, monkeypatch):
    launcher = tmp_path / "cli"
    launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE}" "$@"\n')
    launcher.chmod(launcher.stat().st_mode | stat.S_IEXEC)
    log = tmp_path / "calls.log"
    monkeypatch.setenv("FAKE_SDK_LOG", str(log))
    monkeypatch.setenv(sdk_cli.CLI_ENV, str(launcher))
    monkeypatch.setenv(backends.BACKEND_ENV, "sdk")
    monkeypatch.setattr(sdk_session, "_session", None)
    monkeypatch.setattr(sdk_session, "_unavailable", None)
    return log


def test_reads_share_one_connection(fake_cli) -> None:
    first = core.inspect(node="ble:Heltec", what=["summary", "nodes"])
    second = core.inspect(node="ble:Heltec", what="nodes")
    assert first["backend"] == "sdk"
    assert first["summary"]["node_id"] == "!3a14aa13" and first["summary"]["num_nodes"] == 2
    assert [n["node_id"] for n in second["nodes"]] == ["!3a14aa13", "!c2c91376"]
    assert fake_cli.read_text().splitlines() == ["connect ble:Heltec"]


def test_a_new_target_connects_again(fake_cli) -> None:
    core.inspect(node="ble:Heltec")
    core.inspect(node="tcp://bench:4403")
    assert fake_cli.read_text().splitlines() == ["connect ble:Heltec", "connect tcp:bench:4403"]


def test_a_cli_without_mcp_falls_back_to_one_shot_runs(tmp_path, monkeypatch) -> None:
    launcher = tmp_path / "cli"
    launcher.write_text("#!/bin/sh\nexit 2\n")
    launcher.chmod(0o755)
    monkeypatch.setenv(sdk_cli.CLI_ENV, str(launcher))
    monkeypatch.setattr(sdk_session, "_session", None)
    monkeypatch.setattr(sdk_session, "_unavailable", None)
    assert sdk_session.session(str(launcher)) is None
    assert sdk_session._unavailable
    assert os.access(launcher, os.X_OK)


@pytest.fixture
def jar_cli(tmp_path, monkeypatch):
    jar = tmp_path / "cli-jvm-executable.jar"
    jar.write_bytes(b"")
    monkeypatch.setenv(sdk_cli.CLI_ENV, str(jar))
    monkeypatch.setenv(backends.BACKEND_ENV, "sdk")
    monkeypatch.setattr(sdk_session, "_session", None)
    monkeypatch.setattr(sdk_session, "_unavailable", None)
    return jar


def test_a_jar_session_starts_under_java(jar_cli, tmp_path, monkeypatch) -> None:
    java = tmp_path / "jdk" / "bin" / "java"
    java.parent.mkdir(parents=True)
    # Stands in for `java -jar <jar> mcp`: takes the two JVM arguments, then serves the fake CLI.
    java.write_text(
        f'#!/bin/sh\n[ "$1" = -jar ] || exit 64\nshift 2\nexec "{sys.executable}" "{FAKE}" "$@"\n'
    )
    java.chmod(0o755)
    monkeypatch.setenv("JAVA_HOME", str(tmp_path / "jdk"))
    read = core.inspect(node="ble:Heltec", what="nodes")
    assert [n["node_id"] for n in read["nodes"]] == ["!3a14aa13", "!c2c91376"]
    assert sdk_session._session is not None


def test_a_jar_without_java_is_a_tool_error(jar_cli, monkeypatch) -> None:
    monkeypatch.delenv("JAVA_HOME", raising=False)
    monkeypatch.setattr(sdk_cli.shutil, "which", lambda _: None)
    with pytest.raises(ToolError, match="JAVA_HOME"):
        core.inspect(node="ble:Heltec")


def test_a_cli_that_times_out_is_a_tool_error(tmp_path, monkeypatch) -> None:
    launcher = tmp_path / "cli"
    launcher.write_text("#!/bin/sh\nexit 2\n")
    launcher.chmod(0o755)
    monkeypatch.setenv(sdk_cli.CLI_ENV, str(launcher))
    monkeypatch.setenv(backends.BACKEND_ENV, "sdk")
    monkeypatch.setattr(sdk_session, "_session", None)
    monkeypatch.setattr(sdk_session, "_unavailable", None)

    def timed_out(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(sdk_cli.subprocess, "run", timed_out)
    with pytest.raises(ToolError, match="timed out"):
        core.inspect(node="ble:Heltec")
    with pytest.raises(ToolError, match="timed out"):
        core.send(node="ble:Heltec", to="!c2c91376", text="hi")


class _Client:
    def __init__(self, answer) -> None:
        self._answer = answer

    async def call_tool(self, tool, args, raise_on_error=False):
        return await self._answer()


def test_a_session_call_that_never_answers_or_fails_is_a_backend_error() -> None:
    async def never():
        await asyncio.sleep(30)

    async def closed():
        raise RuntimeError("Connection closed")

    live = sdk_session.SdkSession("cli")
    live._client = _Client(never)
    with pytest.raises(backends.BackendError, match=r"did not answer nodes in 0\.05s"):
        live.call("nodes", {}, 0.05)
    live._client = _Client(closed)
    with pytest.raises(backends.BackendError, match="failed to answer nodes: Connection closed"):
        live.call("nodes", {}, 5.0)
