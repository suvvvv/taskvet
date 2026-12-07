"""Building a grading workspace and running the task's tests in it."""

from __future__ import annotations

import math
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from .mutate import Mutant, Source, solution_sources
from .task import Task


class Variant(Enum):
    """Which code the tests run against."""

    BASELINE = "baseline"  # the starting repo, as the agent first sees it
    REFERENCE = "reference"  # the starting repo with the reference solution applied


PASSED, FAILED, SKIPPED = "passed", "failed", "skipped"


@dataclass
class RunResult:
    variant: Variant
    run_index: int
    exit_code: int | None
    duration: float
    timed_out: bool
    output: str
    # test id -> passed / failed / skipped; empty if the runner isn't pytest
    tests: dict[str, str] = field(default_factory=dict)
    reward: float | None = None  # Harbor tasks only: they are graded by reward, not exit code
    error: str | None = None  # the run couldn't be graded, for example because solve.sh failed

    @property
    def passed(self) -> bool:
        if self.timed_out or self.error:
            return False
        return self.reward >= 1 if self.reward is not None else self.exit_code == 0


def mutant_limit(seconds: float) -> float:
    """How long to wait for a step that took ``seconds`` without the planted bug, which may loop forever."""
    return 20 + 5 * seconds


def build_workspace(task: Task, variant: Variant, into: Path) -> Path:
    """Copy the repo, the solution (for the reference) and the hidden tests into a fresh directory."""
    workspace = into / variant.value
    shutil.copytree(task.repo_dir, workspace)
    if variant is Variant.REFERENCE:
        shutil.copytree(task.solution_dir, workspace, dirs_exist_ok=True)
    shutil.copytree(task.tests_dir, workspace / task.tests_dest, dirs_exist_ok=True)
    return workspace


def _command(task: Task, junit_path: Path, stop_early: bool) -> list[str]:
    args = shlex.split(task.test_command)
    # Run "python ..." with the interpreter taskvet runs under, so tasks behave the same everywhere
    if args and args[0] in ("python", "python3"):
        args[0] = sys.executable
    if any(Path(a).name == "pytest" or a == "pytest" for a in args):
        args += [f"--junitxml={junit_path}", "-p", "no:cacheprovider", *(["-x"] if stop_early else [])]
    return args


def run_tests(
    task: Task,
    variant: Variant,
    run_index: int,
    overrides: dict[str, str] | None = None,
    limit: float = math.inf,
    stop_early: bool = False,
) -> RunResult:
    """Run the task's tests once against a fresh copy of the given variant.

    ``overrides`` replaces files in the workspace (path relative to it -> new content),
    which is how mutants are tested. ``stop_early`` ends a pytest run at the first failure,
    for when only the overall result matters.

    Each run gets a different PYTHONHASHSEED, so tests that depend on set or dict
    ordering of strings show up as flaky instead of passing by luck.
    """
    with tempfile.TemporaryDirectory(prefix="taskvet-") as tmp:
        tmp_path = Path(tmp)
        workspace = build_workspace(task, variant, tmp_path)
        for rel, content in (overrides or {}).items():
            (workspace / rel).write_text(content)
        junit_path = tmp_path / "junit.xml"
        env = {**os.environ, "PYTHONHASHSEED": str(run_index), "PYTHONDONTWRITEBYTECODE": "1"}
        start = time.monotonic()
        try:
            completed = subprocess.run(
                _command(task, junit_path, stop_early),
                cwd=workspace,
                env=env,
                capture_output=True,
                text=True,
                timeout=min(task.timeout_seconds, limit),
            )
            exit_code, timed_out = completed.returncode, False
            output = completed.stdout + completed.stderr
        except subprocess.TimeoutExpired as e:
            exit_code, timed_out = None, True
            output = _text(e.stdout) + _text(e.stderr)
        except FileNotFoundError as e:
            exit_code, timed_out, output = 127, False, str(e)
        duration = time.monotonic() - start
        tests = _parse_junit(junit_path) if junit_path.exists() else {}
    return RunResult(variant, run_index, exit_code, duration, timed_out, output, tests)


def _text(value: str | bytes | None) -> str:
    if value is None:
        return ""
    return value.decode(errors="replace") if isinstance(value, bytes) else value


def _parse_junit(path: Path) -> dict[str, str]:
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError:
        return {}
    outcomes: dict[str, str] = {}
    for case in root.iter("testcase"):
        test_id = f"{case.get('classname', '')}::{case.get('name', '')}".lstrip(":")
        if case.find("failure") is not None or case.find("error") is not None:
            outcomes[test_id] = FAILED
        elif case.find("skipped") is not None:
            outcomes[test_id] = SKIPPED
        else:
            outcomes[test_id] = PASSED
    return outcomes


class LocalRunner:
    """Runs a task in taskvet's own format, in temporary directories on this machine."""

    def __init__(self, task: Task):
        self.task = task
        self.capacity = min(4, max(1, (os.cpu_count() or 1) // 2))  # runs at the same time

    def __enter__(self) -> "LocalRunner":
        return self

    def __exit__(self, *exc) -> None:
        pass

    def run(self, variant: Variant, run_index: int) -> RunResult:
        return run_tests(self.task, variant, run_index)

    def run_mutant(self, mutant: Mutant, reference: RunResult) -> RunResult:
        return run_tests(
            self.task,
            Variant.REFERENCE,
            0,
            overrides={mutant.path: mutant.source},
            limit=mutant_limit(reference.duration),
            stop_early=True,
        )

    def stop(self) -> None:
        pass  # the runs in progress end at their time limit

    def sources(self) -> list[Source]:
        return solution_sources(self.task)
