import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / ".agents/skills/verify-inky-bird-formal/SKILL.md"


@pytest.mark.reads_docs
def test_formal_skill_lists_invariants_for_each_model() -> None:
    skill = SKILL.read_text(encoding="utf-8")
    configs = sorted((ROOT / "formal/tla").glob("*.cfg"))
    assert configs, "No TLC configs found"
    for cfg in configs:
        text = re.sub(r"\\\*.*", "", cfg.read_text(encoding="utf-8"))
        # TLC accepts both INVARIANT Foo and multiline INVARIANTS sections.
        invariants: set[str] = set()
        reading = False
        for token in text.split():
            if token in {"INVARIANT", "INVARIANTS"}:
                reading = True
            elif token in {
                "INIT",
                "NEXT",
                "SPECIFICATION",
                "CONSTANT",
                "CONSTANTS",
                "PROPERTY",
                "PROPERTIES",
                "CONSTRAINT",
                "CONSTRAINTS",
                "ACTION_CONSTRAINT",
                "ACTION_CONSTRAINTS",
                "SYMMETRY",
                "VIEW",
                "CHECK_DEADLOCK",
                "ALIAS",
                "POSTCONDITION",
            }:
                reading = False
            elif reading:
                invariants.add(token)
        assert invariants, f"No invariants found in {cfg.name}"
        prefix = f"| `{cfg.stem}.tla`"
        rows = [line for line in skill.splitlines() if line.startswith(prefix)]
        assert len(rows) == 1, f"Expected one row for {cfg.stem} in {SKILL.name}"
        documented = set(re.findall(r"`([^`]+)`", rows[0].split("|")[3]))
        missing = invariants - documented
        assert not missing, f"{cfg.name} missing from {SKILL.name}: {sorted(missing)}"
