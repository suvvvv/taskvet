"""The checks taskvet runs on a task."""

from __future__ import annotations

import hashlib
import posixpath
import re
import tomllib
from collections import Counter
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path, PurePosixPath

from .compare import Proof, prove
from .harbor import HarborRunner, HarborTask, StepFailed
from .mutate import Mutant, control, mutants_of, read_instructions
from .named import ignored_by_git
from .parts import Part, describe, parts_of
from .runner import FAILED, PASSED, LocalRunner, RunResult, Variant
from .suggest import PYTHON_ONLY, SuggestedTest, Suggestions, file_stem, suggest
from .task import Task, TaskError


class Status(Enum):
    PASS = "PASS"
    WARN = "WARN"
    FAIL = "FAIL"
    SKIP = "SKIP"


@dataclass
class CheckResult:
    name: str
    status: Status
    summary: str
    details: list[str] = field(default_factory=list)
    tests: list[SuggestedTest] = field(default_factory=list)  # with --suggest-tests: tests for its survivors
    test_files: dict[str, str] = field(default_factory=dict)  # and the files they are in, by name


@dataclass
class StepReport:
    """The checks of one step of a multi-step task."""

    name: str
    number: int  # from 1, among all the task's steps
    checks: list[CheckResult]
    notes: list[str] = field(default_factory=list)


@dataclass
class Report:
    task: Task | HarborTask
    runs: int
    checks: list[CheckResult]
    steps: list[StepReport] = field(default_factory=list)  # a multi-step task's checks, step by step

    @property
    def all_checks(self) -> list[CheckResult]:
        return self.checks + [check for step in self.steps for check in step.checks]

    @property
    def ok(self) -> bool:
        return all(c.status is not Status.FAIL for c in self.all_checks)


DEFAULT_MUTANTS = 20
REFERENCE_PASSES = "Reference solution passes"
STEP_STARTS = "Step can start"


def vet(
    task: Task | HarborTask,
    runs: int = 3,
    mutants: int = DEFAULT_MUTANTS,
    progress: Callable[[str], None] = lambda step: None,
    jobs: int | None = None,
    proof: bool = True,
    steps: Sequence[str] = (),
    on_step: Callable[[Report], None] | None = None,
    tests: bool = False,
    checked: Path | None = None,
) -> Report:
    """Run every check on the task.

    Tests run ``runs`` times per variant, plus once per mutant and once per left-out part of the solution (at most
    ``mutants`` of each; 0 skips both checks) and at least once per file these are in. Up to ``jobs`` of them are
    tested at the same time (by default, what the machine can take). With ``proof``, taskvet looks for an input
    that shows each surviving wrong solution giving a wrong result.

    A multi-step task is checked step by step: only the ``steps`` named (by name or number), or all of them. After
    each step, ``on_step`` gets the report so far, so a run that stops early still shows the steps it finished.

    With ``tests``, taskvet also writes a test for each surviving wrong solution that it showed giving a wrong
    result, and keeps it if it passes with the reference and fails with the wrong solution (see suggest.py).

    ``checked`` is a list kept outside the task folders, for a whole suite: its ids for this task count as checked,
    like the ones in the task's own taskvet-checked.txt (see read_checked_list).
    """
    if runs < 1:
        raise ValueError("runs must be at least 1")
    if jobs is not None and jobs < 1:
        raise ValueError("jobs must be at least 1")
    listed = read_checked_list(checked, task) if checked else Listed()
    harbor = isinstance(task, HarborTask)
    if harbor and task.steps:
        return _vet_steps(task, runs, mutants, progress, jobs, proof, steps, on_step, tests, listed)
    if steps:
        raise TaskError(f"{task.root}: --step is only for multi-step Harbor tasks")
    if harbor:
        progress("building images")
    with HarborRunner(task) if harbor else LocalRunner(task) as runner:
        checks = _checks(task, runner, runs, mutants, progress, jobs, proof, tests, listed)
    return Report(task, runs, checks)


