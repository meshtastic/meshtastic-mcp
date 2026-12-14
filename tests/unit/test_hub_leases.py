# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only
"""A hub power cut is refused under a board another session leases."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastmcp.exceptions import ToolError

from meshtastic_mcp import leases
from meshtastic_mcp import uhubctl as uhubctl_mod
from meshtastic_mcp.tools import hardware

HUB = "1-2.3"
# pyserial's location is the sysfs USB path plus the interface: hub 1-2.3 port 3 is 1-2.3.3.
RAK = SimpleNamespace(
    device="/dev/ttyACM3", vid=0x239A, serial_number="7885014CB2C5B186", location="1-2.3.3:1.0"
)
NESTED = SimpleNamespace(
    device="/dev/ttyACM7", vid=0x303A, serial_number="3C:84:27:ED:9F:E0", location="1-2.3.4.1:1.0"
)
NEIGHBOR = SimpleNamespace(
    device="/dev/ttyUSB0", vid=0x10C4, serial_number="AB12CD34EF56", location="1-2.3.1:1.0"
)


@pytest.fixture
def bench(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("MESHTASTIC_MCP_DATA_DIR", str(tmp_path))
    monkeypatch.setattr("serial.tools.list_ports.comports", lambda *a, **k: [RAK, NESTED, NEIGHBOR])
    cycled: list[tuple[str, int]] = []

    def fake_cycle(location, port, delay_s=2):
        cycled.append((location, port))
        return {"action": "cycle", "location": location, "port": port}

    async def no_gate(ctx, what, confirm, **kwargs):
        return None

    monkeypatch.setattr(uhubctl_mod, "cycle", fake_cycle)
    monkeypatch.setattr(uhubctl_mod, "power_off", fake_cycle)
    monkeypatch.setattr(uhubctl_mod, "device_on_port", lambda location, port: True)
    monkeypatch.setattr(hardware.confirm_mod, "gate", no_gate)
    return cycled


def _cycle(port: int, lease: str | None = None) -> dict:
    token = leases.CURRENT.set(lease)
    try:
        fn = getattr(hardware.uhubctl_cycle, "fn", hardware.uhubctl_cycle)
        return asyncio.run(fn(None, location=HUB, port=port, confirm=True))
    finally:
        leases.CURRENT.reset(token)


def test_cycling_the_port_under_another_sessions_board_is_refused(bench) -> None:
    leases.claim(RAK.device, holder="eval run")
    with pytest.raises(ToolError, match="eval run"):
        _cycle(3)
    assert bench == []


def test_a_board_behind_a_nested_hub_on_the_port_is_covered(bench) -> None:
    leases.claim(NESTED.device, holder="eval run")
    with pytest.raises(ToolError, match="eval run"):
        _cycle(4)
    assert bench == []


def test_the_leaseholder_and_other_ports_still_cycle(bench) -> None:
    held = leases.claim(RAK.device, holder="eval run")
    _cycle(3, held["lease"])
    _cycle(1)  # only the unleased NEIGHBOR is behind port 1
    assert bench == [(HUB, 3), (HUB, 1)]


def test_a_populated_port_with_no_serial_device_is_checked_against_every_lease(
    bench, monkeypatch
) -> None:
    """A board in UF2 mode has no serial port, but its lease still holds."""
    monkeypatch.setattr("serial.tools.list_ports.comports", lambda *a, **k: [])
    leases.claim(RAK.device, holder="eval run")
    with pytest.raises(ToolError, match="eval run"):
        _cycle(2)
    monkeypatch.setattr(uhubctl_mod, "device_on_port", lambda location, port: False)
    _cycle(2)
    assert bench == [(HUB, 2)]
