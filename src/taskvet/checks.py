"""The checks taskvet runs on a task."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from .harbor import HarborRunner, HarborTask
from .mutate import Mutant, control, mutants_of, read_instructions
from .runner import FAILED, PASSED, LocalRunner, RunResult, Variant
from .task import Task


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


@dataclass
class Report:
    task: Task | HarborTask
    runs: int
    checks: list[CheckResult]

    @property
    def ok(self) -> bool:
        return all(c.status is not Status.FAIL for c in self.checks)


DEFAULT_MUTANTS = 20


def vet(
    task: Task | HarborTask,
    runs: int = 3,
    mutants: int = DEFAULT_MUTANTS,
    progress: Callable[[str], None] = lambda step: None,
    jobs: int | None = None,
) -> Report:
    """Run every check on the task.

    Tests run ``runs`` times per variant, plus once per mutant (at most ``mutants``; 0 skips the mutation check)
    and at least once per mutated file. Up to ``jobs`` mutants are tested at the same time (by default, what the
    machine can take).
    """
    if runs < 1:
        raise ValueError("runs must be at least 1")
    if jobs is not None and jobs < 1:
        raise ValueError("jobs must be at least 1")
    harbor = isinstance(task, HarborTask)
    if harbor:
        progress("building images")
    with HarborRunner(task) if harbor else LocalRunner(task) as runner:
        results: dict[Variant, list[RunResult]] = {Variant.REFERENCE: [], Variant.BASELINE: []}
        for variant, done in results.items():
            for i in range(runs):
                progress(f"{variant.value} run {i + 1} of {runs}")
                done.append(runner.run(variant, i))
        reference, baseline = results[Variant.REFERENCE], results[Variant.BASELINE]
        checks = [
            check_harbor_tests_hidden(task) if harbor else check_tests_hidden(task),
            check_reference_passes(reference),
            check_baseline_fails(baseline),
            check_fail_to_pass(reference[0], baseline[0]),
            check_stable(reference, baseline),
            check_time(task, reference),
            check_mutants(runner, reference[0], mutants, progress, jobs or runner.capacity),
        ]
    return Report(task, runs, checks)


def _files(root: Path) -> dict[str, Path]:
    return {p.relative_to(root).as_posix(): p for p in sorted(root.rglob("*")) if p.is_file()}


def check_tests_hidden(task: Task) -> CheckResult:
    """The hidden tests, or exact copies of them, must not be in the code the agent starts from."""
    name = "Hidden tests are not in the starting repo"
    repo_files = _files(task.repo_dir)
    repo_contents = {path.read_bytes(): rel for rel, path in repo_files.items() if path.stat().st_size > 0}
    leaks = []
    for rel, path in _files(task.tests_dir).items():
        dest = f"{task.tests_dest}/{rel}"
        if dest in repo_files:
            leaks.append(f"{dest} already exists in repo/")
            continue
        content = path.read_bytes()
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


def check_harbor_tests_hidden(task: HarborTask) -> CheckResult:
    """Files in environment/ can end up in the agent's container, so tests and solution files must not be there."""
    name = "Hidden tests are not in the starting repo"
    if not task.environment_dir.is_dir():
        return CheckResult(name, Status.SKIP, "the task uses a ready-made image, so there are no files to compare")
    visible = {
        path.read_bytes(): rel
        for rel, path in _files(task.environment_dir).items()
        if path.stat().st_size > 0 and path.name != "Dockerfile"
    }
    leaks, shared = [], []
    for folder in (task.tests_dir, task.solution_dir):
        for rel, path in _files(folder).items():
            if path.name == "Dockerfile" or path.read_bytes() not in visible:
                continue
            line = f"{folder.name}/{rel} is identical to environment/{visible[path.read_bytes()]}"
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
    name = "Reference solution passes"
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


def _by_line(survivors: list[Mutant]) -> list[str]:
    """The bugs the tests missed, one entry per line of code, followed by the code itself."""
    lines: dict[tuple[str, int], list[Mutant]] = {}
    for mutant in survivors:
        lines.setdefault((mutant.path, mutant.line), []).append(mutant)
    details = []
    for (path, number), group in lines.items():
        bugs = Counter(m.description for m in group)
        listed = ", ".join(bug if times == 1 else f"{bug} ({times} places)" for bug, times in bugs.items())
        code = group[0].file.after.splitlines()[number - 1].strip()
        code = "".join(c if c.isprintable() else " " for c in code)  # it's printed, and may not be ours
        details += [f"not caught: {path}:{number}: {listed}", f"    {code if len(code) <= 100 else code[:97] + '...'}"]
    return details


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


def check_mutants(
    runner: LocalRunner | HarborRunner,
    reference: RunResult,
    limit: int,
    progress: Callable[[str], None],
    jobs: int = 1,
) -> CheckResult:
    """Plant small bugs in the solution's changed lines; the tests should catch each one."""
    name = "Tests catch small bugs in the solution"
    if limit <= 0:
        return CheckResult(name, Status.SKIP, "disabled with --mutants 0")
    if not reference.passed:
        return CheckResult(name, Status.SKIP, "needs a passing reference solution")
    mutants = mutants_of(runner.sources(), limit, read_instructions(runner.task.root))
    if not mutants:
        return CheckResult(name, Status.SKIP, "no Python code changed by the solution to mutate")

    details = []
    progress("checking that the tests pass with no bug planted")
    files = list(dict.fromkeys(m.file for m in mutants))
    jobs = min(jobs, len(mutants))
    # At least one control per job, so that they also show whether the tests pass when several runs share the machine
    controls = [control(files[i % len(files)]) for i in range(max(jobs, len(files)))]
    failed = {c.file for c, result in zip(controls, _run_mutants(runner, controls, reference, jobs)) if not result.passed}
    if failed and jobs > 1:
        alone = {file for file in failed if not runner.run_mutant(control(file), reference).passed}
        if alone != failed:
            details.append("tested one bug at a time: the tests can fail when several runs share the machine")
            failed, jobs = alone, 1
    details += [f"left out {f.path}: the tests fail when it is only reformatted" for f in files if f in failed]
    mutants = [m for m in mutants if m.file not in failed]

    caught, survivors, ungraded = 0, [], 0
    results = _run_mutants(
        runner, mutants, reference, jobs, lambda done: progress(f"planted bugs: {done} of {len(mutants)} tested")
    )
    for mutant, result in zip(mutants, results):
        if result.passed:
            survivors.append(mutant)
        elif result.error and result.error.startswith("solve.sh"):
            ungraded += 1  # the bug broke solve.sh itself, so the tests never saw it
        else:
            caught += 1
    if ungraded:
        details.append(f"{ungraded} more planted bug(s) made solve.sh fail, so they are not counted")
    total = caught + len(survivors)
    if total == 0:
        return CheckResult(name, Status.SKIP, "no planted bug could be tested", details)
    summary = f"{caught} of {total} planted bugs caught"
    details = _by_line(survivors) + details
    if caught == 0:
        if any(m.file.path.startswith("/") and m.file.origin is None for m in survivors):
            # Planted after solve.sh ran, so output it had already made from the code is still correct
            details.append("the tests may only check output that solve.sh had already made")
            return CheckResult(name, Status.WARN, summary, details)
        return CheckResult(name, Status.FAIL, summary + ": the tests don't check the solution's logic", details)
    if survivors:
        details.append("each survivor is a change the tests can't see; add a test for it, or ignore it if the change is harmless")
        return CheckResult(name, Status.WARN, summary, details)
    return CheckResult(name, Status.PASS, summary, details)