def _checks(
    task: Task | HarborTask,
    runner: LocalRunner | HarborRunner,
    runs: int,
    mutants: int,
    progress: Callable[[str], None],
    jobs: int | None,
    proof: bool,
    tests: bool = False,
    listed: Listed | None = None,
) -> list[CheckResult]:
    harbor = isinstance(task, HarborTask)
    results: dict[Variant, list[RunResult]] = {Variant.REFERENCE: [], Variant.BASELINE: []}
    for variant, done in results.items():
        for i in range(runs):
            progress(f"{variant.value} run {i + 1} of {runs}")
            done.append(runner.run(variant, i))
    reference, baseline = results[Variant.REFERENCE], results[Variant.BASELINE]
    return [
        check_harbor_tests_hidden(task, runner.earlier) if harbor else check_tests_hidden(task),
        check_reference_passes(reference),
        check_baseline_fails(baseline),
        check_fail_to_pass(reference[0], baseline[0]),
        check_stable(reference, baseline),
        check_time(task, reference),
        check_named_files(task, runner.named_files()),
        *([check_solution_only_files(runner, reference[0], progress)] if harbor else []),
        *check_wrong_solutions(runner, reference[0], mutants, progress, jobs or runner.capacity, proof, tests, listed),
    ]


def _vet_steps(
    task: HarborTask,
    runs: int,
    mutants: int,
    progress: Callable[[str], None],
    jobs: int | None,
    proof: bool,
    wanted: Sequence[str],
    on_step: Callable[[Report], None] | None = None,
    tests: bool = False,
    listed: Listed | None = None,
) -> Report:
    """Check the chosen steps in order. Each starts where the reference solutions of the steps before it left off,
    so once a step can't be solved, the later ones aren't checked."""
    chosen = task.select(wanted)
    last = task.steps.index(chosen[-1])
    reports = []
    blocked = None  # why the later steps can't be checked
    unreported = None  # a failure that no checked step shows yet
    progress("building images")
    with HarborRunner(task) as chain:
        for number, step in enumerate(task.steps[: last + 1], 1):
            def say(what: str, step: HarborTask = step) -> None:
                progress(f"step {step.step}: {what}")

            if not blocked:
                say("setting up")
                try:
                    start = chain.start_step(step)
                except StepFailed as e:
                    blocked = f"not checked, because step {e.step} fails"
                    unreported = CheckResult(STEP_STARTS, Status.FAIL, e.summary, e.details)
            if step not in chosen:
                continue
            if blocked:
                reports.append(StepReport(step.step, number, [unreported or CheckResult(STEP_STARTS, Status.SKIP, blocked)]))
                unreported = None
                if on_step:
                    on_step(Report(task, runs, [], list(reports)))
                continue
            with HarborRunner(step, chain, start, chain.steps_before(step)) as runner:
                checks = _checks(step, runner, runs, mutants, say, jobs, proof, tests, listed)
            reports.append(StepReport(step.step, number, checks, chain.step_notes.get(step.step, [])))
            if on_step:
                on_step(Report(task, runs, [], list(reports)))
            if any(c.name == REFERENCE_PASSES and c.status is Status.FAIL for c in checks):
                blocked = f"not checked, because the reference solution of step {step.step} doesn't pass"
    return Report(task, runs, [], reports)


def _files(root: Path) -> dict[str, Path]:
    return {p.relative_to(root).as_posix(): p for p in sorted(root.rglob("*")) if p.is_file()}


def check_tests_hidden(task: Task) -> CheckResult:
    """The hidden tests, or exact copies of them, must not be in the code the agent starts from."""
    name = "Hidden tests are not in the starting repo"
    repo_files = _files(task.repo_dir)
    repo_contents = {path.read_bytes(): rel for rel, path in repo_files.items() if path.stat().st_size > 0}
    leaks = []
    for rel, path in _files(task.tests_dir).items():
        dest = posixpath.normpath(f"{task.tests_dest}/{rel}")
        content = path.read_bytes()
        if dest in repo_files and not task.tests_replace_files:
            leaks.append(f"{dest} already exists in repo/")
            continue
        if dest in repo_files and repo_files[dest].read_bytes() == content:
            leaks.append(f"{dest} in repo/ is already the hidden version")
            continue
        if content and content in repo_contents:
            leaks.append(f"tests/{rel} is identical to repo/{repo_contents[content]}")

    noops = [
        f"solution/{rel} is identical to repo/{rel}"
        for rel, path in _files(task.solution_dir).items()
        if rel in repo_files and repo_files[rel].read_bytes() == path.read_bytes()
    ]
    if leaks:
        return CheckResult(name, Status.FAIL, "the agent can read the hidden tests", leaks + noops)
    if noops:
        return CheckResult(name, Status.WARN, "some solution files change nothing", noops)
    return CheckResult(name, Status.PASS, "no hidden test is visible to the agent")


