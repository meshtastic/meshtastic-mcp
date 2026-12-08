# Hand-scored evals

A portable scoring set for how reliably an agent drives the MCP tool surface and the bundled `meshtastic-e2e` skill. The automated, bench-driven set is [`evals/`](../../evals/README.md).

- `canonical-tasks.md`: the task list, in two tiers. Tier 1 needs no device; Tier 2 needs a radio or the emulator lab.
- `tool-selection.csv`: `intent,expected_tool` rows for the `select` task. The agent maps each intent to a tool and the score is accuracy. `tests/unit/test_evals_dataset.py` fails when an `expected_tool` is not a registered tool.
- `results-template.csv`: copy per run; fill `result` with PASS, FAIL or PARTIAL, one row per task.
- `score.sh`: `.github/evals/score.sh results.csv` prints the pass rate overall and per category.
