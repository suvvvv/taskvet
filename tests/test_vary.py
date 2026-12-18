"""Inputs that ``taskvet compare`` makes from the task's own tests."""

import json
import subprocess
import sys
from pathlib import Path

import pytest
from test_compare import EXAMPLE, write
from test_harbor import make_task, needs_docker

from taskvet.answers import load_answers
from taskvet.cli import load_task, main
from taskvet.compare import compare, format_comparison
from taskvet.mutate import Source
from taskvet.task import TaskError
from taskvet.vary import choose, make_plan


def plan_of(test: str, solution: str = ""):
    return make_plan({"tests/test_app.py": test}, [Source("app.py", None, solution)])


def statements(test: str, solution: str = "") -> list[str]:
    return [v.statement for t in plan_of(test, solution).tests for v in t.versions]


@pytest.fixture
def own(tmp_path):
    """Compare one answer with the solution, on inputs made from the test."""

    def run(test: str, solution: str, answer: str):
        write(
            tmp_path,
            {
                "task/task.toml": 'test_command = "python -m pytest -q tests"',
                "task/repo/app.py": "",
                "task/solution/app.py": solution,
                "task/tests/test_app.py": test,
                "answers/one/app.py": answer,
            },
        )
        return compare(load_task(str(tmp_path / "task")), load_answers(tmp_path / "answers"))

    return run


def found(result) -> set[str]:
    return {i.name for i in result.inputs if i.different}


