# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""`server.json`, which the MCP Registry publishes, says what the code does."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from meshtastic_mcp import confirm, toolsets

SERVER_JSON = Path(__file__).resolve().parents[2] / "server.json"


def _variable(name: str) -> dict[str, Any]:
    package = json.loads(SERVER_JSON.read_text(encoding="utf-8"))["packages"][0]
    return next(v for v in package["environmentVariables"] if v["name"] == name)


def test_the_declared_confirm_default_is_the_policy_the_server_runs_with() -> None:
    declared = _variable(confirm.POLICY_ENV)
    assert declared["default"] == confirm.policy({})
    assert set(declared["choices"]) == {confirm.AGENT, confirm.HUMAN}


def test_the_toolsets_description_names_every_group_and_the_default_ones() -> None:
    text = _variable(toolsets.TOOLSETS_ENV)["description"]
    match = re.search(r"expose: (.+?)\. Unset exposes (.+?);", text)
    assert match is not None
    listed, unset = match.groups()
    assert set(listed.split(", ")) == toolsets.known_toolsets()
    assert set(re.split(r", | and ", unset)) == toolsets.default_toolsets()
