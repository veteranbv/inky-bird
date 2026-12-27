"""A documentation-only change skips Core quality, so ci.yml must run the tests that read docs."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from textwrap import dedent

import pytest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
JOBS = dict(
    re.findall(r"^  ([\w-]+):\n((?:(?:    .*)?\n)+)", WORKFLOW.split("\njobs:\n", 1)[1], re.M)
)
DOCS_ONLY = {
    "EVENT_NAME": "pull_request",
    "DETECT_RESULT": "success",
    "DOCS_ONLY": "true",
    "DOCS_TESTS_RESULT": "success",
    **{f"{job}_RUN": "false" for job in ("INSTALLER", "PYTHON_COMPAT", "BROWSER", "TLA")},
    **{
        f"{job}_RESULT": "skipped"
        for job in ("CORE", "COMPATIBILITY", "BROWSER", "TLA", "MATRIX", "MACOS_MATRIX")
    },
}


def _verdict(**results: str) -> bool:
    script = dedent(JOBS["quality"].split("        run: |\n", 1)[1])
    environment = {"PATH": "/usr/bin:/bin", **DOCS_ONLY, **results}
    return subprocess.run(["bash", "-c", script], env=environment, check=False).returncode == 0


def test_quality_waits_for_every_job() -> None:
    needs = re.search(r"^    needs:\n((?:      - .*\n)+)", JOBS["quality"], re.M)
    assert needs is not None
    assert set(re.findall(r"- ([\w-]+)", needs.group(1))) == set(JOBS) - {"quality"}


def test_a_docs_only_change_needs_the_documentation_tests() -> None:
    assert _verdict()
    for result in ("failure", "cancelled", "skipped", ""):
        assert not _verdict(DOCS_TESTS_RESULT=result)
    assert _verdict(DOCS_ONLY="false", CORE_RESULT="success", DOCS_TESTS_RESULT="skipped")
    assert not _verdict(DOCS_ONLY="false", DOCS_TESTS_RESULT="skipped")


def test_weekly_schedule_requires_formal_verification() -> None:
    schedule = {
        "EVENT_NAME": "schedule",
        "DOCS_ONLY": "",
        "DOCS_TESTS_RESULT": "skipped",
        "TLA_RUN": "true",
    }
    assert _verdict(**schedule, TLA_RESULT="success")
    for result in ("failure", "cancelled", "skipped", ""):
        assert not _verdict(**schedule, TLA_RESULT=result)
    assert not _verdict(**(schedule | {"TLA_RUN": ""}), TLA_RESULT="skipped")


def test_the_job_selects_the_marked_tests() -> None:
    job = JOBS["documentation-tests"]
    assert "    if: needs.detect-changes.outputs.docs_only == 'true'\n" in job
    find, run = job.rsplit("        run: ", 1)[1].split(" | ")
    assert run.strip() == "xargs uv run pytest -m reads_docs"
    files = subprocess.run(["bash", "-c", find], cwd=ROOT, capture_output=True, check=True)
    assert b"tests/test_documentation.py" in files.stdout.splitlines()


@pytest.mark.parametrize("path", ["README.md", "SECURITY.md", "docs/backup.md"])
def test_an_unmarked_test_cannot_read_documentation(path: str) -> None:
    with pytest.raises(AssertionError, match="reads_docs"):
        (ROOT / path).read_text()


def test_other_markdown_needs_no_marker(tmp_path: Path) -> None:
    (tmp_path / "README.md").write_text("x")
    assert (tmp_path / "README.md").read_text() == "x"
    assert (ROOT / "THIRD_PARTY_NOTICES.md").read_text()