def check_harbor_tests_hidden(task: HarborTask, earlier: Sequence[HarborTask] = ()) -> CheckResult:
    """Files in environment/ can end up in the agent's container, so tests and solution files must not be there.
    Nor in the workdir/ of a step or of the ``earlier`` steps: those files are copied into the container."""
    name = "Hidden tests are not in the starting repo"
    if not task.environment_dir.is_dir():
        return CheckResult(name, Status.SKIP, "the task uses a ready-made image, so there are no files to compare")
    visible = {}
    for folder in (task.environment_dir, *(step.workdir for step in (*earlier, task) if step.workdir)):
        for rel, path in _files(folder).items():
            if path.stat().st_size > 0 and path.name != "Dockerfile":
                visible.setdefault(path.read_bytes(), f"{folder.relative_to(task.root).as_posix()}/{rel}")
    leaks, shared = [], []
    for folder in (*task.test_folders, task.solution_dir):
        for rel, path in _files(folder).items():
            if path.name == "Dockerfile" or path.read_bytes() not in visible:
                continue
            line = f"{folder.relative_to(task.root).as_posix()}/{rel} is identical to {visible[path.read_bytes()]}"
            is_test = path.name in ("test.sh", "solve.sh") or path.stem.startswith("test_") or path.stem.endswith("_test")
            (leaks if is_test else shared).append(line)
    if leaks:
        return CheckResult(name, Status.FAIL, "the agent may be able to read the tests or the solution", leaks + shared)
    if shared:
        shared.append("fine for input data; a problem if the file gives away the answer")
        return CheckResult(name, Status.WARN, "some test or solution files are also in environment/", shared)
    return CheckResult(name, Status.PASS, "no test or solution file is in environment/")


def _failing(run: RunResult) -> list[str]:
    return [t for t, outcome in run.tests.items() if outcome == FAILED]


def _tail(output: str, lines: int = 15) -> list[str]:
    return ["  " + line for line in output.strip().splitlines()[-lines:]]


def check_reference_passes(reference: list[RunResult]) -> CheckResult:
    name = REFERENCE_PASSES
    first = reference[0]
    if first.timed_out:
        return CheckResult(name, Status.FAIL, f"timed out after {first.duration:.1f}s", _tail(first.output))
    if not first.passed:
        failing = _failing(first)
        details = [f"failing: {t}" for t in failing] or _tail(first.output)
        graded = f"reward {first.reward:g}" if first.reward is not None else f"tests exit with code {first.exit_code}"
        return CheckResult(name, Status.FAIL, first.error or graded, details)
    count = f"{len(first.tests)} tests" if first.tests else "tests"
    return CheckResult(name, Status.PASS, f"{count} pass with the reference solution")


def check_baseline_fails(baseline: list[RunResult]) -> CheckResult:
    name = "Tests fail without the solution"
    first = baseline[0]
    if first.passed:
        return CheckResult(
            name,
            Status.FAIL,
            "every test passes on the unchanged repo, so the tests don't check the task",
            ["an agent that does nothing would score full marks"],
        )
    if first.error:
        return CheckResult(name, Status.WARN, f"on the unchanged repo, {first.error}", _tail(first.output))
    return CheckResult(name, Status.PASS, "the unchanged repo fails the tests")


def check_fail_to_pass(reference: RunResult, baseline: RunResult) -> CheckResult:
    """Classify each test as fail-to-pass (checks the change) or pass-to-pass (regression guard)."""
    name = "Tests check the change (fail -> pass)"
    if not reference.tests:
        return CheckResult(name, Status.SKIP, "needs per-test results (from pytest, or a CTRF report in a Harbor task)")
    fail_to_pass, pass_to_pass, broken = [], [], []
    for test, outcome in reference.tests.items():
        before = baseline.tests.get(test)
        if outcome == PASSED and before == PASSED:
            pass_to_pass.append(test)
        elif outcome == PASSED:
            fail_to_pass.append(test)
        elif outcome == FAILED:
            broken.append(test)
    details = [f"fail -> pass: {t}" for t in fail_to_pass]
    if pass_to_pass:
        details.append(f"{len(pass_to_pass)} test(s) pass both before and after (regression guards)")
    details += [f"fails even with the solution: {t}" for t in broken]
    if not fail_to_pass:
        return CheckResult(name, Status.FAIL, "no test goes from failing to passing", details)
    return CheckResult(name, Status.PASS, f"{len(fail_to_pass)} test(s) go from failing to passing", details)


