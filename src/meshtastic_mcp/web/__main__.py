# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""FleetSuite entrypoint: ``python -m meshtastic_mcp.web``, from a checkout.

Default: serve the API + built SPA on 127.0.0.1:8766 and open a pywebview
desktop window pointed at it. ``--browser`` serves only (no window) so you can
open it in any browser — also the mode used in headless/CI and by agents.
A ``--host`` other machines can reach needs the bench token (see docs/bench-setup.md).
"""

from __future__ import annotations

import argparse
import logging
import sys
import threading
import time

try:
    import fastapi  # noqa: F401  # probe: the app needs it at import time
    import uvicorn
except ImportError:
    sys.exit(
        "FleetSuite needs the web dependency group: start it with "
        "scripts/fleetsuite.sh, which installs it"
    )

HOST = "127.0.0.1"
PORT = 8766


def _serve(server: uvicorn.Server, errors: list[BaseException]) -> None:
    try:
        server.run()
    except BaseException as exc:  # BaseException: uvicorn exits bind failures via SystemExit
        errors.append(exc)


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m meshtastic_mcp.web", description=__doc__)
    parser.add_argument(
        "--browser",
        action="store_true",
        help="serve only (no desktop window) — open http://127.0.0.1:8766 yourself",
    )
    parser.add_argument("--host", default=HOST)
    parser.add_argument("--port", type=int, default=PORT)
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )

    from meshtastic_mcp.serve import TokenConfigError, load_token

    from .app import create_app
    from .guard import is_loopback

    try:
        token = None if is_loopback(args.host) else load_token()
    except TokenConfigError as exc:
        sys.exit(f"FleetSuite on {args.host} can be reached from other machines: {exc}")

    config = uvicorn.Config(
        create_app(token),
        host=args.host,
        port=args.port,
        log_level="info",
    )
    server = uvicorn.Server(config)

    if args.browser:
        server.run()
        return

    # Desktop window: run uvicorn on a background thread, open pywebview on the
    # main thread (some platforms require the GUI loop to own the main thread).
    try:
        import webview  # type: ignore
    except Exception:
        logging.warning("pywebview unavailable — falling back to --browser mode")
        server.run()
        return

    errors: list[BaseException] = []
    thread = threading.Thread(target=_serve, args=(server, errors), daemon=True)
    thread.start()

    # Wait for the server to bind before pointing the window at it.
    deadline = time.monotonic() + 15
    while not server.started and not errors and time.monotonic() < deadline:
        time.sleep(0.1)

    if errors:
        logging.error("server failed to start: %s", str(errors[0]) or repr(errors[0]))
        raise SystemExit(1)
    if not server.started:
        logging.error("server did not start within 15s")
        raise SystemExit(1)

    webview.create_window("FleetSuite", f"http://{args.host}:{args.port}", width=1400, height=900)
    webview.start()
    server.should_exit = True
    thread.join(timeout=5)


if __name__ == "__main__":
    main()
