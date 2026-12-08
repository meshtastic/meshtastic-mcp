# Journey-driven UI (the self-healing app plane)

Hardcoded tap coordinates and exact label matches break on every app redesign. A journey is a natural-language UI test the agent executes against the live accessibility tree, deciding each tap from the goal. The device plane (the `send`/`wait_for`/`query` tools or a `sim` session) stays the deterministic oracle.

A journey is an ordered list of `<action>` elements the agent performs and verifies one at a time. The XML grammar and the Android CLI's evaluation contract are in the `android-cli` skill's `references/journeys.md`. The same XML drives iOS when the agent reads `app_view(platform="ios", action="ui_dump")` and acts with `app(platform="ios", ...)`.

Shipped journeys, in `references/journeys/`:
- `inbound.journey.xml`: connect over TCP, open the Primary Channel, verify the token bubble.
- `outbound.journey.xml`: compose and send from the app (assert wire truth on the device plane).
- `node-sync.journey.xml`: a node appears in the app's node list.

## Run a journey

1. Bring the device plane up first (`emulator-lab.md`, or `sim`) and note the DUT TCP port. It is the stimulus and the oracle.
2. Execute each `<action>` in order. For each: dump the UI (`app_view(action="ui_dump")`), find the element by its semantic label, act with `app` (`tap` by `selector`), then verify the action's postcondition. If an element is genuinely absent the journey fails; do not improvise around it.
3. Dismiss permission and onboarding dialogs whenever they appear; they are not journey steps. They can show up mid-flow, including during the first 30 s of mesh startup. On a debug build `app(action="launch", address=...)` skips onboarding and the connect confirmation.
4. Where a journey says "the token", use a fresh `E2E-<epoch>` and keep both planes agreed on it.
5. Emit `LOOP <name> <PASS|FAIL> token=... latency=...` exactly as the loop references do.

## Android journeys with Artemis

For Android, hand the journey to Artemis (`google/artemis`, MCP server `artemis`) instead of running the loop inline. It reads the live tree, decides each tap from the goal, and keeps screenshots and UI dumps out of your context. Apple and desktop run the inline loop; the journey XML stays the shared source.

```text
mobile_run_task(
  task_desc          = <the journey's <action> list, one numbered line each, plus the token>,
  model              = "Flash",
  locked_app_package = "com.geeksville.mesh.fdroid.debug",
  device_serial      = "<phone serial>",
)
```

- Use `Flash`. A measured run of this journey took 3 LLM calls and about 24k prompt tokens on Flash against 97 calls and 1.7M tokens on Pro, for the same app steps. `expected_output_desc` is Pro-only and ignored on Flash.
- Poll `mobile_manage_task` at least once a minute (mobile tasks stall silently) and read `stderr_log` on failure.
- `locked_app_package` auto-launches the package, so bring the device plane up first.
- Artemis is Android-only and routes around a missing element rather than failing, so a journey run this way stops detecting UI regressions. The scripted CI helpers stay the regression path.

Artemis drives; the device plane decides. Never take Artemis's verdict as the journey's verdict: its checker counts `inconclusive` as a release, so a run can report success when it could not observe the thing it was checking. Treat `report_task_status`, `output.md` and every checker verdict as a hint, and compute the `LOOP` line from the device plane (`wait_for`, `query`, `inspect`) as for any run.

Per journey:
- `outbound`: a clean handoff. Every step is app-side and the device plane checks the self-report against the wire.
- `inbound` and `node-sync`: the stimulus must land after the app is connected, and `mobile_run_task` is one-shot and cannot wait for a signal. Do not inject first and hope it is buffered. Make the journey's last action a bounded wait for the token, start the task, watch `sim_status` for `connected: true` with a client, and inject only then, while Artemis sits in that final wait. `node-sync.journey.xml` allows seeding before or during the journey; the `connected` check is what makes "before" safe.

## When to script instead

CI without an agent in the loop (the `android-e2e` and `apple-e2e` jobs) uses the scripted helpers for determinism. Journeys are for agent-driven runs (local development, triage, exploration) and as the readable spec the scripts implement. The journey is the intent; the script is one frozen execution of it.
