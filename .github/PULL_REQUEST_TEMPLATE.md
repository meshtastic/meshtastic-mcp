## Summary

<!-- One sentence: what changed and why. -->

## Test plan

<!-- One sentence. Note any firmware, hardware or emulator tier you ran. -->

## Checklist

- [ ] Gates in AGENTS.md pass, with no new `ignore_errors` or `# noqa`
- [ ] New tools have `@meta(...)`, a toolset group and a `schemas.py` return type; destructive ones call `confirm.gate`
- [ ] Changed a tool or env var? Ran `meshtastic-mcp docs generate` and committed the output
- [ ] Skills name only tools a default session lists (no `legacy` names)
- [ ] Core changes import and run with no firmware checkout
- [ ] DCO sign-off (`git commit -s`)
