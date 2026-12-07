"""End-to-end checks against the example tasks in examples/."""

from pathlib import Path

import pytest

from taskvet.checks import Status, vet
from taskvet.cli import main
from taskvet.task import Task, TaskError

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"


def statuses(name: str, runs: int = 5) -> dict[str, Status]:
    report = vet(Task.load(EXAMPLES / name), runs=runs)
    return {c.name: c.status for c in report.checks}


def test_good_task_passes_every_check():
    assert set(statuses("good").values()) == {Status.PASS}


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
    assert "not caught: grading.py:3: `>=` -> `>`" in mutation.details
    assert "not caught: grading.py:3: `50` -> `51`" in mutation.details
    assert report.ok  # a warning doesn't fail the task


def test_mutants_can_be_turned_off():
    report = vet(Task.load(EXAMPLES / "good"), runs=1, mutants=0)
    assert report.checks[-1].status is Status.SKIP
