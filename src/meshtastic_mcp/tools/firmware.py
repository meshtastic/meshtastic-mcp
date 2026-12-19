# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Firmware tools: boards, builds, flashing, userPrefs, and fake NodeDB fixtures."""

from __future__ import annotations

from typing import Any, Literal, cast

from fastmcp import Context
from fastmcp.exceptions import ToolError

from .. import boards, fixtures, flash, jobs
from .. import confirm as confirm_mod
from .. import tasks as tasks_mod
from .. import userprefs as userprefs_mod
from ._app import firmware_tool
from ._shared import _off_loop, _output_tail, _run_job, _to_markdown_table

# ---------- Firmware reads -------------------------------------------------


@firmware_tool()
def list_boards(
    architecture: str | None = None,
    actively_supported_only: bool = False,
    query: str | None = None,
    board_level: str | None = None,
    format: Literal["json", "table"] = "json",
) -> list[dict[str, Any]] | str:
    """List PlatformIO board envs with architecture and support metadata. Use `table` to compact."""
    result = boards.list_boards(
        architecture=architecture,
        actively_supported_only=actively_supported_only,
        query=query,
        board_level=board_level,
    )
    if format == "table":
        summary = [
            {
                "env": b.get("env", ""),
                "arch": b.get("architecture", ""),
                "display_name": b.get("display_name", ""),
                "supported": b.get("actively_supported", ""),
            }
            for b in result
        ]
        return _to_markdown_table(summary)
    return result


@firmware_tool()
def get_board(env: str) -> dict[str, Any]:
    """Get full PlatformIO metadata and raw config fields for one board `env`."""
    return boards.get_board(env)


@firmware_tool()
def poll_firmware_job(
    kind: Literal["build", "flash"],
    job_id: str,
    tail_lines: int = 50,
) -> dict[str, Any]:
    """Poll status, artifacts, and trailing logs for a background build or flash job."""
    if kind == "build":
        return flash.build_poll(job_id, tail_lines=tail_lines)
    return flash.flash_poll(job_id, tail_lines=tail_lines)


@firmware_tool()
def get_userprefs(include_manifest: bool = False) -> dict[str, Any]:
    """Read active/commented `userPrefs.jsonc` entries, or full key manifest if requested."""
    if include_manifest:
        return userprefs_mod.build_manifest()
    state = userprefs_mod.read_state()
    return {
        "path": state["path"],
        "active": state["active"],
        "commented": state["commented"],
    }


# ---------- Firmware writes ------------------------------------------------


