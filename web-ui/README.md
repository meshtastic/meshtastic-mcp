# FleetSuite web UI

The Vue 3, Vite, Tailwind v4 and Pinia single-page app for the bench control plane: devices, cameras, builds, test runs and nightly reports. It talks to the FastAPI backend in `../src/meshtastic_mcp/web` over REST and one `/ws` WebSocket. Install the backend with `uv sync --group web`.

## Develop

```bash
./scripts/web-dev.sh      # from the repo root: backend and Vite dev server together, with HMR
```

Or by hand, in two terminals:

```bash
.venv/bin/python -m uvicorn meshtastic_mcp.web.app:create_app --factory --port 8766 --reload
cd web-ui && npm install && npm run dev      # proxies /api and /ws to :8766
```

## Build

```bash
npm run build      # emits into ../src/meshtastic_mcp/web/static (gitignored)
```

`scripts/fleetsuite.sh` then serves that build and the API on one port and opens a pywebview window; `--browser` serves only. The type check is `npx vue-tsc --noEmit`.

## Layout

- `stores/`: Pinia stores. `ws.ts` owns the WebSocket and dispatches topic-tagged frames; the others hydrate over REST and apply live deltas.
- `components/`: the panes and cards, for example `DeviceCard` (keyed by serial, so it follows a device across ports), `CameraFeed` and `TestDashboard`.
- `api/client.ts`: thin REST wrappers with relative URLs, so one build works behind pywebview and the dev proxy.

## macOS camera permission

`cv2.VideoCapture` inherits the launching process's Camera grant. Launched from a terminal, the first stream prompts for permission.
