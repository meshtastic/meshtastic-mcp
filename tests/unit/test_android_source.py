# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only
"""A Meshtastic-Android checkout is usable whether it builds with Gradle or the Kotlin Toolchain."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from meshtastic_mcp import config, doctor

SCRIPT = Path(__file__).parents[2] / "scripts" / "build_android_apk.sh"
TOOLCHAIN_APK = "build/tasks/_android-foss_buildAndroidDebug/gradle-project-debug.apk"
GRADLE_APKS = "androidApp/build/outputs/apk/fdroid/debug"


def test_a_checkout_without_gradlew_is_the_android_root(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "androidApp").mkdir()
    monkeypatch.setenv("MESHTASTIC_ANDROID_ROOT", str(tmp_path))
    assert config.android_root() == tmp_path.resolve()


def test_doctor_says_when_the_setting_points_at_something_else(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("MESHTASTIC_ANDROID_ROOT", str(tmp_path))
    check = next(c for c in doctor.run().checks if c.name == "android-source")
    assert str(tmp_path) in check.detail


def _checkout(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        path.chmod(0o755)
    git = ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    return root


@pytest.mark.skipif(os.name == "nt", reason="posix")
@pytest.mark.parametrize(
    "files",
    [
        {
            "project.yaml": "",
            "kotlin": f'#!/bin/sh\n[ "$*" = "build -m android-foss" ] && echo app > {TOOLCHAIN_APK}',
            TOOLCHAIN_APK: "stale",
        },
        {
            "gradlew": f'#!/bin/sh\n[ "$2" = assembleFdroidDebug ] && echo app > '
            f"{GRADLE_APKS}/androidApp-fdroid-universal-debug.apk",
            f"{GRADLE_APKS}/androidApp-fdroid-arm64-v8a-debug.apk": "one arch",
        },
    ],
    ids=["toolchain", "gradle"],
)
def test_the_build_script_hands_over_the_foss_apk(tmp_path: Path, files: dict[str, str]) -> None:
    source = _checkout(tmp_path / "src", files)
    dest = tmp_path / "app.apk"
    done = subprocess.run(
        ["bash", str(SCRIPT), "--source-dir", str(source), "--dest", str(dest)],
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    assert dest.read_text() == "app\n"
    assert done.stdout.splitlines()[-1].startswith("android-sha=")