@firmware_tool(**tasks_mod.task_kwargs())
async def build_firmware(
    ctx: Context,
    env: str,
    background: bool = False,
    with_manifest: bool = True,
    userprefs: dict[str, Any] | None = None,
    build_flags: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compile firmware for `env` via PlatformIO (`background=True` returns `job_id`)."""
    started = flash.build_start(
        env,
        with_manifest=with_manifest,
        userprefs_overrides=userprefs,
        build_flags=build_flags,
    )
    if background:
        return started
    final = await jobs.wait(
        started["job_id"],
        tail_lines=200,
        cancel_job=ctx.is_background_task,
        on_progress=ctx.report_progress,
    )
    if final["status"] != "done":
        raise ToolError(
            f"build of {env} {final['status']} with exit code {final['exit_code']}\n"
            f"{final['worker_error'] or ''}\n{_output_tail(final['log_tail'])}".strip()
        )
    return {
        "job_id": final["job_id"],
        "status": final["status"],
        "exit_code": final["exit_code"],
        "artifacts": final["artifacts"],
        "duration_s": final["duration_s"],
        "log_tail": final["log_tail"],
        "worker_error": final["worker_error"],
        "build_flags": dict(build_flags) if build_flags else None,
    }


@firmware_tool()
def clean_firmware(env: str) -> dict[str, Any]:
    """Delete PlatformIO build artifacts for `env` (`pio run -e <env> -t clean`)."""
    return flash.clean(env)


@firmware_tool(**tasks_mod.task_kwargs())
async def flash_firmware(
    ctx: Context,
    env: str,
    port: str,
    mode: Literal["pio", "erase", "update"] = "pio",
    background: bool = False,
    skip_build: bool = False,
    userprefs: dict[str, Any] | None = None,
    build_flags: dict[str, Any] | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    """Flash firmware onto `port`. Destructive; requires `confirm=True`.

    `mode`: `pio` (any arch), `erase` (ESP32 factory wipe), `update` (ESP32 OTA partition).
    """
    if mode in ("erase", "update") and build_flags:
        raise ToolError(
            f"`build_flags` is not supported with mode={mode!r}; build first with "
            "`build_firmware(..., build_flags=...)` then flash with `skip_build=True`, "
            "or use `mode='pio'`."
        )
    if mode == "erase":
        pending = await confirm_mod.gate(
            ctx, f"erase flash of {port} and flash {env}", confirm, irreversible=True
        )
        if pending is not None:
            return cast(dict[str, Any], pending)
        return await _run_job(
            ctx,
            "flashes",
            env,
            lambda: flash.erase_and_flash(
                env, port, confirm=True, skip_build=skip_build, userprefs_overrides=userprefs
            ),
            poll_tool="poll_firmware_job",
        )
    if mode == "update":
        pending = await confirm_mod.gate(ctx, f"OTA-update {port} with {env}", confirm)
        if pending is not None:
            return cast(dict[str, Any], pending)
        return await _run_job(
            ctx,
            "flashes",
            env,
            lambda: flash.update_flash(
                env, port, confirm=True, skip_build=skip_build, userprefs_overrides=userprefs
            ),
            poll_tool="poll_firmware_job",
        )
    pending = await confirm_mod.gate(ctx, f"flash {env} onto {port}", confirm)
    if pending is not None:
        return cast(dict[str, Any], pending)
    if background:
        return cast(
            dict[str, Any],
            await _off_loop(
                lambda: flash.flash_start(
                    env,
                    port,
                    confirm=True,
                    userprefs_overrides=userprefs,
                    build_flags=build_flags,
                )
            ),
        )
    return await _run_job(
        ctx,
        "flashes",
        env,
        lambda: flash.flash(
            env,
            port,
            confirm=True,
            userprefs_overrides=userprefs,
            build_flags=build_flags,
        ),
        poll_tool="poll_firmware_job",
    )


@firmware_tool()
def set_userprefs(prefs: dict[str, Any]) -> dict[str, Any]:
    """Merge `USERPREFS_*` key/value pairs persistently into `userPrefs.jsonc` (idempotent)."""
    return userprefs_mod.merge_active(prefs)


@firmware_tool()
def reset_userprefs() -> dict[str, Any]:
    """Restore `userPrefs.jsonc` from its MCP backup, discarding active overrides."""
    return userprefs_mod.reset()


@firmware_tool()
def apply_testing_userprefs(
    cluster_name: str | None = None,
    channel_name: str = "McpTest",
    channel_num: int = 88,
    region: str = "US",
    modem_preset: str = "LONG_FAST",
    short_name: str | None = None,
    long_name: str | None = None,
    disable_mqtt: bool = True,
    disable_position: bool = False,
) -> dict[str, Any]:
    """Generate an isolated bench-test USERPREFS dict (`cluster_name` derives a shared key)."""
    return userprefs_mod.build_testing_profile(
        psk_seed=cluster_name,
        channel_name=channel_name,
        channel_num=channel_num,
        region=region,
        modem_preset=modem_preset,
        short_name=short_name,
        long_name=long_name,
        disable_mqtt=disable_mqtt,
        disable_position=disable_position,
    )


@firmware_tool()
async def push_fake_nodedb(
    ctx: Context,
    size: int,
    target: Literal["portduino", "hardware"] = "portduino",
    port: str | None = None,
    portduino_config: str = "default",
    backup_existing: bool = True,
    confirm: bool = False,
    reboot_after: bool = True,
    custom_seed_jsonl: str | None = None,
) -> dict[str, Any]:
    """Push a synthetic NodeDB fixture (250/500/1000/2000 nodes) to portduino or hardware."""
    if target == "hardware":
        pending = await confirm_mod.gate(
            ctx, f"write a fake {size}-node NodeDB to {port or 'the device'} and reboot it", confirm
        )
        if pending is not None:
            return cast(dict[str, Any], pending)
        confirm = True
    return await _off_loop(
        lambda: fixtures.push_fake_nodedb(
            size=size,
            target=target,
            port=port,
            portduino_config=portduino_config,
            backup_existing=backup_existing,
            confirm=confirm,
            reboot_after=reboot_after,
            custom_seed_jsonl=custom_seed_jsonl,
        )
    )
