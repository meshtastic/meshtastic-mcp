#!/usr/bin/env bash
# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

# Single entrypoint for FleetSuite — the web UI for the Meshtastic test harness.
# Ensures deps, builds the SPA, and launches the app. One command, from anywhere.
#
#   ./scripts/fleetsuite.sh             # build SPA if needed, open the desktop window
#   ./scripts/fleetsuite.sh --browser   # serve only → http://127.0.0.1:8766
#   ./scripts/fleetsuite.sh --dev       # backend + Vite dev server with hot-reload
#   ./scripts/fleetsuite.sh --rebuild   # force a fresh SPA build first
#
# First run bootstraps the venv + web deps + npm packages automatically.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

DEV=0
BROWSER=0
REBUILD=0
for arg in "$@"; do
	case "$arg" in
	--dev) DEV=1 ;;
	--browser) BROWSER=1 ;;
	--rebuild) REBUILD=1 ;;
	-h | --help)
		sed -n '2,11p' "${BASH_SOURCE[0]}"
		exit 0
		;;
	*)
		echo "unknown arg: $arg (try --help)" >&2
		exit 2
		;;
	esac
done

PY="$ROOT/.venv/bin/python"
STATIC="$ROOT/src/meshtastic_mcp/web/static/index.html"
# What a freshly-created venv gets: the `web` dependency group, plus any extras named
# here. Default is the minimal web backend; a bench/nightly deployment sets FLEETSUITE_EXTRAS=web,ui in its
# launchd plist so a clean redeploy gets the camera + OCR deps (soak snapshots)
# automatically. Kept opt-in because [ui] pulls opencv (and torch on non-Intel).
EXTRAS="${FLEETSUITE_EXTRAS:-web}"
# Bind address for --browser mode. Default 127.0.0.1 (localhost only) — the safe
# default: anyone on this host can flash/reboot/factory-reset devices. A deployment
# that wants LAN access sets FLEETSUITE_HOST=0.0.0.0 and MESHTASTIC_MCP_TOKEN_FILE in
# its plist; without the token this script serves on 127.0.0.1 instead. The desktop-window mode always stays on 127.0.0.1.
HOST="${FLEETSUITE_HOST:-127.0.0.1}"

note() { printf '\033[36m[fleetsuite]\033[0m %s\n' "$*"; }

# Exiting here instead would look like a crash to the supervisor, which rolls the checkout back.
case "$HOST" in
127.* | localhost | ::1) ;;
*)
	if [[ -z "${MESHTASTIC_MCP_TOKEN:-}${MESHTASTIC_MCP_TOKEN_FILE:-}" ]]; then
		note "no token for $HOST, so serving on 127.0.0.1 only; rerun install-launchd.sh with MESHTASTIC_MCP_TOKEN_FILE"
		HOST=127.0.0.1
	fi
	;;
esac

# 1. Python venv + extras ---------------------------------------------------
if [[ ! -x $PY ]]; then
	note "creating venv (.venv)…"
	python3 -m venv "$ROOT/.venv"
fi
# Probe a sentinel import per requested extra, so a venv created before an
# extra was added to FLEETSUITE_EXTRAS gets retrofitted instead of silently
# limping (a venv with only `web` has no pytest → every nightly suite dies at spawn).
PROBE="import fastapi, aiosqlite, uvicorn, webview"
[[ ",$EXTRAS," == *",ui,"* ]] && PROBE="$PROBE, cv2"
[[ ",$EXTRAS," == *",test,"* ]] && PROBE="$PROBE, pytest"
if ! "$PY" -c "$PROBE" >/dev/null 2>&1; then
	note "installing the web group and extras ($EXTRAS)…"
	extras="$(tr ',' '\n' <<<"$EXTRAS" | grep -vx web | paste -sd, - || true)"
	"$PY" -m pip install --quiet --upgrade pip
	"$PY" -m pip install --quiet -e "$ROOT${extras:+[$extras]}" \
		--group "$ROOT/pyproject.toml:web"
fi

# 2. Dev mode: backend + Vite with HMR --------------------------------------
if [[ $DEV == 1 ]]; then
	note "dev mode (backend :8766 + Vite HMR)"
	exec "$ROOT/scripts/web-dev.sh"
fi

# 3. Frontend deps + production build ----------------------------------------
if ! command -v npm >/dev/null 2>&1; then
	echo "npm not found — install Node.js (https://nodejs.org) to build the UI." >&2
	exit 1
fi
if [[ ! -d "$ROOT/web-ui/node_modules" ]]; then
	note "installing web-ui npm packages…"
	(cd "$ROOT/web-ui" && npm install)
fi
if [[ $REBUILD == 1 || ! -f $STATIC ]]; then
	note "building the SPA…"
	(cd "$ROOT/web-ui" && npm run build)
fi

# 4. Launch ------------------------------------------------------------------
if [[ $BROWSER == 1 ]]; then
	note "serving at http://$HOST:8766 (Ctrl-C to stop)"
	exec "$PY" "$ROOT/scripts/fleetsuite-web.py" --browser --host "$HOST"
fi
note "opening FleetSuite window…"
exec "$PY" "$ROOT/scripts/fleetsuite-web.py"
