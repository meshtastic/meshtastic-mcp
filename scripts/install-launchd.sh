#!/usr/bin/env bash
# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

# Install FleetSuite as a macOS user LaunchAgent (KeepAlive + RunAtLoad), so
# it survives reboots and the nightly self-update's restart. See docs/nightly.md.
#
#   ./scripts/install-launchd.sh              # install + (re)start
#   ./scripts/install-launchd.sh --uninstall  # stop + remove
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LABEL="com.meshtastic.fleetsuite"
DEST="$HOME/Library/LaunchAgents/$LABEL.plist"
DOMAIN="gui/$(id -u)"
# Address the web server binds. Localhost-only by default. Expose it on the LAN, where a
# browser then asks for the bench token as the password, with:
#   FLEETSUITE_HOST=0.0.0.0 MESHTASTIC_MCP_TOKEN_FILE=~/.config/meshtastic-mcp/token \
#     ./scripts/install-launchd.sh
HOST_BIND="${FLEETSUITE_HOST:-127.0.0.1}"
TOKEN_FILE="${MESHTASTIC_MCP_TOKEN_FILE:-}"

if [[ "${1:-}" == "--uninstall" ]]; then
	launchctl bootout "$DOMAIN" "$DEST" 2>/dev/null || true
	rm -f "$DEST"
	echo "removed $DEST"
	exit 0
fi

if [[ "$(uname)" != "Darwin" ]]; then
	echo "launchd is macOS-only — on Linux use a systemd user unit instead" >&2
	exit 1
fi

if [[ ! "$HOST_BIND" =~ ^(127\..*|localhost|::1)$ ]]; then
	if [[ "$TOKEN_FILE" != /* || ! -f "$TOKEN_FILE" ]]; then
		echo "FLEETSUITE_HOST=$HOST_BIND can be reached from other machines, so set" >&2
		echo "MESHTASTIC_MCP_TOKEN_FILE to the absolute path of a 0600 file holding the bench token" >&2
		exit 1
	fi
	# FleetSuite exits at start on a token it refuses, and the supervisor reads repeated
	# exits as a crash loop and rolls the checkout back. Refuse the file here instead.
	PY="$ROOT/.venv/bin/python"
	if [[ -x $PY ]] && ! env -u MESHTASTIC_MCP_TOKEN MESHTASTIC_MCP_TOKEN_FILE="$TOKEN_FILE" "$PY" -c '
import sys
from meshtastic_mcp.serve import TokenConfigError, load_token
try:
    load_token()
except TokenConfigError as exc:
    sys.exit(f"FleetSuite would refuse the token: {exc}")'; then
		exit 1
	fi
fi

chmod +x "$ROOT/scripts/fleetsuite-supervisor.sh" "$ROOT/scripts/fleetsuite.sh"
mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"

sed -e "s|@ROOT@|$ROOT|g" -e "s|@HOME@|$HOME|g" -e "s|@FLEETSUITE_HOST@|$HOST_BIND|g" \
	-e "s|@TOKEN_FILE@|$TOKEN_FILE|g" \
	"$ROOT/scripts/com.meshtastic.fleetsuite.plist" >"$DEST"

# Re-bootstrap cleanly whether or not it was already loaded.
launchctl bootout "$DOMAIN" "$DEST" 2>/dev/null || true
launchctl bootstrap "$DOMAIN" "$DEST"

echo "installed: $DEST"
echo "logs:      $HOME/Library/Logs/fleetsuite.log"
echo "ui:        http://127.0.0.1:8766  (Nightly tab to enable the schedule)"
if [[ ! "$HOST_BIND" =~ ^(127\..*|localhost|::1)$ ]]; then
	echo "⚠  bound to $HOST_BIND — reachable on the LAN by anyone with the token in $TOKEN_FILE."
fi
