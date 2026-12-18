"""Building a grading workspace and running the task's tests in it."""

from __future__ import annotations

import math
import os
import posixpath
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from .answers import Answer
from .mutate import Mutant, Source, read_instructions, solution_sources
from .named import missing_locally, named_paths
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


INPUT_SECONDS = 60  # how long one input may take
_RUN_WITH = {".py": "python3", ".sh": "bash", ".js": "node", ".mjs": "node"}
# So that a script outside the working directory can import the code in it, as with ``python -m pytest``
USE = 'export PYTHONPATH="$PWD${PYTHONPATH:+:$PYTHONPATH}"; exec "$@"'


@dataclass(frozen=True)
class Input:
    """A script that uses the solution and prints what it does."""

    path: Path
    program: str | None  # what runs it; None: it says so itself, on a #! line
    seconds: float = field(default_factory=lambda: INPUT_SECONDS)  # how long it may take

    @classmethod
    def of(cls, path: Path) -> "Input | None":
        program = _RUN_WITH.get(path.suffix)
        if program is None:
            with path.open("rb") as f:
                if f.read(2) != b"#!":
                    return None
        return cls(path, program)

    @property
    def name(self) -> str:
        return self.path.name

    def command(self, path: str) -> list[str]:
        return [self.program, path] if self.program else [path]


@dataclass(frozen=True)
class Shown:
    """What an input showed. Two of these are the same if the exit code and the output are."""

    exit_code: int | None  # None if it timed out
    output: str
    errors: str = ""
    values: tuple[str, ...] = field(default=(), compare=False)  # for inputs made from tests: each value shown

    @property
    def timed_out(self) -> bool:
        return self.exit_code is None

    def same(self, other: "Shown") -> bool:
        return (self.exit_code, self.output) == (other.exit_code, other.output)

    def describe(self, other: "Shown") -> str:
        """The first thing that isn't the same as in ``other``, in one line."""
        if self.timed_out:
            return f"takes longer than {INPUT_SECONDS}s"
        found = []
        if self.output != other.output:
            mine, theirs = self.output.splitlines(keepends=True), other.output.splitlines(keepends=True)
            at = next((i for i, (a, b) in enumerate(zip(mine, theirs)) if a != b), min(len(mine), len(theirs)))
            where = f"line {at + 1}: " if max(len(mine), len(theirs)) > 1 else ""
            found.append(where + (f"prints {_quote(mine[at], theirs[at:])}" if at < len(mine) else "prints nothing"))
        if self.exit_code != other.exit_code:
            why = self.errors.strip().splitlines()[-1:] if self.exit_code else []
            found.append(f"exits with code {self.exit_code}" + (f" ({_quote(why[0])})" if why else ""))
        return ", ".join(found)


def _quote(line: str, other: list[str] = []) -> str:
    """The line in quotes, so that spaces can be seen. Its end is left out unless that is what differs."""
    if not other or line.rstrip("\r\n") != other[0].rstrip("\r\n"):
        line = line.rstrip("\r\n")
    quoted = repr(line)
    return quoted if len(quoted) <= 100 else quoted[:97] + "..."


def mutant_limit(seconds: float) -> float:
    """How long to wait for a step that took ``seconds`` without the planted bug, which may loop forever."""
    return 20 + 5 * seconds


def build_workspace(
    task: Task,
    variant: Variant,
    into: Path,
    answer: Answer | None = None,
    with_tests: bool = True,
    overrides: dict[str, str] | None = None,
) -> Path:
    """Copy the repo, the solution (for the reference) or an answer, and the hidden tests into a fresh directory.

    ``overrides`` replaces files of the solution (path relative to the workspace -> new content)."""
    workspace = into / variant.value
    shutil.copytree(task.repo_dir, workspace)
    if variant is Variant.REFERENCE:
        shutil.copytree(task.solution_dir, workspace, dirs_exist_ok=True)
    for path, text in (overrides or {}).items():
        (workspace / path).write_text(text)
    if answer:
        answer.copy_to(workspace)
    if with_tests:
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
    answer: Answer | None = None,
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
        workspace = build_workspace(task, variant, tmp_path, answer)
        for rel, content in (overrides or {}).items():
            (workspace / rel).write_text(content)
        junit_path = tmp_path / "junit.xml"
        env = {**os.environ, **dict(task.env), "PYTHONHASHSEED": str(run_index), "PYTHONDONTWRITEBYTECODE": "1"}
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

    def run_answer(self, answer: Answer) -> RunResult:
        return run_tests(self.task, Variant.BASELINE, 0, stop_early=True, answer=answer)

    @contextmanager
    def workplace(
        self,
        variant: Variant,
        answer: Answer | None,
        inputs: list[Input],
        run_index: int,
        with_tests: bool = False,
        mutant: Mutant | None = None,
    ) -> Iterator[Callable[[Input], Shown]]:
        """A fresh copy of the code to use inputs on (with ``mutant`` planted in the reference, if given)."""
        with tempfile.TemporaryDirectory(prefix="taskvet-") as tmp:
            overrides = {mutant.path: mutant.source} if mutant else None
            workspace = build_workspace(self.task, variant, Path(tmp).resolve(), answer, with_tests, overrides)
            env = {**os.environ, **dict(self.task.env), "PYTHONHASHSEED": str(run_index), "PYTHONDONTWRITEBYTECODE": "1"}

            def use(item: Input) -> Shown:
                command = item.command(str(item.path))
                if command[0] == "python3":
                    command[0] = sys.executable
                try:
                    done = subprocess.run(
                        ["sh", "-c", USE, "sh", *command],
                        cwd=workspace,
                        env=env,
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        timeout=item.seconds,
                    )
                except subprocess.TimeoutExpired:
                    return Shown(None, "")
                output, errors = (_text(t).replace(str(workspace), "WORKSPACE") for t in (done.stdout, done.stderr))
                return Shown(done.returncode, output, errors)

            yield use

    def stop(self) -> None:
        pass  # the runs in progress end at their time limit

    def named_files(self) -> tuple[list[str], list[str]]:
        """The files the instruction names, and those of them that are neither in repo/ nor in solution/."""
        task = self.task
        paths = named_paths(read_instructions(task.root, task.instructions_file))
        return paths, missing_locally(paths, task.repo_dir, task.solution_dir)

    def sources(self) -> list[Source]:
        return solution_sources(self.task)

    def test_files(self) -> dict[str, str]:
        """The text of the Python files among the tests, by their path in the workspace."""
        root = self.task.tests_dir
        return {
            posixpath.normpath(f"{self.task.tests_dest}/{path.relative_to(root).as_posix()}"): path.read_text(errors="replace")
            for path in sorted(root.rglob("*.py"))
        }
