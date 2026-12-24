"""run_tlc.py accepts both coverage footers TLC prints and reads only the final block."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "formal" / "tla" / "run_tlc.py"


def _load_runner() -> ModuleType:
    spec = importlib.util.spec_from_file_location("run_tlc", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


run_tlc = _load_runner()

FIRST_ACTIONS = (
    "<Init line 4, col 1 to line 4, col 4 of module Demo>: 1:1\n"
    "<Step line 5, col 1 to line 5, col 4 of module Demo>: 2:4\n"
)
FINAL_ACTIONS = FIRST_ACTIONS.replace("2:4", "3:7")
MID_RUN = f"The coverage statistics at 2026-01-01 00:01:00\n{FIRST_ACTIONS}End of statistics.\n"
FINAL = f"The coverage statistics at 2026-01-01 00:02:00\n{FINAL_ACTIONS}End of statistics.\n"
LONG_RUN_FOOTER = (
    "End of statistics (please note that for performance reasons large models\n"
    "are best checked with coverage and cost statistics disabled).\n"
)


@pytest.mark.parametrize(
    ("footer", "expected"),
    [
        ("End of statistics.\n", True),
        (LONG_RUN_FOOTER, True),  # what TLC prints once a run passes 300 seconds
        ("End of statistics\n", False),
        ("", False),
    ],
)
def test_both_tlc_footers_close_the_coverage_block(footer: str, expected: bool) -> None:
    head = f"{run_tlc.SUCCESS_BANNER}\n{run_tlc.COVERAGE_HEADER_PREFIX}now\n{FIRST_ACTIONS}"
    complete, actions, dead = run_tlc.parse_tlc_coverage(head + footer)
    assert complete is expected
    assert ([action.name for action in actions], dead) == (["Init", "Step"], ())


def test_a_mid_run_block_never_stands_in_for_the_final_one() -> None:
    completed = f"{MID_RUN}{run_tlc.SUCCESS_BANNER}\n"
    assert run_tlc.parse_tlc_coverage(completed) == (False, (), ())

    # The second case is a run that did not complete: the last block still counts.
    for output in (completed + FINAL, MID_RUN + FINAL):
        complete, actions, _ = run_tlc.parse_tlc_coverage(output)
        assert complete is True
        assert [action.total for action in actions] == [1, 7]
