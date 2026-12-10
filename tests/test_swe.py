"""Tasks in the SWE-bench style: task.json, gold.patch and test.patch, with the code from a git clone."""

import json
import subprocess

import pytest

from taskvet import swe
from taskvet.checks import Status, vet
from taskvet.cli import load_task, main
from taskvet.task import TaskError

BUGGY = "def add(a, b):\n    return a - b\n\n\ndef name(s):\n    return s\n"
FIXED = BUGGY.replace("a - b", "a + b")
OLD_TESTS = (
    "import pytest\nfrom calc import add, name\n\n\ndef test_zero():\n    assert add(0, 0) == 0\n\n\n"
    '@pytest.mark.parametrize("s", ["a b", "x\\ny"])\ndef test_name(s):\n    assert name(s) == s\n'
)
NEW_TESTS = OLD_TESTS + "\n\ndef test_add():\n    assert add(2, 3) == 5\n"
F2P = ["tests/test_calc.py::test_add"]
P2P = ["tests/test_calc.py::test_zero", "tests/test_calc.py::test_name[a b]", "tests/test_calc.py::test_name[x\\ny]"]


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


def patch(repo, path, content):
    """The patch that changes ``path`` to ``content``, leaving the clone as it was."""
    (repo / path).write_text(content)
    diff = git(repo, "diff")
    git(repo, "checkout", "--", path)
    return diff


@pytest.fixture
def bench(tmp_path):
    """bench/repo, a git clone, and bench/tasks/add, a task at its first commit."""
    repo = tmp_path / "bench" / "repo"
    (repo / "src" / "calc").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "src" / "calc" / "__init__.py").write_text(BUGGY)
    (repo / "tests" / "test_calc.py").write_text(OLD_TESTS)
    git(repo, "init", "-q")
    git(repo, "add", ".")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "start")
    task = tmp_path / "bench" / "tasks" / "add"
    task.mkdir(parents=True)
    spec = {"base_commit": git(repo, "rev-parse", "HEAD").strip(), "fail_to_pass": F2P, "pass_to_pass": P2P}
    (task / "task.json").write_text(json.dumps(spec))
    (task / "gold.patch").write_text(patch(repo, "src/calc/__init__.py", FIXED))
    (task / "test.patch").write_text(patch(repo, "tests/test_calc.py", NEW_TESTS))
    (task / "problem.md").write_text("add() subtracts instead of adding.\n")
    return task


def test_a_swe_task_is_read_and_checked_without_docker(bench):
    task = load_task(str(bench))
    assert swe.is_swe_task(bench)
    assert (task.repo_dir / "src/calc/__init__.py").read_text() == BUGGY
    assert [p.relative_to(task.solution_dir).as_posix() for p in task.solution_dir.rglob("*.py")] == ["src/calc/__init__.py"]
    assert (task.tests_dir / "tests/test_calc.py").read_text() == NEW_TESTS
    report = vet(task, runs=1, mutants=5)
    result = {c.name: c.status for c in report.checks}
    assert result["Hidden tests are not in the starting repo"] is Status.PASS
    assert result["Reference solution passes"] is Status.PASS
    assert result["Tests fail without the solution"] is Status.PASS
    assert result["Tests check the change (fail -> pass)"] is Status.PASS


def test_only_the_listed_tests_decide(bench):
    """A test outside fail_to_pass and pass_to_pass may fail without failing the run, as in SWE-bench."""
    spec = json.loads((bench / "task.json").read_text())
    spec["pass_to_pass"] = P2P[:1]
    (bench / "task.json").write_text(json.dumps(spec))
    broken = NEW_TESTS.replace("assert name(s) == s", "assert False")
    repo = bench.parent.parent / "repo"
    (bench / "test.patch").write_text(patch(repo, "tests/test_calc.py", broken))
    report = vet(load_task(str(bench)), runs=1, mutants=0)
    assert {c.name: c.status for c in report.checks}["Reference solution passes"] is Status.PASS


