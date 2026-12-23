# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""A misspelled argument is refused with the names the tool takes."""

from __future__ import annotations

import asyncio

from fastmcp import Client


def test_a_misspelled_argument_names_the_ones_the_tool_takes() -> None:
    from meshtastic_mcp import server

    async def run():
        async with Client(server.app) as client:
            return (
                await client.call_tool("job", {"jobid": "x"}, raise_on_error=False),
                # `lease` is added by a transform, so the tool's own signature lacks it.
                await client.call_tool(
                    "inspect", {"node": "tcp://127.0.0.1:1", "lease": "x"}, raise_on_error=False
                ),
            )

    wrong, leased = asyncio.run(run())
    text = wrong.content[0].text
    assert wrong.is_error and "takes no jobid" in text and "job_id" in text
    assert "pydantic" not in text
    assert "takes no" not in leased.content[0].text
