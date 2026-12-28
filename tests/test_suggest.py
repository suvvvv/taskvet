"""Tests that taskvet suggests for the wrong solutions the task's tests miss (--suggest-tests)."""

import ast
import json
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from test_compare import write
from test_harbor import needs_docker

from taskvet import __version__
from taskvet.cli import main
from taskvet.compare import Case
from taskvet.suggest import Unwritable, _slug, write_test

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"


def made(body: str, reference: tuple[str, ...], until: int = 0, names: set[str] = frozenset()) -> str:
    """The test written from a version of a test whose body is ``body``, on which the reference showed ``reference``."""
    code = "def test_a():\n" + "".join(f"    {line}\n" for line in body.splitlines())
    case = Case("tests/test_app.py", "", "test_a", None, code, "50", reference, ())
    function, _ = write_test(case, "test_a_with_50", until, names)
    return ast.unparse(function)


# How a value is checked


def test_a_literal_is_compared_as_a_value():
    assert made("_taskvet_show(grade(50))", ("'pass'",)) == "def test_a_with_50():\n    assert grade(50) == 'pass'"
    assert "assert f() == {'a': [1, 2]}" in made("_taskvet_show(f())", ("{'a': [1, 2]}",))


def test_true_false_and_none_are_compared_with_is():
    assert "assert ok('k') is True" in made("_taskvet_show(ok('k'))", ("True",))
    assert "assert find(2) is None" in made("_taskvet_show(find(2))", ("None",))


def test_numbers_with_a_fraction_are_compared_roughly():
    assert "assert third(1) == pytest.approx(0.333333333)" in made("_taskvet_show(third(1))", ("0.333333333",))
    assert "== pytest.approx([0.5, 2])" in made("_taskvet_show(f())", ("[0.5, 2]",))
    assert "assert f() == [0.5, 'a']" in made("_taskvet_show(f())", ("[0.5, 'a']",))


def test_an_error_is_checked_with_pytest_raises():
    code = made("with _taskvet_raises():\n    parse('')", ("raises ValueError",))
    assert "with pytest.raises(ValueError):\n        parse('')" in code
    named = made("with _taskvet_raises():\n    parse('')", ("raises BadInput",), names={"BadInput"})
    assert "with pytest.raises(BadInput):" in named
    unknown = made("with _taskvet_raises():\n    parse('')", ("raises BadInput",))
    assert "with pytest.raises(Exception) as raised:" in unknown
    assert "assert type(raised.value).__name__ == 'BadInput'" in unknown


def test_no_error_where_the_test_expected_one_means_the_call_is_made_plainly():
    assert made("with _taskvet_raises():\n    parse('1')", ("raises nothing",)).endswith("\n    parse('1')")


def test_anything_else_is_compared_by_its_repr():
    assert "assert repr(p()) == 'Point(x=1, y=2)'" in made("_taskvet_show(p())", ("Point(x=1, y=2)",))


def test_values_that_change_every_time_or_are_too_long_are_not_written():
    with pytest.raises(Unwritable, match="prints differently"):
        made("_taskvet_show(f())", ("<A object at 0x>",))
    with pytest.raises(Unwritable, match="too long"):
        made("_taskvet_show(f())", (repr("x" * 400),))


# Which checks are kept


def test_the_test_stops_at_the_value_that_shows_the_difference():
    body = "x = make()\n_taskvet_show(x.a)\n_taskvet_show(x.b)\n_taskvet_show(x.c)\nx.close()"
    assert made(body, ("1", "2", "3"), until=1).splitlines()[1:] == ["    x = make()", "    assert x.a == 1", "    assert x.b == 2"]


def test_a_difference_after_the_last_value_keeps_everything():
    body = "_taskvet_show(f())\nfinish()"
    assert made(body, ("1",), until=1).splitlines()[1:] == ["    assert f() == 1", "    finish()"]


def test_a_value_before_the_difference_that_cant_be_written_is_still_used():
    assert made("_taskvet_show(f())\n_taskvet_show(g())", ("<A object at 0x>", "2"), until=1).splitlines()[1:] == [
        "    f()",
        "    assert g() == 2",
    ]


def test_checks_in_with_blocks_are_kept_but_not_in_loops():
    assert "with patch('a.b'):\n        assert f() == 1" in made("with patch('a.b'):\n    _taskvet_show(f())", ("1",))
    with pytest.raises(Unwritable, match="loop"):
        made("for x in [1, 2]:\n    _taskvet_show(f(x))", ("1", "2"))


def test_a_name_for_each_value():
    assert [_slug(v) for v in ["'k_live_1'", "''", "50", "-1", "[]", "' Grace '", "f(x)"]] == [
        "k_live_1", "empty", "50", "minus_1", "empty", "grace", "f_x",
    ]  # fmt: skip


