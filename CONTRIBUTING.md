# Contributing

[AGENTS.md](AGENTS.md) holds the architecture, the rules, the steps for adding a tool and the gates to run before a PR. It applies to people as much as agents.

```bash
uv sync --extra test --extra dev
```

Touching the FleetSuite SPA? Also run `cd web-ui && npx vue-tsc --noEmit && npm run build`. The firmware tier needs `MESHTASTIC_FIRMWARE_ROOT`, and the hardware tiers need real radios; see [tests/README.md](tests/README.md).

- **Commits:** Conventional Commits, signed off with DCO (`git commit -s`).
- **License:** GPL-3.0-only. Every source file carries `SPDX-FileCopyrightText: Meshtastic contributors` and `SPDX-License-Identifier: GPL-3.0-only`; CI enforces it.
- **Dependencies:** a dependency that exists only on git goes in a `[dependency-groups]` group, never an extra. PyPI rejects a package whose metadata names a URL, and `uv build` in CI refuses one.

## Releasing

The version comes from the git tag (hatch-vcs). `server.json`'s checked-in version is a placeholder that `release.yml` overwrites from the tag.

1. In a PR, rename `## [Unreleased]` in `CHANGELOG.md` to `## [X.Y.Z] - YYYY-MM-DD` above a fresh empty `## [Unreleased]`, and merge it.
2. Tag that PR's merge commit and push the tag: `git tag -a vX.Y.Z -m vX.Y.Z <merge-sha> && git push origin vX.Y.Z`. `release.yml` builds, publishes to PyPI by trusted publishing, then creates the GitHub release and publishes `server.json` to the MCP Registry.
3. Check all three: the version on `https://pypi.org/project/meshtastic-mcp/`, the GitHub release, and `https://registry.modelcontextprotocol.io/v0/servers?search=io.github.meshtastic/meshtastic-mcp`.

A failed `publish-pypi` job means nothing shipped: the GitHub release and the Registry wait on it. Fix on the default branch, delete the remote tag (`git push origin :refs/tags/vX.Y.Z`) and tag the fix's merge commit with the same version. Once PyPI has accepted a version it never takes that version again, so after a successful publish, fix forward with a new version.