def check_stable(reference: list[RunResult], baseline: list[RunResult]) -> CheckResult:
    name = "Results are stable across runs"
    if len(reference) < 2:
        return CheckResult(name, Status.SKIP, "run with --runs 2 or more")
    details = []
    for runs in (reference, baseline):
        label = runs[0].variant.value
        if len({r.passed for r in runs}) > 1:
            outcomes = ", ".join(f"seed {r.run_index}: {'pass' if r.passed else 'fail'}" for r in runs)
            details.append(f"{label} result changes between runs ({outcomes})")
        tests = sorted(set().union(*(r.tests for r in runs)))
        for test in tests:
            seen = [r.tests.get(test, "missing") for r in runs]
            if len(set(seen)) > 1:
                pattern = ", ".join(f"seed {r.run_index}: {o}" for r, o in zip(runs, seen))
                details.append(f"flaky on {label}: {test} ({pattern})")
    if details:
        return CheckResult(name, Status.FAIL, "some results depend on the run", details)
    return CheckResult(name, Status.PASS, f"identical results over {len(reference)} runs with different hash seeds")


def check_time(task: Task | HarborTask, reference: list[RunResult]) -> CheckResult:
    name = "Tests run well within the time limit"
    slowest = max(r.duration for r in reference)
    limit = task.timeout_seconds
    summary = f"slowest run {slowest:.1f}s of a {limit:g}s limit"
    if any(r.timed_out for r in reference):
        return CheckResult(name, Status.FAIL, f"a run hit the {limit:g}s limit")
    if slowest > limit / 2:
        return CheckResult(name, Status.WARN, summary, ["little headroom: a slower grading machine may time out"])
    return CheckResult(name, Status.PASS, summary)


def check_named_files(task: Task | HarborTask, named: tuple[list[str], list[str]] | None) -> CheckResult:
    """Every file the instruction names should be there for the agent, or be made by the reference solution."""
    name = "Files the instruction names are there"
    if named is None:
        return CheckResult(name, Status.SKIP, "the reference solution didn't run, so taskvet couldn't look")
    paths, missing = named
    if not paths:
        return CheckResult(name, Status.SKIP, "no file paths named in an instruction")
    starting = task.environment_dir if isinstance(task, HarborTask) else task.repo_dir
    ignored = ignored_by_git(paths, starting)
    if not missing and not ignored:
        return CheckResult(name, Status.PASS, f"all {len(paths)} named file(s) are there")
    details = [f"{path}: not in the agent's starting files, and the reference solution doesn't make it" for path in missing]
    details += [f"{path}: git ignores it ({rule}), so a commit or clone of this task won't have it" for path, rule in ignored.items()]
    details.append("check .gitignore and the Dockerfile's COPY lines; a missing file can also mean a typo in the instruction")
    count = len(set(missing) | set(ignored))
    return CheckResult(name, Status.WARN, f"{count} of {len(paths)} named file(s) won't be there for the agent", details)


def check_solution_only_files(
    runner: HarborRunner, reference: RunResult, progress: Callable[[str], None] = lambda step: None
) -> CheckResult:
    """The tests shouldn't need files that only the reference solution has, such as test data that came with the
    fix: an agent that makes the same code change would still fail."""
    name = "Tests need only what the agent can make"
    found = runner.solution_only_files()
    if found is None or not reference.passed:
        return CheckResult(name, Status.SKIP, "needs a passing reference run")
    if not found:
        return CheckResult(name, Status.PASS, "the solution brings no files the agent couldn't know about")
    progress(f"reference run without {len(found)} file(s) only the solution has")
    without = runner.run_without(found, reference)
    if not without.passed:
        shown = [f"only in the solution: {path}" for path in found[:10]]
        if len(found) > 10:
            shown.append(f"and {len(found) - 10} more")
        return CheckResult(
            name,
            Status.WARN,
            f"the tests fail without {len(found)} file(s) that only the solution has",
            [
                *shown,
                "the instruction doesn't mention them, so an agent that makes the right code change still fails",
                (
                    "if they are test data, put them in tests/ or the starting files. They can also make "
                    "'Tests fail without the solution' pass for the wrong reason"
                ),
            ],
        )
    return CheckResult(name, Status.PASS, f"the tests pass without the {len(found)} file(s) only the solution has")


CHECKED_FILE = "taskvet-checked.txt"


def read_checked(root: Path) -> set[str]:
    """The ids in the task's taskvet-checked.txt: the first word of each line; # starts a comment."""
    try:
        text = (root / CHECKED_FILE).read_text(errors="replace")
    except OSError:
        return set()
    return {words[0].lower() for line in text.splitlines() if (words := line.split("#", 1)[0].split())}