def test_the_example_without_scripts(capsys):
    args = ["compare", str(EXAMPLE), "--answers", str(EXAMPLE / "answers")]
    assert main(args) == 1
    out = capsys.readouterr().out
    assert "made from the tests" in out
    assert "users.rename(1, ' Grace ')    (from test_a_user_can_be_renamed)" in out
    assert "reference: {1: 'Grace'}" in out and "only-add.patch: {1: ' Grace '}" in out
    assert "1 of 2 passing answers differs" in out

    assert main([*args, "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["inputs_made_from_the_tests"] and report["different"] == ["only-add.patch"] and report["not_compared"] == []


# What is changed


def test_values_are_changed_but_not_what_should_come_out():
    made = statements("def test():\n    assert double(2) == 4\n")
    assert made == ["double(3)", "double(1)", "double(0)"]


def test_limits_for_a_result_are_not_changed():
    test = "class T(TestCase):\n    def test(self):\n        {}\n"
    for check in ("self.assertIs(f(2) >= 3 and f(2) <= 18, True)", "self.assertTrue(f(2) >= 3)", "assert 3 <= f(2) <= 18"):
        assert set(statements(test.format(check))) == {"f(3)", "f(1)", "f(0)"}


def test_an_expected_value_with_a_name_is_not_changed_either():
    made = statements("def test():\n    expected = [4]\n    got = double(2)\n    assert got == expected\n")
    assert made == ["got = double(3)", "got = double(1)", "got = double(0)"]


def test_numbers_below_zero_are_tried_only_if_the_tests_have_them():
    assert "f(-1)" not in statements("def test():\n    assert f(0) == 4\n")
    assert "f(-1)" in statements("def test():\n    assert f(0) == 4\n    assert f(-5) == 4\n")


def test_values_in_the_solution_are_tried_with_their_neighbours():
    made = statements("def test():\n    assert f(2) == 4\n", "def f(x):\n    return x > 100\n")
    assert {"f(99)", "f(100)", "f(101)"} <= set(made)


def test_a_string_can_lose_a_part_that_the_solution_looks_for():
    made = statements("def test():\n    assert ok('Bearer k1')\n", "def ok(h):\n    return h.lower().startswith('bearer ')\n")
    assert "ok('k1')" in made
    assert "ok('Bearer k1')" not in made  # only changed versions


def test_values_from_the_same_place_in_other_tests_are_tried():
    made = statements("def test_a():\n    assert f('cat', 'x')\n\ndef test_b():\n    assert f('dog', 'y')\n")
    assert "f('dog', 'x')" in made and "f('y', 'x')" not in made


def test_a_changed_decorator_is_shown():
    test = "def test():\n    @command()\n    @option('--name', default='a')\n    def cli(name):\n        pass\n    assert run(cli) == 1\n"
    assert "@option('--name', default=' a ')" in statements(test)


def test_skipped_tests_and_unknown_decorators_are_left_out():
    test = "@{}\ndef test():\n    assert f(1) == 2\n"
    assert statements(test.format("pytest.mark.slow"))
    for decorator in ("pytest.mark.skip", "pytest.mark.xfail(reason='x')", "patch('os.getcwd')"):
        assert not statements(test.format(decorator))


def test_slow_tests_get_fewer_versions():
    plan = plan_of("def test_a():\n    assert f('abc') == 2\n\ndef test_b():\n    assert f('abc') == 2\n")
    [fast, slow] = choose(plan.tests, {"0": 0.01, "1": 1.0}, budget=4, most=1000).values()
    assert len(slow) == 3 and len(fast) > 3  # with the unchanged test


# What is tried

CLAMP = "def clamp(x):\n    return min(x, 10)\n"
NO_CLAMP = "def clamp(x):\n    return x\n"


@pytest.mark.parametrize(
    "test",
    [
        "from app import clamp\n\ndef test():\n    assert clamp(10) == 10\n",
        "import pytest\nfrom app import clamp\n\n@pytest.mark.parametrize('x, y', [(1, 1), (10, 10)])\ndef test(x, y):\n    assert clamp(x) == y\n",
        "import pytest\nfrom app import clamp\n\n@pytest.fixture\ndef one():\n    return 1\n\ndef test(one):\n    assert clamp(10) == 10 * one\n",
        "import unittest\nfrom app import clamp\n\nclass T(unittest.TestCase):\n    def setUp(self):\n        self.f = clamp\n\n    def test(self):\n        self.assertEqual(self.f(10), 10)\n",
        "from app import clamp\n\nclass Test:\n    def setup_method(self):\n        self.f = clamp\n\n    def test(self):\n        assert self.f(10) == 10\n",
    ],
    ids=["function", "parametrized", "fixture", "unittest", "class"],
)
def test_kinds_of_tests(own, test):
    result = own(test, CLAMP, NO_CLAMP)
    assert result.different == ["one"]
    assert any("11" in name for name in found(result))


def test_the_same_behaviour_is_no_difference(own):
    test = "from app import clamp\n\ndef test():\n    assert clamp(10) == 10\n"
    result = own(test, CLAMP, "def clamp(x):\n    return 10 if x > 10 else x\n")
    assert result.passed == ["one"] and result.inputs and not result.different and not result.untried


def test_the_kind_of_error_is_compared(own):
    test = "import pytest\nfrom app import f\n\ndef test():\n    with pytest.raises(ValueError):\n        f('')\n\ndef test_b():\n    assert f('a') == 'a'\n"
    good = "def f(x):\n    if not x.strip():\n        raise ValueError(x)\n    return x\n"
    result = own(test, good, good.replace("x.strip()", "x"))
    [item] = [i for i in result.inputs if i.name == "f('  ')"]
    assert item.expected.output == "raises ValueError" and item.different[0][0].output == "raises nothing"


def test_an_answer_that_shows_something_else_on_the_unchanged_test_is_not_compared(own):
    """Its objects print differently, which isn't a mistake."""
    test = "from app import f\n\ndef test():\n    assert f(1).x == 1\n    assert f(1)\n"
    code = "class A:\n    def __init__(self, x):\n        self.x = x\n\n    def __repr__(self):\n        return 'A'\n\ndef f(x):\n    return A(x)\n"
    result = own(test, code, code.replace("'A'", "'B'"))
    assert result.untried == ["one"] and not result.different
    assert "SKIP  one: not compared" in format_comparison(result)


def test_an_input_the_reference_fails_on_is_not_used(own):
    test = "from app import f\n\ndef test():\n    assert f(5) == 2\n"
    result = own(test, "def f(x):\n    return 10 // x\n", "def f(x):\n    return 10 // x if x else 0\n")
    assert "f(0)" not in {i.name for i in result.inputs} and not result.different


def test_tests_that_cannot_be_changed_are_an_error(own):
    with pytest.raises(TaskError, match="--try"):
        own("import app\n\ndef test():\n    app.run()\n", "def run():\n    pass\n", "def run():\n    return\n")


# The script that tries them


def try_out(tmp_path: Path, test: str, pytest_too: bool = True) -> dict[str, list]:
    """What each changed line showed. The test file can import nothing but the standard library."""
    plan = plan_of(test)
    write(tmp_path / "work", {"tests/test_app.py": test})
    script = plan.write(tmp_path / "plan", {t.control.key: [t.control, *t.versions] for t in plan.tests})
    options = [] if pytest_too else ["-S"]  # without site-packages
    done = subprocess.run([sys.executable, *options, str(script)], cwd=tmp_path / "work", capture_output=True, text=True, check=True)
    names = {v.key: v.statement for t in plan.tests for v in t.versions}
    rows = [json.loads(line) for line in done.stdout.splitlines()]
    return {names.get(row["key"], "unchanged"): [row["status"], row["shown"]] for row in rows}


@pytest.mark.parametrize("pytest_too", [True, False])
def test_it_works_with_and_without_pytest(tmp_path, pytest_too):
    shown = try_out(tmp_path, "def test():\n    print('noise')\n    assert abs(2) == 2\n", pytest_too)
    assert shown["unchanged"] == ["ok", ["2"]] and shown["abs(3)"] == ["ok", ["3"]]


def test_accidents_are_stopped(tmp_path):
    outside = tmp_path / "outside"
    test = f"import os, subprocess\n\ndef test_a():\n    open({str(outside)!r}, 'w').close()\n    assert abs(1) == 1\n\ndef test_b():\n    subprocess.run(['true'])\n    assert abs(1) == 1\n"
    shown = try_out(tmp_path, test)
    statuses = [status for status, _ in shown.values()]
    assert "stopped" in statuses and "ok" not in statuses
    assert list(tmp_path.glob("**/outside*")) == []


def test_every_version_finds_the_temporary_folder_empty(tmp_path):
    test = "def test(tmp_path):\n    before = len(list(tmp_path.iterdir()))\n    (tmp_path / 'a').write_text('x')\n    assert (before, abs(1)) == (0, 1)\n"
    shown = try_out(tmp_path, test)
    assert shown["(before, abs(2))"] == ["ok", ["(0, 2)"]]
    assert all(values[0].startswith("(0, ") for status, values in shown.values() if status == "ok")


def test_a_version_that_never_ends_is_stopped(tmp_path, monkeypatch):
    monkeypatch.setattr("taskvet.vary.SECONDS", 1)
    shown = try_out(tmp_path, "def f(x):\n    while x == 3:\n        pass\n    return x\n\ndef test():\n    assert f(2) == 2\n")
    assert shown["f(3)"] == ["stopped", ["time"]] and shown["f(1)"] == ["ok", ["1"]]


@needs_docker
def test_harbor_tests_are_found_where_they_run(tmp_path):
    """test.sh copies the tests into the project, next to a helper that they import."""
    run = "mkdir -p /app/checks && cp /tests/*.py /app/checks/ && cd /app && PYTHONPATH=checks python3 -m unittest checks/test_app.py"
    root = make_task(tmp_path / "task", "cp /solution/app.py /app/app.py", run, solution={"app.py": CLAMP}, app={"app.py": ""})
    test = "import sys, unittest\nsys.path.insert(0, 'checks')\nfrom helper import ten\nfrom app import clamp\n\nclass T(unittest.TestCase):\n    def test(self):\n        self.assertEqual(clamp(10), ten)\n"
    write(root / "tests", {"test_app.py": test, "helper.py": "ten = 10\n"})
    write(tmp_path / "answers", {"wrong/app.py": NO_CLAMP, "right/app.py": CLAMP})
    result = compare(load_task(str(root)), load_answers(tmp_path / "answers"))
    assert result.passed == ["right", "wrong"] and result.different == ["wrong"] and "clamp(11)" in found(result)
