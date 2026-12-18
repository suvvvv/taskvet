"""Harbor multi-step tasks: loading them, choosing steps, and checking each where the earlier ones left off."""

import importlib.util
import re
import subprocess
from pathlib import Path

import pytest

from taskvet.checks import CheckResult, Report, Status, StepReport, vet
from taskvet.cli import format_report, load_task, main, markdown_report, one_line, report_to_dict
from taskvet.compare import compare
from taskvet.task import TaskError

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "examples" / "harbor-multi-step"
IMAGE = "python:3.12-slim"

REFERENCE = "Reference solution passes"
BASELINE = "Tests fail without the solution"
FAIL_TO_PASS = "Tests check the change (fail -> pass)"
MUTANTS = "Tests catch small bugs in the solution"
STARTS = "Step can start"


def docker_runs() -> bool:
    return subprocess.run(["docker", "info"], capture_output=True).returncode == 0


needs_docker = pytest.mark.skipif(not docker_runs(), reason="Docker isn't running")


def make_steps(root: Path, steps: dict, config: str = "") -> Path:
    """A multi-step task. ``steps`` maps each step's name to its solve.sh line, a shell condition that decides its
    reward and, optionally, the files of its workdir/."""
    files = {
        "task.toml": config + "".join(f'\n[[steps]]\nname = "{name}"\n' for name in steps),
        "environment/Dockerfile": f"FROM {IMAGE}\nWORKDIR /app\n",
    }
    for name, (solve, test, *workdir) in steps.items():
        files[f"steps/{name}/instruction.md"] = f"Do step {name}.\n"
        files[f"steps/{name}/solution/solve.sh"] = f"#!/bin/bash\nset -e\n{solve}\n"
        files[f"steps/{name}/tests/test.sh"] = (
            f"#!/bin/bash\nif {test}; then r=1; else r=0; fi\necho $r > /logs/verifier/reward.txt\n"
        )
        for file, text in (workdir[0] if workdir else {}).items():
            files[f"steps/{name}/workdir/{file}"] = text
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return root


def by_step(report: Report) -> dict[str, dict[str, CheckResult]]:
    return {step.name: {c.name: c for c in step.checks} for step in report.steps}


# Loading


def test_steps_are_read_in_order_with_their_own_folders():
    task = load_task(str(EXAMPLE))
    assert [step.step for step in task.steps] == ["tax", "discount"]
    tax, discount = task.steps
    assert tax.instructions_file == "steps/tax/instruction.md"
    assert tax.solution_dir == EXAMPLE / "steps" / "tax" / "solution"
    assert tax.test_folders == (EXAMPLE / "tests", EXAMPLE / "steps" / "tax" / "tests")
    assert tax.workdir is None and discount.workdir == EXAMPLE / "steps" / "discount" / "workdir"
    assert tax.verifier is None  # the tests run in the agent's container


def test_a_step_has_its_own_settings_and_the_tasks_otherwise(tmp_path):
    config = (
        '[agent]\ntimeout_sec = 100\n[verifier]\ntimeout_sec = 50\nuser = "tester"\n[verifier.env]\nA = "1"\n'
        '\n[[steps]]\nname = "one"\n[steps.agent]\ntimeout_sec = 20\n'
        '[steps.verifier]\ntimeout_sec = 30\n[steps.verifier.env]\nB = "2"\n'
        '\n[[steps]]\nname = "two"\n[steps.verifier]\nenvironment_mode = "separate"\n'
    )
    make_steps(tmp_path, {"one": ("true", "true"), "two": ("true", "true")})
    (tmp_path / "task.toml").write_text(config)
    (tmp_path / "steps" / "two" / "tests" / "Dockerfile").write_text(f"FROM {IMAGE}\nCOPY . /tests/\n")
    one, two = load_task(str(tmp_path)).steps
    assert (one.solve_timeout, two.solve_timeout) == (20, 100)
    # As in Harbor, a step's tests get 600 seconds unless the step says otherwise, whatever [verifier] says
    assert (one.timeout_seconds, two.timeout_seconds) == (30, 600)
    assert one.verify_env == {"A": "1", "B": "2"} and two.verify_env == {"A": "1"}
    assert one.verify_user == two.verify_user == "tester"
    # With a separate verifier, a Dockerfile in a step's tests/ makes its image, with the tests in it
    assert one.verifier is None and two.verifier is not None and two.tests_in_image


def test_a_step_without_a_solution_folder_uses_the_tasks(tmp_path):
    make_steps(tmp_path, {"one": ("true", "true")})
    (tmp_path / "steps" / "one" / "solution" / "solve.sh").rename(tmp_path / "steps" / "one" / "solve.sh")
    (tmp_path / "steps" / "one" / "solution").rmdir()
    with pytest.raises(TaskError, match="steps/one/solution/solve.sh or solution/solve.sh"):
        load_task(str(tmp_path))
    (tmp_path / "solution").mkdir()
    (tmp_path / "steps" / "one" / "solve.sh").rename(tmp_path / "solution" / "solve.sh")
    assert load_task(str(tmp_path)).steps[0].solution_dir == tmp_path / "solution"