@dataclass(frozen=True)
class Listed:
    """What a list kept outside the task folders (--checked) marks as checked for one task."""

    ids: frozenset[str] = frozenset()
    file: str | None = None  # the list's file name, for the messages; None when there is no list
    key: str = ""  # how the list names this task, for the hint on how to add more


def task_keys(task: Task | HarborTask) -> list[str]:
    """The names a suite list can use for a task, most specific first: the instance_id in task.toml's [metadata],
    the task's name, the last part of that name (prospect/fix-1 -> fix-1) and its folder's name."""
    keys = []
    try:
        metadata = tomllib.loads((task.root / "task.toml").read_text(errors="replace")).get("metadata", {})
        if isinstance(metadata, dict) and isinstance(metadata.get("instance_id"), str):
            keys.append(metadata["instance_id"])
    except (OSError, tomllib.TOMLDecodeError):
        pass
    keys += [task.name, task.name.rsplit("/", 1)[-1], task.root.name]
    return list(dict.fromkeys(k.strip() for k in keys if k and k.strip()))


def read_checked_list(path: Path, task: Task | HarborTask) -> Listed:
    """The ids that a suite's list marks as checked for this task. Each line is '<task> <id>', where <task> is the
    task's instance_id, name or folder name (see task_keys); anything after the id, and after #, is ignored.
    The list lives outside the task folders, so it survives regenerating them."""
    try:
        text = path.read_text(errors="replace")
    except OSError as e:
        raise TaskError(f"{path}: can't read the list of checked warnings ({e.strerror or e})") from e
    keys = task_keys(task)
    wanted = {k.lower() for k in keys}
    ids = set()
    for number, line in enumerate(text.splitlines(), 1):
        words = line.split("#", 1)[0].split()
        if not words:
            continue
        if len(words) < 2:
            raise TaskError(f"{path}:{number}: expected '<task> <id>', got {line.strip()!r}")
        if words[0].lower() in wanted:
            ids.add(words[1].lower())
    return Listed(frozenset(ids), path.name, keys[0])


def _id(*fields: str) -> str:
    return hashlib.sha256("\0".join(fields).encode()).hexdigest()[:8]


def _line_id(mutant: Mutant) -> str:
    """Names a line of code by its file and text, not its number: it stays the same when lines move,
    and changes when the line does. The same text on several lines is told apart by how often it came before."""
    lines = [line.strip() for line in mutant.file.after.splitlines()]
    code = lines[mutant.line - 1]
    return _id("bug", mutant.path, code, str(lines[: mutant.line - 1].count(code)))


def part_id(part: Mutant) -> str:
    return _id("part", part.path, *part.removed, "+", *part.added)


def _by_line(
    survivors: list[Mutant], proofs: dict[Mutant, Proof | None] | None = None, suggested: Suggestions | None = None
) -> list[str]:
    """The bugs the tests missed, one entry per line of code (with the id to mark it as checked),
    followed by the code itself and, if taskvet looked, an input that shows the bug and the test it suggests.
    Lines with such an input come first."""
    proofs = proofs or {}
    lines: dict[tuple[str, int], list[Mutant]] = {}
    for mutant in survivors:
        lines.setdefault((mutant.path, mutant.line), []).append(mutant)
    entries = []
    for (path, number), group in lines.items():
        bugs = Counter(m.description for m in group)
        listed = ", ".join(bug if times == 1 else f"{bug} ({times} places)" for bug, times in bugs.items())
        code = group[0].file.after.splitlines()[number - 1].strip()
        lines_ = [f"not caught: {path}:{number}: {listed}  [{_line_id(group[0])}]", f"    {_shorten(_printable(code))}"]
        proven = next((m for m in group if proofs.get(m)), None)
        shown = proofs[proven] if proven else None
        lines_ += _proof_lines(shown, all(m in proofs for m in group), f"with {proven.description}" if proven else "")
        lines_ += _suggested_lines(suggested, group)
        entries.append((shown is None, lines_))
    entries.sort(key=lambda entry: entry[0])  # stable: shown ones first, otherwise in order
    return [line for _, lines_ in entries for line in lines_]


def _proof_lines(shown: Proof | None, looked: bool, label: str = "", indent: str = "    ") -> list[str]:
    if shown:
        where = f"  (from {shown.test})" if shown.test else ""
        return [
            _shorten(_printable(f"{indent}shown wrong by: {shown.statement}{where}")),
            _shorten(_printable(f"{indent}    reference: {shown.reference}")),
            _shorten(_printable(f"{indent}    {label or 'with this change'}: {shown.wrong}")),
        ]
    if looked:
        return [f"{indent}not shown wrong by inputs made from the tests: may be harmless, check by hand"]
    return []