def test_lists_stored_as_json_text_are_read(bench):
    spec = json.loads((bench / "task.json").read_text())
    spec["fail_to_pass"], spec["pass_to_pass"] = json.dumps(F2P), json.dumps(P2P)
    (bench / "task.json").write_text(json.dumps(spec))
    assert "test_add" in load_task(str(bench)).test_command


def test_the_clone_can_be_given(bench, tmp_path):
    moved = tmp_path / "elsewhere"
    (bench.parent.parent / "repo").rename(moved)
    with pytest.raises(TaskError, match="--repo PATH"):
        load_task(str(bench))
    assert load_task(str(bench), repo=str(moved)).repo_dir.joinpath("src/calc/__init__.py").is_file()
    with pytest.raises(TaskError, match="not a git clone"):
        load_task(str(bench), repo=str(tmp_path))


def test_a_patch_that_deletes_files_is_refused(bench):
    repo = bench.parent.parent / "repo"
    (repo / "src/calc/__init__.py").unlink()
    (bench / "gold.patch").write_text(git(repo, "diff"))
    git(repo, "checkout", "--", ".")
    with pytest.raises(TaskError, match="deletes src/calc/__init__.py"):
        load_task(str(bench))


def test_an_unknown_commit_is_reported(bench):
    spec = json.loads((bench / "task.json").read_text())
    spec["base_commit"] = "0" * 40
    (bench / "task.json").write_text(json.dumps(spec))
    with pytest.raises(TaskError, match="git archive failed"):
        load_task(str(bench))


def test_repo_is_only_for_swe_tasks(tmp_path):
    with pytest.raises(TaskError, match="--repo is only for"):
        load_task(str(tmp_path), repo=str(tmp_path))


def test_check_writes_a_short_report_per_task(bench, tmp_path, capsys):
    out = tmp_path / "reports"
    code = main(["check", str(bench), "--runs", "1", "--mutants", "3", "--report", str(out)])
    text = (out / "add.md").read_text()
    assert text.startswith("# taskvet: add\n")
    assert "| ✓ PASS | Reference solution passes |" in text
    assert "1 fail_to_pass and 3 pass_to_pass tests" in text
    assert code in (0, 1)
    assert "taskvet: add" in capsys.readouterr().out


def test_one_line_per_task_names_where_the_problems_are(bench, capsys):
    from types import SimpleNamespace

    from taskvet.checks import CheckResult, Report
    from taskvet.cli import one_line

    task = SimpleNamespace(name="click-3484")
    parts = CheckResult(
        "Tests need every part of the solution",
        Status.WARN,
        "the tests fail without 2 of 3 part(s)",
        ["can be left out: src/click/core.py:2662 (code that the solution deletes)", "    - x = 1"],
    )
    bugs = CheckResult(
        "Tests catch small bugs in the solution",
        Status.FAIL,
        "0 of 3 planted bugs caught",
        ["not caught: src/click/testing.py:356: `a` -> `b`", "not caught: src/click/testing.py:368: `c` -> `d`"],
    )
    fine = CheckResult("Reference solution passes", Status.PASS, "15 tests pass")
    assert one_line(Report(task, 1, [fine, parts])) == "click-3484  1 warning: core.py:2662 can be left out"
    assert one_line(Report(task, 1, [fine, bugs, parts])) == (
        "click-3484  1 failed, 1 warning: testing.py:356 bug not caught (+1 more); core.py:2662 can be left out"
    )
    assert one_line(Report(task, 1, [fine])) == "click-3484  ok"

    assert main(["check", str(bench), "--runs", "1", "--mutants", "3", "--short"]) in (0, 1)
    assert capsys.readouterr().out.startswith("add  ")


def test_a_missing_pytest_is_explained(bench, monkeypatch):
    import importlib.util

    real = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a: None if name == "pytest" else real(name, *a))
    with pytest.raises(TaskError, match="pip install taskvet pytest"):
        load_task(str(bench))