@pytest.mark.parametrize(
    "change, message",
    [
        (lambda root: (root / "steps" / "one" / "instruction.md").unlink(), "steps/one/instruction.md"),
        (lambda root: (root / "steps" / "one" / "tests" / "test.sh").unlink(), "steps/one/tests/test.sh or tests/test.sh"),
        (lambda root: (root / "task.toml").write_text('[[steps]]\nname = "one"\n[[steps]]\nname = "one"\n'), "same name"),
        (lambda root: (root / "task.toml").write_text("[[steps]]\nmin_reward = 1\n"), "needs a name"),
    ],
)
def test_invalid_steps_say_why(tmp_path, change, message):
    make_steps(tmp_path, {"one": ("true", "true")})
    change(tmp_path)
    with pytest.raises(TaskError, match=message):
        load_task(str(tmp_path))


def test_steps_are_chosen_by_name_or_number():
    task = load_task(str(EXAMPLE))
    assert [s.step for s in task.select(["2"])] == ["discount"]
    assert [s.step for s in task.select(["discount", "1"])] == ["tax", "discount"]  # in the task's order
    assert [s.step for s in task.select(["tax,discount"])] == [s.step for s in task.select([])] == ["tax", "discount"]
    with pytest.raises(TaskError, match="no step 'shipping' \\(its steps: tax, discount\\)"):
        task.select(["shipping"])


def test_step_is_only_for_multi_step_tasks(capsys):
    assert main(["check", str(ROOT / "examples" / "harbor-weak-boundary-test"), "--step", "1"]) == 2
    assert "--step is only for multi-step Harbor tasks" in capsys.readouterr().err
    with pytest.raises(TaskError, match="multi-step"):
        compare(load_task(str(EXAMPLE)), [])


# Reports


def test_the_report_groups_the_checks_by_step():
    survivor = "not caught: /app/shop/prices.py:20: `<` -> `<=`  [d8ccd9ed]"
    report = Report(
        load_task(str(EXAMPLE)),
        1,
        [],
        [
            StepReport("tax", 1, [CheckResult(REFERENCE, Status.PASS, "2 tests pass")]),
            StepReport("discount", 2, [CheckResult(MUTANTS, Status.WARN, "9 of 10 caught", [survivor])], ["a note"]),
        ],
    )
    text = format_report(report)
    assert text.splitlines()[:4] == ["taskvet: taskvet/harbor-multi-step (1 runs per variant)", "", "step 1 of 2: tax", f"  ✓ PASS  {REFERENCE}: 2 tests pass"]
    assert "\n\nstep 2 of 2: discount\nnote: a note\n  ! WARN" in text
    assert text.endswith("\n\n0 failed, 1 warning(s)") and report.ok
    assert one_line(report) == "taskvet/harbor-multi-step  1 warning: step 2: prices.py:20 bug not caught"

    found = report_to_dict(report)
    assert [(c["step"], c["name"]) for c in found["checks"]] == [("tax", REFERENCE), ("discount", MUTANTS)]
    assert [(s["name"], s["number"], s["ok"]) for s in found["steps"]] == [("tax", 1, True), ("discount", 2, True)]
    markdown = markdown_report(report)
    assert "| ! WARN | 2 | Tests catch small bugs in the solution | 9 of 10 caught |" in markdown
    assert f"## Step 2: {MUTANTS}" in markdown

    # The GitHub Action's comment reads the same header and footer as for other tasks
    spec = importlib.util.spec_from_file_location("action_comment", ROOT / "action_comment.py")
    comment = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(comment)
    assert comment.summarize(text) == [("taskvet/harbor-multi-step", 0, 1)]

    report.steps[0].checks.append(CheckResult(STARTS, Status.FAIL, "solve.sh of step tax exited with code 1"))
    assert not report.ok and comment.summarize(format_report(report)) == [("taskvet/harbor-multi-step", 1, 1)]


# Running


@needs_docker
def test_example_checks_each_step_from_where_the_last_one_left_off():
    report = vet(load_task(str(EXAMPLE)), runs=1, proof=False)
    tax, discount = by_step(report).values()
    assert {c.status for c in tax.values()} == {Status.PASS, Status.SKIP}
    # Step 2 starts with step 1's with_tax in place, so its test of with_tax passes before and after
    assert "1 test(s) pass both before and after (regression guards)" in discount[FAIL_TO_PASS].details
    assert discount[MUTANTS].status is Status.WARN
    survivors = [re.sub(r"  \[[0-9a-f]{8}\]$", "", d) for d in discount[MUTANTS].details if d.startswith("not caught")]
    assert survivors == ["not caught: /app/shop/prices.py:20: `<` -> `<=`, `5000` -> `5001`"]
    assert report.ok


