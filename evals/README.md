# evals

A fixed task set that scores the MCP server the way an agent uses it: each task gives `claude -p` a prompt with only this server's tools, then grades the final answer and the tool calls. It needs a bench for the hardware tasks. The portable [`.github/evals/`](../.github/evals/README.md) dataset is a separate, hand-scored set.

`tasks.json` splits its tasks into `dev` and `holdout`. Tune the tools against `dev` and run `holdout` to check the tuning did not overfit. Each task has a prompt and a `check` on the agent's final answer. A task that changes a radio adds a `verify` command that reads it back and a `teardown` that restores it. A `setup` command runs before the agent, for a precondition such as another holder's lease; its `teardown` runs even when setup fails. A check fails an answer whose opening paragraph admits failure ("I couldn't find it"); the same words in a side note further down do not. `check.forbid_tools` fails a run that called a matching tool, by bare name, so a task can require the one-call path.

| `risk` | Runs when |
| --- | --- |
| `read-only` | always |
| `mutating` | `--allow-mutating` (changes config, reboots, injects) |
| `destructive` | `--allow-destructive` (flashes or recovers a board) |

Build and install tasks need the `firmware` toolset (`MESHTASTIC_MCP_TOOLSETS=all`) and `MESHTASTIC_FIRMWARE_ROOT` in the server's environment. `leased-radio-respected` needs `mcp_python` in `devices.json`: the interpreter that imports this package on the bench host. Two tasks have weak checks (`boot-panic-in-logs`, `waypoint-in-replay-sim`): they score tool use and errors, not correctness, and their `notes` say so.

## Running

```bash
python -m evals.runner --list
python -m evals.runner --devices devices.json --mcp-config bench.mcp.json --label mine
python -m evals.runner --devices devices.json --mcp-config bench.mcp.json --label mine --split all --allow-mutating
```

`--split` is `dev` (default), `holdout` or `all`. `--repeat N` runs every chosen task N times; `per_task` in the report gives each task's pass rate, so a flip between runs shows as a rate below 1. `--max-turns` caps each task.

`devices.json` names the radios and ports the prompts use; copy `devices.example.json`. Resolve ports by `/dev/serial/by-id/`, and check for other sessions' servers first: the bench is shared. The runner sets `MESHTASTIC_MCP_STANDALONE=1`, so the server in `--mcp-config` runs as its own process instead of bridging to the bench's `serve`, and for the run it is a second owner of the radios.

The runner records pass or fail, tool calls by name, tool errors, tokens, cost, turns and wall time. Results go to `evals/results/<label>-<UTC stamp>.json` (not committed), one file per invocation, with the first 2,000 characters of each answer so a failed check can be judged by hand.

## Baseline

`baseline.json` is a one-run-per-task result from the bench. Its `run` block names the server build, bench and date, and its `skipped` list names the tasks not run. A task can pass in one run and fail the next, so compare a change against the baseline task by task and rerun a task before calling a single flip a regression.
