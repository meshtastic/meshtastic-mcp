#!/usr/bin/env python3
# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml>=6"]
# ///
"""Validate bundled SKILL.md files against the Agent Skills spec.

Rules (https://agentskills.io/specification):
  - frontmatter present, terminated (`---` … `---`) and a valid YAML mapping
  - name: required; `^[a-z0-9]+(-[a-z0-9]+)*$`; <=64 chars; equals its folder name
  - description: required; <=1024 chars
  - no '<' or '>' anywhere in frontmatter (prompt-injection guard)

Run with `uv run --script scripts/validate_skills.py`.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import yaml

NAME_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
SKILLS_DIR = Path(__file__).resolve().parent.parent / "src" / "meshtastic_mcp" / "skills"


def frontmatter(text: str) -> str | None:
    if not text.startswith("---"):
        return None
    end = text.find("\n---", 3)
    return text[text.find("\n", 3) + 1 : end] if end != -1 else None


def check(skill: Path) -> list[str]:
    fm = frontmatter(skill.read_text())
    if fm is None:
        return ["missing or unterminated YAML frontmatter"]
    errs: list[str] = []
    if "<" in fm or ">" in fm:
        errs.append("frontmatter contains '<' or '>' (prompt-injection risk)")
    try:
        fields = yaml.safe_load(fm)
    except yaml.YAMLError as exc:
        return [*errs, f"frontmatter is not valid YAML: {' '.join(str(exc).split())}"]
    if not isinstance(fields, dict):
        return [*errs, "frontmatter is not a YAML mapping"]
    name = fields.get("name")
    if not isinstance(name, str) or not name:
        errs.append("missing 'name'")
    else:
        if len(name) > 64:
            errs.append(f"name is {len(name)} chars (>64)")
        if not NAME_RE.match(name):
            errs.append(f"name '{name}' must match {NAME_RE.pattern}")
        if name != skill.parent.name:
            errs.append(f"name '{name}' != folder '{skill.parent.name}'")
    desc = fields.get("description")
    if not isinstance(desc, str) or not desc:
        errs.append("missing 'description'")
    elif len(desc) > 1024:
        errs.append(f"description is {len(desc)} chars (>1024)")
    return errs


def _self_test() -> int:
    import tempfile

    with tempfile.TemporaryDirectory() as d:
        bad = Path(d) / "Bad_Name" / "SKILL.md"
        bad.parent.mkdir()
        bad.write_text("---\nname: Bad_Name\ndescription: has <angle> brackets\n---\nbody\n")
        errs = check(bad)
        assert any("must match" in e for e in errs), errs  # bad name chars
        assert any("'<' or '>'" in e for e in errs), errs  # angle brackets
        bad.write_text("---\nname: Bad_Name\ndescription: the org: which repos\n---\nbody\n")
        assert any("not valid YAML" in e for e in check(bad)), check(bad)
        good = Path(d) / "good-skill" / "SKILL.md"
        good.parent.mkdir()
        good.write_text("---\nname: good-skill\ndescription: fine\n---\nbody\n")
        assert check(good) == [], check(good)
    print("self-test ok")
    return 0


def main() -> int:
    if "--self-test" in sys.argv:
        return _self_test()
    skills = sorted(SKILLS_DIR.glob("*/SKILL.md"))
    if not skills:
        print(f"no SKILL.md found under {SKILLS_DIR}", file=sys.stderr)
        return 1
    failed = False
    for s in skills:
        errs = check(s)
        rel = s.relative_to(SKILLS_DIR.parent)
        if errs:
            failed = True
            print(f"FAIL {rel}")
            print("\n".join(f"  - {e}" for e in errs))
        else:
            print(f"ok   {rel}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