@needs_docker
def test_a_step_starts_after_the_setup_solutions_and_tests_of_the_ones_before(tmp_path):
    make_steps(
        tmp_path,
        {
            # The tests of a step that run in the agent's container leave their files behind, as in Harbor
            "one": ("touch one; touch /solution/from-one", "touch tested-one && [ -e one ]"),
            "two": (
                "touch two",
                "[ -e two ] && [ -e tested-one ] && [ -e data.txt ] && [ -e setup-ran ] && [ ! -e setup.sh ]"
                " && [ ! -e /solution/from-one ] && [ ! -e /tests/test-one ]",
                {"data.txt": "input\n", "setup.sh": 'touch setup-ran\nrm -- "$0"\n'},
            ),
            # Nothing to do: its tests pass on what the earlier steps left
            "three": ("true", "[ -e one ] && [ -e two ]"),
        },
    )
    (tmp_path / "steps" / "one" / "tests" / "test-one").write_text("")
    checks = by_step(vet(load_task(str(tmp_path)), runs=1, mutants=0))
    assert checks["two"][REFERENCE].status is Status.PASS, checks["two"][REFERENCE].details
    assert checks["two"][BASELINE].status is Status.PASS
    assert checks["three"][BASELINE].status is Status.FAIL


@needs_docker
def test_each_step_is_printed_as_soon_as_it_is_checked(tmp_path, capsys):
    # So a run that is stopped part way (out of disk, a time limit) still shows the steps it finished
    make_steps(tmp_path, {"one": ("touch one", "[ -e one ]"), "two": ("touch two", "[ -e two ]")})
    finished = []
    vet(load_task(str(tmp_path)), runs=1, mutants=0, on_step=lambda report: finished.append([s.name for s in report.steps]))
    assert finished == [["one"], ["one", "two"]]
    assert main(["check", str(tmp_path), "--runs", "1", "--mutants", "0"]) == 0
    err = capsys.readouterr().err
    assert err.count(": finished\n") == 2
    assert err.index("step 1 of 2: one") < err.index("step 2 of 2: two")


@needs_docker
def test_steps_after_a_failing_reference_are_not_checked(tmp_path, capsys):
    make_steps(tmp_path, {"one": ("true", "[ -e one ]"), "two": ("touch two", "[ -e two ]"), "three": ("true", "true")})
    assert main(["check", str(tmp_path), "--runs", "1", "--mutants", "0"]) == 1
    out = capsys.readouterr().out
    assert f"✗ FAIL  {REFERENCE}" in out
    skipped = f"  - SKIP  {STARTS}: not checked, because the reference solution of step one doesn't pass"
    assert f"step 2 of 3: two\n{skipped}\n\nstep 3 of 3: three\n{skipped}\n" in out


@needs_docker
def test_a_step_that_cannot_start_fails_and_nothing_is_left_behind(tmp_path):
    def on_docker():  # containers and images that belong to taskvet, also images with no name left
        listings = (
            ["images", "-q", "taskvet-*"],
            ["images", "-aq", "--filter", "label=taskvet"],  # those made from a container keep its label
            ["ps", "-aq", "--filter", "label=taskvet"],
        )
        return [sorted(subprocess.run(["docker", *args], capture_output=True, text=True).stdout.split()) for args in listings]

    before = on_docker()
    make_steps(
        tmp_path / "setup",
        {
            "one": ("touch one", "[ -e one ]"),
            "two": ("touch two", "[ -e two ]"),  # its image is made from step one's, and both must go
            "three": ("true", "true", {"setup.sh": "echo no disk; exit 4\n"}),
            "four": ("true", "true"),
        },
    )
    report = vet(load_task(str(tmp_path / "setup")), runs=1, mutants=0)
    assert report.steps[1].checks[1].status is Status.PASS  # step two's reference
    [three], [four] = report.steps[2].checks, report.steps[3].checks
    assert (three.name, three.status, three.summary) == (STARTS, Status.FAIL, "workdir/setup.sh of step three exited with code 4")
    assert three.details == ["  no disk"]
    assert (four.status, four.summary) == (Status.SKIP, "not checked, because step three fails")

    # An earlier step that isn't checked still has to work
    make_steps(tmp_path / "solve", {"one": ("exit 3", "true"), "two": ("true", "true")})
    report = vet(load_task(str(tmp_path / "solve")), runs=1, mutants=0, steps=["two"])
    assert [s.name for s in report.steps] == ["two"] and not report.ok
    assert report.steps[0].checks[0].summary == "solve.sh of step one exited with code 3"
    assert on_docker() == before


@needs_docker
def test_a_process_an_earlier_step_left_running_is_still_there(tmp_path):
    running = 'cat /proc/[0-9]*/cmdline 2>/dev/null | tr "\\0" " " | grep -q "sleep 1000"'
    make_steps(
        tmp_path,
        {"one": ("touch one; nohup sleep 1000 >/dev/null 2>&1 &", "[ -e one ]"), "two": ("touch two", f"[ -e two ] && {running}")},
    )
    report = vet(load_task(str(tmp_path)), runs=1, mutants=0)
    assert by_step(report)["two"][REFERENCE].status is Status.PASS
    assert "sleep 1000` is still running after the steps before this one" in report.steps[1].notes[0]
