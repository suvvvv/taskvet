"""Testing several planted bugs at the same time must give the same answers as one at a time."""

import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest

from taskvet import runner as runner_module
from taskvet.checks import Status, vet
from taskvet.cli import main
from taskvet.harbor import HarborRunner
from taskvet.runner import LocalRunner
from taskvet.task import Task, TaskError

from test_harbor import EXAMPLE, MUTANTS, load_task, needs_docker

SOLUTION = """def grade(score):
    if score >= 50 and score < 90:
        return "pass"
    return "top" if score >= 90 else "fail"
"""
TESTS = """from grading import grade


def test_grades():
    assert [grade(s) for s in (10, 60, 95)] == ["fail", "pass", "top"]
"""


def make_task(root: Path, tests: str = TESTS, solution: str = SOLUTION) -> Task:
    for folder, name, text in (("repo", "grading.py", ""), ("solution", "grading.py", solution), ("tests", "test_it.py", tests)):
        (root / folder).mkdir()
        (root / folder / name).write_text(text)
    (root / "task.toml").write_text('test_command = "python -m pytest -q tests"')
    return Task.load(root)


def mutation(task, jobs=None):
    return vet(task, runs=1, jobs=jobs).checks[-1]


def test_the_report_is_the_same_with_one_job_and_with_many(tmp_path):
    task = make_task(tmp_path)
    one, many = mutation(task, jobs=1), mutation(task, jobs=4)
    assert one.status is Status.WARN
    assert (one.summary, one.details) == (many.summary, many.details)


def test_bugs_are_tested_at_the_same_time(tmp_path, monkeypatch):
    running, most, lock = 0, 0, threading.Lock()
    original = LocalRunner.run_mutant

    def counted(self, mutant, reference):
        nonlocal running, most
        with lock:
            running += 1
            most = max(most, running)
        try:
            time.sleep(0.05)
            return original(self, mutant, reference)
        finally:
            with lock:
                running -= 1

    monkeypatch.setattr(LocalRunner, "run_mutant", counted)
    mutation(make_task(tmp_path), jobs=3)
    assert most == 3


def test_tests_that_cannot_share_the_machine_are_run_one_at_a_time(tmp_path):
    (tmp_path / "task").mkdir()
    exclusive = f"""import os, time
from grading import grade


def test_grades():
    lock = {str(tmp_path / "lock")!r}
    os.mkdir(lock)  # fails if another run is using it
    try:
        time.sleep(0.3)
        assert [grade(s) for s in (10, 60, 95)] == ["fail", "pass", "top"]
    finally:
        os.rmdir(lock)
"""
    task = make_task(tmp_path / "task", exclusive)
    one, many = mutation(task, jobs=1), mutation(task, jobs=4)
    assert any("tested one at a time" in d for d in many.details)
    assert many.summary == one.summary
    assert one.status is many.status is Status.WARN


def test_a_bug_that_never_ends_is_not_given_the_whole_time_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(runner_module, "mutant_limit", lambda seconds: 3)
    solution = "def grade(score):\n    n = 0\n    while n != score:\n        n += 1\n    return n\n"
    tests = "from grading import grade\n\n\ndef test_it():\n    assert grade(3) == 3\n"
    start = time.monotonic()
    # Counting in steps of 2 never reaches 3. Starting from 1 is harmless
    assert mutation(make_task(tmp_path, tests, solution)).summary.split(";")[0] == "3 of 4 planted bugs caught"
    assert time.monotonic() - start < 60  # the task's own limit is 300 seconds


def test_an_error_stops_the_other_runs(tmp_path, monkeypatch):
    started, stopped = [], []

    def broken(self, mutant, reference):
        started.append(mutant)
        raise TaskError("Docker went away")

    monkeypatch.setattr(LocalRunner, "run_mutant", broken)
    monkeypatch.setattr(LocalRunner, "stop", lambda self: stopped.append(True))
    with pytest.raises(TaskError, match="went away"):
        mutation(make_task(tmp_path), jobs=2)
    assert stopped


def test_jobs_must_be_positive(tmp_path, capsys):
    make_task(tmp_path)
    assert main(["check", str(tmp_path), "--jobs", "0"]) == 2
    assert "jobs must be at least 1" in capsys.readouterr().err


@needs_docker
def test_containers_give_the_same_report_with_many_jobs():
    task = load_task(str(EXAMPLE))
    one, many = mutation(task, jobs=1), mutation(task, jobs=4)
    assert (one.status, one.summary, one.details) == (many.status, many.summary, many.details)


@needs_docker
def test_stopping_removes_the_containers_of_other_threads(tmp_path):
    shutil.copytree(EXAMPLE, tmp_path / "task")
    (tmp_path / "task" / "tests" / "test.sh").write_text("#!/bin/bash\nsleep 300\n")
    with HarborRunner(load_task(str(tmp_path / "task"))) as runner:

        def run():
            try:
                runner.run(runner_module.Variant.BASELINE, 0)
            except TaskError:
                pass  # its container is gone

        thread = threading.Thread(target=run)
        thread.start()
        deadline = time.monotonic() + 60
        while len(runner._running) < 2 and time.monotonic() < deadline:  # the agent's and the verifier's
            time.sleep(0.2)
        ids = [c.id for c in runner._running]
        assert len(ids) == 2
        runner.stop()
        thread.join(60)
        assert not thread.is_alive()
    left = subprocess.run(["docker", "ps", "-aq", "--no-trunc"], capture_output=True, text=True).stdout
    assert not any(i in left for i in ids)