def _suggested_lines(suggested: Suggestions | None, group: list[Mutant], indent: str = "    ") -> list[str]:
    """The tests that catch these survivors, or why taskvet has none for one that it showed wrong."""
    if suggested is None:
        return []
    names = list(dict.fromkeys(f"{t.file}::{t.name}" for m in group if (t := suggested.tests.get(m))))
    if names:
        return [f"{indent}suggested test: {', '.join(names)}"]
    why = next((suggested.dropped[m] for m in group if m in suggested.dropped), None)
    return [_shorten(_printable(f"{indent}no test suggested: {why}"))] if why else []


def _suggested_tests(suggested: Suggestions | None, survivors: list[Mutant]) -> tuple[list[SuggestedTest], list[str]]:
    """The tests for these survivors, and a line that sums them up."""
    if suggested is None:
        return [], []
    tests = list({id(t): t for m in survivors if (t := suggested.tests.get(m))}.values())
    dropped = sum(1 for m in survivors if m in suggested.dropped)
    if not tests and not dropped:
        return [], []
    files = ", ".join(dict.fromkeys(t.file for t in tests))
    line = f"suggested tests: {len(tests)} in {files}" if tests else "suggested tests: none"
    if dropped:
        line += f"; {dropped} survivor(s) shown wrong got none (see 'no test suggested')"
    return tests, [line]


def _catches(mutant: Mutant) -> str:
    """A survivor in a few words, for a comment above a suggested test, e.g. ``apikey.py:8 'bearer ' -> ''``."""
    name = PurePosixPath(mutant.path).name
    if isinstance(mutant, Part):
        where = describe(mutant)[0].removeprefix("can be left out: ").replace(mutant.path, name, 1)
        return f"{where} left out (taskvet [{part_id(mutant)}])"
    return f"{name}:{mutant.line} {mutant.description.replace('`', '')} (taskvet [{_line_id(mutant)}])"


def _shown_count(survivors: list[Mutant], proofs: dict[Mutant, Proof | None], noun: str) -> str:
    if not any(m in proofs for m in survivors):
        return ""
    shown = sum(1 for m in survivors if proofs.get(m))
    return f"; {shown} of the {len(survivors)} {noun} shown to give a wrong result"


def _unchecked(survivors: list[Mutant], checked: set[str], id_of: Callable[[Mutant], str]) -> tuple[list[Mutant], int]:
    """The survivors nobody has marked as checked, and how many were."""
    left = [m for m in survivors if id_of(m) not in checked]
    return left, len(survivors) - len(left)


def _checked_note(count: int, what: str, listed: Listed | None = None) -> list[str]:
    where = f"{CHECKED_FILE} or {listed.file}" if listed and listed.file else CHECKED_FILE
    return [f"{count} {what} marked as checked in {where}"] if count else []


_HOW_TO_CHECK = f"to stop seeing one you've checked, add its [id] as a line in {CHECKED_FILE} in the task's folder"


def _how_to_check(listed: Listed | None) -> str:
    if listed and listed.file:
        return f"{_HOW_TO_CHECK}, or '{listed.key} [id]' as a line in {listed.file}"
    return _HOW_TO_CHECK


def _run_mutants(
    runner: LocalRunner | HarborRunner,
    mutants: list[Mutant],
    reference: RunResult,
    jobs: int,
    progress: Callable[[int], None] = lambda done: None,
) -> list[RunResult]:
    """The results in the order of ``mutants``, testing up to ``jobs`` at the same time."""
    with ThreadPoolExecutor(jobs) as pool:
        futures = [pool.submit(runner.run_mutant, mutant, reference) for mutant in mutants]
        try:
            for done, future in enumerate(as_completed(futures), 1):
                future.result()
                progress(done)
        except BaseException:  # one couldn't run, or the user stopped taskvet
            for future in futures:
                future.cancel()
            runner.stop()
            raise
    return [future.result() for future in futures]


def _printable(line: str) -> str:
    return "".join(c if c.isprintable() else " " for c in line)  # it's printed, and may not be ours


def _shorten(line: str) -> str:
    return line if len(line) <= 100 else line[:97] + "..."