# With a task


def _pytest(folder: Path, test: Path) -> int:
    shutil.copy(test, folder / "tests")
    command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", f"tests/{test.name}"]
    return subprocess.run(command, cwd=folder, capture_output=True).returncode


def test_the_suggested_test_passes_with_the_reference_and_fails_with_the_survivors(tmp_path, capsys):
    task = EXAMPLES / "weak-boundary-test"
    assert main(["check", str(task), "--runs", "1", "--suggest-tests", str(tmp_path / "out")]) == 0
    out, err = capsys.readouterr()
    name = "test_taskvet_grade_weak_boundary_test.py"
    assert f"suggested test: {name}::test_high_score_passes_with_50" in out
    assert f"suggested tests: 1 in {name}" in out
    assert f"wrote {tmp_path / 'out' / name} (1 test)" in err
    assert out.splitlines()[0] == "taskvet: grade-weak-boundary-test (1 runs per variant)"
    assert out.splitlines()[-1] == "0 failed, 1 warning(s)"

    test = tmp_path / "out" / name
    text = test.read_text()
    assert text.count("def test_") == 1  # one input shows both survivors
    assert "# catches: grading.py:3 >= -> > (taskvet [" in text and "# catches: grading.py:3 50 -> 51 (taskvet [" in text
    assert "from grading import grade\n" in text and "assert grade(50) == 'pass'" in text

    for wrong, fails in [(None, False), ("score > 50", True), ("score >= 51", True)]:
        folder = tmp_path / str(wrong)
        shutil.copytree(task / "repo", folder)
        shutil.copytree(task / "solution", folder, dirs_exist_ok=True)
        shutil.copytree(task / "tests", folder / "tests")
        if wrong:
            (folder / "grading.py").write_text((folder / "grading.py").read_text().replace("score >= 50", wrong))
        assert _pytest(folder, test) == (1 if fails else 0)


def test_the_tests_are_in_the_json_and_the_markdown_reports(tmp_path, capsys):
    task = str(EXAMPLES / "weak-boundary-test")
    main(["check", task, "--runs", "1", "--json", "--suggest-tests", str(tmp_path), "--report", str(tmp_path / "md")])
    [report] = json.loads(capsys.readouterr().out)
    [found] = [t for c in report["checks"] for t in c.get("suggested_tests", [])]
    assert found["name"] == "test_high_score_passes_with_50" and len(found["catches"]) == 2
    assert found["code"].endswith("def test_high_score_passes_with_50():\n    assert grade(50) == 'pass'")
    assert report["suggested_test_files"][found["file"]] == (tmp_path / found["file"]).read_text()
    markdown = (tmp_path / "md" / "grade-weak-boundary-test.md").read_text()
    assert f"## Suggested tests: {found['file']}" in markdown and "assert grade(50) == 'pass'" in markdown


def test_without_the_option_nothing_changes(tmp_path, capsys):
    assert main(["check", str(EXAMPLES / "weak-boundary-test"), "--runs", "1", "--json"]) == 0
    [report] = json.loads(capsys.readouterr().out)
    assert "suggested_test_files" not in report and not any("suggested_tests" in c for c in report["checks"])
    assert main(["check", str(EXAMPLES / "weak-boundary-test"), "--no-proof", "--suggest-tests", str(tmp_path)]) == 2


@pytest.fixture
def task(tmp_path):
    def make(test: str, solution: str) -> Path:
        files = {"task.toml": 'test_command = "python -m pytest -q tests"', "repo/app.py": "", "solution/app.py": solution}
        return write(tmp_path / "task", {**files, "tests/test_app.py": test})

    return make


def test_a_test_in_a_class_keeps_the_class_and_what_it_needs(task, tmp_path, capsys):
    test = (
        '"""Tests."""\nimport os\nimport unittest\nfrom app import clamp\n\nSCALE = 1\n\ndef unused():\n    return os.sep\n\n'
        "class T(unittest.TestCase):\n    def setUp(self):\n        self.f = lambda x: clamp(x) * SCALE\n\n"
        "    def test(self):\n        self.assertEqual(self.f(3), 3)\n        self.assertEqual(self.f(20), 10)\n"
    )
    root = task(test, "def clamp(x):\n    if x > 10:\n        return 10\n    return x\n")
    main(["check", str(root), "--runs", "1", "--suggest-tests", str(tmp_path / "out")])
    assert "suggested test: test_taskvet_task.py::test_with_11" in capsys.readouterr().out
    text = (tmp_path / "out" / "test_taskvet_task.py").read_text()
    assert "import unittest\nfrom app import clamp\nSCALE = 1\n" in text
    assert "class T(unittest.TestCase):\n    def setUp(self):\n        self.f = lambda x: clamp(x) * SCALE\n" in text
    assert "    # catches: app.py:2 10 -> 11 (taskvet [" in text
    assert text.endswith("    def test_with_11(self):\n        assert self.f(11) == 10\n")
    assert "Tests." not in text and "unused" not in text and "import os" not in text


