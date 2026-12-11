"""End-to-end checks against the example tasks in examples/."""

import re
import shutil
from pathlib import Path

import pytest

from taskvet.checks import Status, vet
from taskvet.cli import main
from taskvet.task import Task, TaskError


def _plain(lines):
    """Details without the [id] used to mark a warning as checked."""
    return [re.sub(r"  \[[0-9a-f]{8}\]$", "", line) for line in lines]


EXAMPLES = Path(__file__).resolve().parent.parent / "examples"


def statuses(name: str, runs: int = 5) -> dict[str, Status]:
    report = vet(Task.load(EXAMPLES / name), runs=runs)
    return {c.name: c.status for c in report.checks}


def test_good_task_passes_every_check():
    result = statuses("good")
    assert result.pop("Files the instruction names are there") is Status.SKIP  # it has no instruction.md
    assert set(result.values()) == {Status.PASS}


def test_tests_that_pass_without_the_fix_are_caught():
    result = statuses("tests-pass-without-fix")
    assert result["Tests fail without the solution"] is Status.FAIL
    assert result["Tests check the change (fail -> pass)"] is Status.FAIL
    assert result["Reference solution passes"] is Status.PASS


def test_order_dependent_test_is_reported_as_flaky():
    # The runs use hash seeds 0..7, which give this test different outcomes
    assert statuses("flaky", runs=8)["Results are stable across runs"] is Status.FAIL


def test_hidden_tests_copied_into_the_repo_are_caught():
    assert statuses("leaked-tests")["Hidden tests are not in the starting repo"] is Status.FAIL


def test_single_run_skips_the_stability_check():
    assert statuses("good", runs=1)["Results are stable across runs"] is Status.SKIP


def test_cli_exit_codes(capsys):
    assert main(["check", str(EXAMPLES / "good"), "--runs", "2"]) == 0
    assert main(["check", str(EXAMPLES / "tests-pass-without-fix"), "--runs", "2"]) == 1
    assert "no test goes from failing to passing" in capsys.readouterr().out


def test_missing_task_toml_is_an_error(tmp_path):
    with pytest.raises(TaskError):
        Task.load(tmp_path)
    assert main(["check", str(tmp_path)]) == 2


def test_untested_boundary_is_reported_by_the_mutation_check():
    report = vet(Task.load(EXAMPLES / "weak-boundary-test"), runs=1)
    mutation = report.checks[-1]
    assert mutation.status is Status.WARN
    assert "4 of 6 planted bugs caught" in mutation.summary
    assert "not caught: grading.py:3: `>=` -> `>`, `50` -> `51`" in _plain(mutation.details)
    assert report.ok  # a warning doesn't fail the task


def test_a_warning_marked_as_checked_stays_quiet_until_its_code_changes(tmp_path):
    task = tmp_path / "task"
    shutil.copytree(EXAMPLES / "weak-boundary-test", task)
    first = vet(Task.load(task), runs=1).checks[-1]
    ids = [m.group(1) for m in map(re.compile(r"not caught: .*  \[([0-9a-f]{8})\]$").match, first.details) if m]
    assert first.status is Status.WARN and ids

    (task / "taskvet-checked.txt").write_text(f"# harmless, checked by hand\n{ids[0].upper()}  grading.py:3\n" + "".join(f"{i}\n" for i in ids[1:]))
    quiet = vet(Task.load(task), runs=1).checks[-1]
    assert quiet.status is Status.PASS
    assert quiet.summary == "4 of 6 planted bugs caught, 2 marked as checked"
    assert not any(d.startswith("not caught") for d in quiet.details)
    assert any("marked as checked in taskvet-checked.txt" in d for d in quiet.details)

    solution = next((task / "solution").rglob("grading.py"))
    solution.write_text(solution.read_text().replace(">= 50", ">=  50"))  # same logic, but the line changed
    again = vet(Task.load(task), runs=1).checks[-1]
    assert again.status is Status.WARN
    assert any(d.startswith("not caught: grading.py:3") for d in again.details)


def test_a_surviving_bug_comes_with_an_input_that_shows_it():
    mutation = vet(Task.load(EXAMPLES / "weak-boundary-test"), runs=1).checks[-1]
    assert mutation.summary == "4 of 6 planted bugs caught; 2 of the 2 missed shown to give a wrong result"
    at = mutation.details.index("    shown wrong by: grade(50)  (from test_high_score_passes)")
    assert mutation.details[at + 1 : at + 3] == ["        reference: 'pass'", "        with `>=` -> `>`: 'fail'"]
    assert "for one shown wrong, a test with that input catches it" in mutation.details


def test_looking_for_proof_can_be_turned_off():
    mutation = vet(Task.load(EXAMPLES / "weak-boundary-test"), runs=1, proof=False).checks[-1]
    assert mutation.summary == "4 of 6 planted bugs caught"
    assert not any("shown wrong" in d or "check by hand" in d for d in mutation.details)


def test_mutants_can_be_turned_off():
    report = vet(Task.load(EXAMPLES / "good"), runs=1, mutants=0)
    assert report.checks[-1].status is Status.SKIP