@dataclass
class _Outcome:
    """What the tests made of some wrong solutions."""

    caught: int = 0
    survivors: list[Mutant] = field(default_factory=list)
    ungraded: int = 0  # it broke solve.sh itself, so the tests never saw it
    uncompiled: int = 0  # Go only: the code didn't build without it, which no agent would hand in

    @property
    def total(self) -> int:
        return self.caught + len(self.survivors)


# What `go test` says when the code doesn't compile
_GO_BUILD_FAILED = re.compile(r"\[(build|setup) failed\]|declared and not used|imported and not used")


def _outcome(results: list[tuple[Mutant, RunResult]]) -> _Outcome:
    outcome = _Outcome()
    for mutant, result in results:
        if result.passed:
            outcome.survivors.append(mutant)
        elif result.error and result.error.startswith("solve.sh"):
            outcome.ungraded += 1
        elif mutant.path.endswith(".go") and _GO_BUILD_FAILED.search(result.output or ""):
            outcome.uncompiled += 1
        else:
            outcome.caught += 1
    return outcome


def check_wrong_solutions(
    runner: LocalRunner | HarborRunner,
    reference: RunResult,
    limit: int,
    progress: Callable[[str], None],
    jobs: int = 1,
    proof: bool = True,
    tests: bool = False,
    listed: Listed | None = None,
) -> list[CheckResult]:
    """Make the solution wrong, by leaving out a part or planting a small bug. The tests should notice each time.

    With ``proof``, the wrong solutions that pass are tried on inputs made from the tests, to show which ones
    give a wrong result (see compare.prove). With ``tests`` too, those inputs become tests (see suggest.py)."""
    names = needed, caught = "Tests need every part of the solution", "Tests catch small bugs in the solution"
    if limit <= 0:
        return [CheckResult(name, Status.SKIP, "disabled with --mutants 0") for name in names]
    if not reference.passed:
        return [CheckResult(name, Status.SKIP, "needs a passing reference solution") for name in names]
    sources = runner.sources()
    instructions = read_instructions(runner.task.root, getattr(runner.task, "instructions_file", "instruction.md"))
    parts, bugs = parts_of(sources, limit, instructions), mutants_of(sources, limit, instructions)
    wrong = [*parts, *bugs]
    if not wrong:
        return [_check_parts(needed, parts, _Outcome(), []), _check_bugs(caught, bugs, _Outcome(), [])]

    progress("checking that the tests pass with nothing changed")
    files = list(dict.fromkeys(m.file for m in wrong))
    jobs = min(jobs, len(wrong))
    # At least one control per job, so that they also show whether the tests pass when several runs share the machine
    controls = [control(files[i % len(files)]) for i in range(max(jobs, len(files)))]
    failed = {c.file for c, result in zip(controls, _run_mutants(runner, controls, reference, jobs)) if not result.passed}
    notes = []
    if failed and jobs > 1:
        alone = {file for file in failed if not runner.run_mutant(control(file), reference).passed}
        if alone != failed:
            notes.append("tested one at a time: the tests can fail when several runs share the machine")
            failed, jobs = alone, 1
    notes += [f"not tried in {f.path}: the tests fail when it is only reformatted" for f in files if f in failed]

    tried = [m for m in wrong if m.file not in failed]
    results = _run_mutants(
        runner, tried, reference, jobs, lambda done: progress(f"wrong solutions: {done} of {len(tried)} tested")
    )
    split = sum(p.file not in failed for p in parts)
    pairs = list(zip(tried, results))
    listed = listed or Listed()
    checked = read_checked(runner.task.root) | listed.ids
    part_outcome, bug_outcome = _outcome(pairs[:split]), _outcome(pairs[split:])
    proofs: dict[Mutant, Proof | None] = {}
    unchecked = [m for m in part_outcome.survivors if part_id(m) not in checked]
    unchecked += [m for m in bug_outcome.survivors if _line_id(m) not in checked]
    proof_notes = []
    suggested = None
    if proof and unchecked:
        try:
            proofs = prove(runner, unchecked, jobs, progress)
        except TaskError as e:
            proof_notes.append(f"couldn't look for inputs that show these: {e}")
            if tests:
                proof_notes.append(f"no tests suggested: {PYTHON_ONLY}")
    if tests and any(proofs.values()):
        suggested = suggest(runner, proofs, _catches, file_stem(runner.task.name), jobs, progress)
    return [
        _check_parts(needed, parts, part_outcome, notes + proof_notes, checked, proofs, suggested, listed),
        _check_bugs(caught, bugs, bug_outcome, notes + proof_notes, checked, proofs, suggested, listed),
    ]