def test_a_test_that_fails_with_the_reference_is_dropped(task, tmp_path, capsys):
    """The reference returns an object that prints like 1 but isn't 1, so the test taskvet writes can't pass."""
    one = "class One:\n    def __repr__(self):\n        return '1'\n\n"
    solution = one + "def f(x):\n    if x >= 5:\n        return One()\n    return 0\n"
    root = task("from app import f\n\ndef test():\n    assert f(0) == 0\n    assert repr(f(9)) == '1'\n", solution)
    main(["check", str(root), "--runs", "1", "--suggest-tests", str(tmp_path / "out")])
    out, err = capsys.readouterr()
    assert "no test suggested: it failed with the reference solution" in out
    assert "suggested test:" not in out and "no tests to suggest" in err


# Where the tests go

CLAMP = "def clamp(x):\n    if x > 10:\n        return 10\n    return x\n"


def clamp_task(tmp_path: Path, test: str, command: str) -> Path:
    files = {"task.toml": f"test_command = {json.dumps(command)}", "repo/app.py": "", "solution/app.py": CLAMP}
    return write(tmp_path / "task", {**files, "tests/test_app.py": test})


def test_the_tests_are_to_be_copied_into_the_file_they_were_made_from(tmp_path, capsys):
    """This task's test command runs only the file it names, as a Harbor task's test.sh often does, so a file of
    their own next to it doesn't run. Copied into that file, as the header says, the test catches the survivor."""
    test = "from app import clamp\n\n\ndef test_clamp():\n    assert clamp(3) == 3\n    assert clamp(20) == 10\n"
    command = ["-m", "pytest", "-q", "-p", "no:cacheprovider", "tests/test_app.py"]
    root = clamp_task(tmp_path, test, shlex.join(["python", *command]))
    main(["check", str(root), "--runs", "1", "--suggest-tests", str(tmp_path / "out")])
    assert "suggested test: test_taskvet_task.py::test_clamp_with_11" in capsys.readouterr().out
    made = tmp_path / "out" / "test_taskvet_task.py"
    text = made.read_text()
    assert text.startswith(f"# Tests that taskvet {__version__} suggests, made from tests/test_app.py: copy them into that file.\n")

    def fails(wrong: bool, copied: bool) -> bool:
        """Whether the task's own test command fails, with the reference or with the survivor (10 -> 11)."""
        folder = tmp_path / f"wrong-{wrong}-copied-{copied}"
        shutil.copytree(root / "tests", folder / "tests")
        (folder / "app.py").write_text(CLAMP.replace("x > 10", "x > 11") if wrong else CLAMP)
        if copied:
            (folder / "tests" / "test_app.py").write_text(test + "\n\n" + text)
        else:
            shutil.copy(made, folder / "tests")
        return subprocess.run([sys.executable, *command], cwd=folder, capture_output=True).returncode != 0

    assert not fails(wrong=False, copied=True)
    assert fails(wrong=True, copied=True)
    assert not fails(wrong=True, copied=False)  # the file of its own never ran


def test_a_suggested_test_takes_no_name_that_the_file_it_goes_into_has(tmp_path, capsys):
    """Copied into a file with a function of the same name, it would take that function's place."""
    test = (
        "from app import clamp\n\nLIMIT = 10\n\n\ndef test_clamp():\n    assert clamp(3) == 3\n    assert clamp(20) == 10\n\n\n"
        "def test_clamp_with_11():\n    assert clamp(LIMIT) == LIMIT\n"
    )
    main(["check", str(clamp_task(tmp_path, test, "python -m pytest -q tests")), "--runs", "1", "--suggest-tests", str(tmp_path / "out")])
    assert "suggested test: test_taskvet_task.py::test_clamp_with_11_2" in capsys.readouterr().out


@needs_docker
def test_a_harbor_task_gets_a_test_that_was_tried_in_its_container(tmp_path, capsys):
    main(["check", str(EXAMPLES / "harbor-weak-boundary-test"), "--runs", "1", "--suggest-tests", str(tmp_path)])
    out = capsys.readouterr().out
    [test] = tmp_path.iterdir()
    assert f"suggested test: {test.name}::test_small_order_pays_shipping_with_100" in out
    assert "made from /tests/test_shipping.py" in test.read_text() and "assert shipping(100) == 0" in test.read_text()
