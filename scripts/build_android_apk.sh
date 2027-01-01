#!/usr/bin/env bash
# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only
#
# Build a specific version of the Meshtastic-Android app from source for e2e.
#
# Pin the app to any git ref (sha / tag / branch) so a run targets an exact version, as an
# alternative to downloading a published release APK. Used by the android-e2e CI job and
# reproducible locally with an Android SDK. An app version from before the move to the Kotlin
# Toolchain (2.8.6) builds with Gradle and also needs a JDK 17+:
#
#   scripts/build_android_apk.sh --ref v2.8.5 --dest app.apk
#   scripts/build_android_apk.sh --flavor google --source-dir ~/Meshtastic-Android
#
# Prints the resolved short sha on the last line as `android-sha=<sha>`.
set -euo pipefail

REPO="https://github.com/meshtastic/Meshtastic-Android"
REF=""                          # empty -> repo default branch
FLAVOR="foss"                   # no Play deps, TCP connect works for e2e
SRC_DIR="${MESHTASTIC_ANDROID_ROOT:-}"  # reuse existing checkout if env var set
DEST=""                         # optional: copy the built APK here

while [ $# -gt 0 ]; do
  case "$1" in
    --repo) REPO="$2"; shift 2 ;;
    --ref) REF="$2"; shift 2 ;;
    --flavor) FLAVOR="$2"; shift 2 ;;
    --source-dir) SRC_DIR="$2"; shift 2 ;;
    --dest) DEST="$2"; shift 2 ;;
    -h|--help) sed -n '5,15p' "$0"; exit 0 ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
done

case "$FLAVOR" in
  foss|google) ;;
  *) echo "unknown flavor: $FLAVOR (foss or google)" >&2; exit 2 ;;
esac

# A relative --dest is the caller's directory, not the checkout this script moves into.
case "$DEST" in
  ""|/*) ;;
  *) DEST="$PWD/$DEST" ;;
esac

if [ -z "$SRC_DIR" ]; then
  SRC_DIR="$(mktemp -d)/Meshtastic-Android"
  echo ">> cloning $REPO -> $SRC_DIR"
  git clone --recurse-submodules "$REPO" "$SRC_DIR"
fi
cd "$SRC_DIR"

if [ -n "$REF" ]; then
  echo ">> checking out $REF"
  git fetch --tags --recurse-submodules origin "$REF" || git fetch --tags origin
  git checkout "$REF"
  git submodule update --init --recursive
fi

SHA="$(git rev-parse --short HEAD)"
echo ">> building Meshtastic-Android ($FLAVOR debug) at $SHA"
if [ -f project.yaml ]; then
  ./kotlin build -m "android-$FLAVOR"
  APK="build/tasks/_android-${FLAVOR}_buildAndroidDebug/gradle-project-debug.apk"
else
  GRADLE_FLAVOR="$FLAVOR"
  [ "$FLAVOR" = foss ] && GRADLE_FLAVOR=fdroid
  ./gradlew --no-daemon "assemble$(printf '%s' "${GRADLE_FLAVOR:0:1}" | tr '[:lower:]' '[:upper:]')${GRADLE_FLAVOR:1}Debug"
  # The app module was `app/` before it was `androidApp/`. Prefer the universal APK, so an
  # arch-specific split never lands on an x86_64 emulator.
  APKS="$(find . -type f -path "*/build/outputs/apk/$GRADLE_FLAVOR/debug/*.apk" ! -path '*androidTest*' | sort)"
  APK="$(printf '%s\n' "$APKS" | grep universal | head -1 || true)"
  [ -n "$APK" ] || APK="$(printf '%s\n' "$APKS" | head -1)"
fi
[ -f "$APK" ] || {
  echo "the build left no $FLAVOR debug APK (looked for ${APK:-*/build/outputs/apk/$GRADLE_FLAVOR/debug/*.apk})" >&2
  exit 1
}

if [ -n "$DEST" ]; then
  cp "$APK" "$DEST"
  echo ">> copied -> $DEST"
  APK="$DEST"
fi

echo ">> built: $(cd "$(dirname "$APK")" && pwd)/$(basename "$APK")"
echo "android-sha=$SHA"