def _check_parts(
    name: str,
    parts: list[Mutant],
    outcome: _Outcome,
    notes: list[str],
    checked: set[str] = frozenset(),
    proofs: dict[Mutant, Proof | None] | None = None,
    suggested: Suggestions | None = None,
    listed: Listed | None = None,
) -> CheckResult:
    if not parts:
        return CheckResult(name, Status.SKIP, "the solution doesn't change the logic of any existing Python or Go file")
    survivors, marked = _unchecked(outcome.survivors, checked, part_id)
    proofs = proofs or {}
    entries = []
    for part in survivors:
        where, *code = describe(part)
        lines_ = [_shorten(_printable(f"{where}  [{part_id(part)}]")), *(_shorten(_printable(line)) for line in code)]
        lines_ += _proof_lines(proofs.get(part), part in proofs, "without this part")
        lines_ += _suggested_lines(suggested, [part])
        entries.append((not proofs.get(part), lines_))
    entries.sort(key=lambda entry: entry[0])
    details = [line for _, lines_ in entries for line in lines_]
    tests, summed_up = _suggested_tests(suggested, survivors)
    if survivors:
        details.append("an agent could skip these and still pass; add a test, or ignore it if the change is only a tidy-up")
        if any(proofs.get(p) for p in survivors):
            details.append("for one shown wrong, a test with that input catches it")
        details += summed_up
        details.append(_how_to_check(listed))
    details += _checked_note(marked, "part(s)", listed) + notes
    if outcome.ungraded:
        details.append(f"{outcome.ungraded} more part(s) made solve.sh fail when left out, so they are not counted")
    if outcome.uncompiled:
        details.append(f"{outcome.uncompiled} more part(s) don't compile when left out, so they are not counted")
    if outcome.total == 0:
        return CheckResult(name, Status.SKIP, "no part could be left out", details)
    summary = f"the tests fail without {outcome.caught} of {outcome.total} part(s)"
    summary += _shown_count(survivors, proofs, "left out")
    if marked:
        summary += f", {marked} marked as checked"
    return _with_tests(CheckResult(name, Status.WARN if survivors else Status.PASS, summary, details), tests, suggested)


def _with_tests(check: CheckResult, tests: list[SuggestedTest], suggested: Suggestions | None) -> CheckResult:
    check.tests = tests
    check.test_files = {t.file: suggested.files[t.file] for t in tests} if suggested else {}
    return check


def _check_bugs(
    name: str,
    bugs: list[Mutant],
    outcome: _Outcome,
    notes: list[str],
    checked: set[str] = frozenset(),
    proofs: dict[Mutant, Proof | None] | None = None,
    suggested: Suggestions | None = None,
    listed: Listed | None = None,
) -> CheckResult:
    if not bugs:
        return CheckResult(name, Status.SKIP, "no Python code changed by the solution to mutate (bugs are planted only in Python so far)")
    survivors, marked = _unchecked(outcome.survivors, checked, _line_id)
    proofs = proofs or {}
    details = _by_line(survivors, proofs, suggested) + _checked_note(marked, "planted bug(s)", listed) + notes
    tests, summed_up = _suggested_tests(suggested, survivors)
    if outcome.ungraded:
        details.append(f"{outcome.ungraded} more planted bug(s) made solve.sh fail, so they are not counted")
    if outcome.total == 0:
        return CheckResult(name, Status.SKIP, "no planted bug could be tested", details)
    summary = f"{outcome.caught} of {outcome.total} planted bugs caught" + _shown_count(survivors, proofs, "missed")
    if marked:
        summary += f", {marked} marked as checked"
    if not survivors:
        return CheckResult(name, Status.PASS, summary, details)
    if outcome.caught == 0:
        if any(m.file.path.startswith("/") and m.file.origin is None for m in survivors):
            # Planted after solve.sh ran, so output it had already made from the code is still correct
            details.append("the tests may only check output that solve.sh had already made")
            return _with_tests(CheckResult(name, Status.WARN, summary, details + summed_up), tests, suggested)
        failed = CheckResult(name, Status.FAIL, summary + ": the tests don't check the solution's logic", details + summed_up)
        return _with_tests(failed, tests, suggested)
    details.append("each survivor is a change the tests can't see; add a test for it, or ignore it if the change is harmless")
    if any(proofs.get(m) for m in survivors):
        details.append("for one shown wrong, a test with that input catches it")
    details += summed_up
    details.append(_how_to_check(listed))
    return _with_tests(CheckResult(name, Status.WARN, summary, details), tests, suggested)
