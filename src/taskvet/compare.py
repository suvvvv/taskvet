"""``taskvet compare``: do the answers that pass the tests also behave like the reference solution?

Both are used in the same ways, and what they show is compared. Either the user gives
inputs, small scripts that use the solution and print what it does, or taskvet makes
them from the task's own tests (see vary.py).
"""

from __future__ import annotations

import json
import tempfile
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Protocol

from .answers import Answer, AnswerError
from .harbor import HarborRunner, HarborTask
from .runner import Input, LocalRunner, Shown, Variant
from .task import Task, TaskError
from .vary import Plan, choose, is_test_file, make_plan

BUDGET = 30  # about how many seconds taskvet's own inputs may take with one answer
MOST = 3000  # and how many there can be
_ENOUGH = 2  # of them to show for the same answers


@dataclass
class InputResult:
    name: str
    expected: Shown
    skipped: str | None = None  # why the reference can't be compared with on this input
    different: list[tuple[Shown, list[str]]] = field(default_factory=list)  # answers that do the same, most first
    unsteady: list[str] = field(default_factory=list)  # answers that differ only in some runs
    start_agrees: bool = False  # the code the agent started from does what the reference does
    test: str | None = None  # for taskvet's own inputs: the test it was made from

    @property
    def names(self) -> list[str]:
        return [name for _, names in self.different for name in names]


@dataclass
class Comparison:
    task: Task | HarborTask
    graded: bool  # whether taskvet ran the tests on the answers itself
    passed: list[str]
    failed: list[str]
    unusable: dict[str, str]  # answer -> why
    inputs: list[InputResult]
    own: bool = False  # whether taskvet made the inputs
    untried: list[str] = field(default_factory=list)  # passing answers that no input could be compared on

    @property
    def different(self) -> list[str]:
        found = {name for result in self.inputs for name in result.names}
        return [name for name in self.passed if name in found]


def load_inputs(folder: str | Path) -> list[Input]:
    """The scripts in the folder. Other files in it are there for the scripts to read."""
    folder = Path(folder).resolve()
    if not folder.is_dir():
        raise TaskError(f"the inputs folder {folder} does not exist")
    inputs = [found for path in sorted(folder.iterdir()) if path.is_file() and (found := Input.of(path))]
    if not inputs:
        raise TaskError(f"{folder} has no scripts to run: add .py, .sh or .js files, or files that start with #!")
    return inputs


class _Inputs(Protocol):
    """Something to try with every version of the code. Each input has a key."""

    results: dict[str, InputResult]

    def show(self, variant: Variant, answer: Answer | None, run_index: int) -> dict[str, Shown]: ...

    def comparable(self, key: str, shown: dict[str, Shown]) -> bool: ...


class _Given:
    """The user's scripts. They run one after another in the same place, until one has to be stopped."""

    def __init__(self, runner: LocalRunner | HarborRunner, inputs: list[Input]):
        self.runner, self.inputs = runner, inputs
        self.results = {}
        first, second = (self.show(Variant.REFERENCE, None, i) for i in range(2))
        for item in inputs:
            result = self.results[item.name] = InputResult(item.name, first[item.name])
            if first[item.name].timed_out or second[item.name].timed_out:
                result.skipped = "the reference solution takes too long"
            elif not first[item.name].same(second[item.name]):
                result.skipped = "the reference solution doesn't do the same thing every time"

    def show(self, variant: Variant, answer: Answer | None, run_index: int) -> dict[str, Shown]:
        shown: list[Shown] = []
        while len(shown) < len(self.inputs):
            with self.runner.workplace(variant, answer, self.inputs, run_index) as use:
                for item in self.inputs[len(shown) :]:
                    shown.append(use(item))
                    if shown[-1].timed_out:  # it may still be running, so the next one gets a fresh place
                        break
        return {item.name: s for item, s in zip(self.inputs, shown)}

    def comparable(self, key: str, shown: dict[str, Shown]) -> bool:
        return True


class _Own:
    """Versions of the task's own tests with one value changed, all tried by one script."""

    def __init__(self, runner: LocalRunner | HarborRunner, plan: Plan, folder: Path):
        self.runner = runner
        controls = {t.control.key: [t.control] for t in plan.tests}
        self.seconds: dict[str, float] = {}
        self.script = self._input(plan.write(folder / "controls", controls))
        first = self.show(Variant.REFERENCE, None, 0)
        tests = [t for t in plan.tests if t.control.key in first and not first[t.control.key].exit_code]
        chosen = choose(tests, self.seconds, BUDGET, MOST)
        self.script = self._input(plan.write(folder / "versions", chosen))
        self.reference, second = (self.show(Variant.REFERENCE, None, i) for i in range(2))
        self.results = {}
        for test in tests:
            for version in chosen[test.control.key][1:]:
                expected, again = self.reference.get(version.key), second.get(version.key)
                # If the reference fails here, the changed value probably makes no sense
                if expected and again and not expected.exit_code and expected.same(again):
                    self.results[version.key] = InputResult(version.statement, expected, test=test.name)

    @staticmethod
    def _input(path: Path) -> Input:
        return Input(path, "python3", seconds=20 * BUDGET)

    def show(self, variant: Variant, answer: Answer | None, run_index: int) -> dict[str, Shown]:
        with self.runner.workplace(variant, answer, [self.script], run_index, with_tests=True) as use:
            done = use(self.script)
        shown = {}
        for line in done.output.splitlines():
            row = json.loads(line)
            if row.get("status") in ("ok", "error"):
                self.seconds.setdefault(row["key"], row["seconds"])
                shown[row["key"]] = Shown(int(row["status"] == "error"), "\n".join(row["shown"]))
        return shown

    def comparable(self, key: str, shown: dict[str, Shown]) -> bool:
        """Whether the answer finished, and the unchanged test shows the same as with the reference."""
        control = key.split(".")[0]
        return key in shown and control in shown and shown[control].same(self.reference[control])


def compare(
    task: Task | HarborTask,
    answers: list[Answer],
    inputs: list[Input] | None = None,
    grade: bool = True,
    progress: Callable[[str], None] = lambda step: None,
    jobs: int | None = None,
) -> Comparison:
    """Try every input with the reference and with each answer that passes the tests (``grade=False``: with all).

    Without ``inputs``, taskvet makes its own from the task's tests.
    """
    if jobs is not None and jobs < 1:
        raise ValueError("jobs must be at least 1")
    harbor = isinstance(task, HarborTask)
    if harbor:
        progress("building images")
    with (
        HarborRunner(task) if harbor else LocalRunner(task) as runner,
        tempfile.TemporaryDirectory(prefix="taskvet-") as tmp,
    ):
        progress("reference solution")
        if (grade or not inputs) and not runner.run(Variant.REFERENCE, 0).passed:
            raise TaskError(f"{task.name}: the reference solution doesn't pass the tests, see `taskvet check`")
        if inputs:
            trying: _Inputs = _Given(runner, inputs)
        else:
            progress("making inputs from the tests")
            trying = _Own(runner, _plan(runner), Path(tmp))
            if not trying.results:
                raise TaskError(
                    f"{task.name}: taskvet can't make inputs from these tests. It needs Python tests that it can "
                    "run in the agent's environment. Write a few scripts that use the solution, and pass their folder with --try"
                )
        results = trying.results
        start = trying.show(Variant.BASELINE, None, 0)
        for key, result in results.items():
            result.start_agrees = key in start and start[key].same(result.expected)

        def attempt(answer: Answer) -> list[dict[str, Shown]] | None:
            """What the answer does in each run, or None if it fails the tests."""
            if grade and not runner.run_answer(answer).passed:
                return None
            runs = [trying.show(Variant.BASELINE, answer, 0)]
            if any(_differs(trying, key, runs[0]) for key in results):
                runs.append(trying.show(Variant.BASELINE, answer, 1))  # to be sure
            return runs

        outcomes, unusable = _attempt_all(runner, attempt, answers, jobs or runner.capacity, progress)

    passed = [a for a in answers if outcomes.get(a) is not None]
    for key, result in results.items():
        for answer in passed:
            runs = outcomes[answer]
            wrong = [_differs(trying, key, run) for run in runs]
            if all(wrong):
                shown = runs[0][key]
                group = next((names for other, names in result.different if other.same(shown)), None)
                if group is None:
                    result.different.append((shown, group := []))
                group.append(answer.name)
            elif any(wrong):
                result.unsteady.append(answer.name)
        result.different.sort(key=lambda found: -len(found[1]))
    untried = [a.name for a in passed if not any(trying.comparable(key, outcomes[a][0]) for key in results)]
    return Comparison(
        task=task,
        graded=grade,
        passed=[a.name for a in passed],
        failed=[a.name for a in answers if a in outcomes and outcomes[a] is None],
        unusable=unusable,
        inputs=list(results.values()),
        own=not inputs,
        untried=untried,
    )


def _plan(runner: LocalRunner | HarborRunner) -> Plan:
    tests = {path: text for path, text in runner.test_files().items() if is_test_file(PurePosixPath(path))}
    return make_plan(tests, runner.sources())


def _differs(trying: _Inputs, key: str, shown: dict[str, Shown]) -> bool:
    result = trying.results[key]
    return not result.skipped and trying.comparable(key, shown) and not shown[key].same(result.expected)


def _attempt_all(runner, attempt, answers: list[Answer], jobs: int, progress: Callable[[str], None]):
    outcomes, unusable = {}, {}
    with ThreadPoolExecutor(jobs) as pool:
        futures = {pool.submit(attempt, answer): answer for answer in answers}
        try:
            for done, future in enumerate(as_completed(futures), 1):
                try:
                    outcomes[futures[future]] = future.result()
                except AnswerError as e:
                    unusable[futures[future].name] = str(e)
                progress(f"answers: {done} of {len(answers)} tried")
        except BaseException:  # one couldn't run, or the user stopped taskvet
            for future in futures:
                future.cancel()
            runner.stop()
            raise
    return outcomes, dict(sorted(unusable.items()))


def format_comparison(result: Comparison) -> str:
    total = len(result.passed) + len(result.failed) + len(result.unusable)
    made = " made from the tests" if result.own else ""
    lines = [f"taskvet: {result.task.name} ({_count(total, 'answer')}, {_count(len(result.inputs), 'input')}{made})"]
    lines += [f"note: {note}" for note in getattr(result.task, "notes", ())] + [""]
    if result.graded:
        lines.append(f"  {len(result.passed)} of {_count(total, 'answer')} passed the tests")
    if result.failed:
        lines.append(f"           failed: {_names(result.failed)}")
    lines += [f"           not used: {name}: {_line(why)}" for name, why in result.unusable.items()]
    if not result.passed:
        return "\n".join([*lines, "", "No answers to compare"])

    lines += _own_lines(result) if result.own else _given_lines(result)
    if result.untried:
        lines.append(f"  - SKIP  {_names(result.untried)}: not compared: the unchanged tests didn't finish or already show something else")
    which = "passing answer" if result.graded else "answer"
    lines += ["", f"{_differ(result.different, len(result.passed), which)} from the reference solution"]
    if result.different:
        lines.append("A difference isn't always a mistake: compare each one with the instructions.")
    return "\n".join(lines)


def _given_lines(result: Comparison) -> list[str]:
    lines = []
    for item in result.inputs:
        if item.skipped:
            lines.append(f"  - SKIP  {item.name}: {item.skipped}")
            continue
        if item.different:
            lines.append(f"  ! DIFF  {item.name}: {_differ(item.names, len(result.passed), 'answer')}")
            for shown, names in item.different:
                lines.append(f"           reference: {item.expected.describe(shown)}")
                lines.append(f"           {_names(names)}: {shown.describe(item.expected)}")
            lines += _hints(item, len(result.passed))
        else:
            lines.append(f"  ✓ SAME  {item.name}")
        if item.unsteady:
            lines.append(f"           not the same every time: {_names(item.unsteady)}")
    return lines


def _own_lines(result: Comparison) -> list[str]:
    """There can be hundreds of differences, so show a few for each set of answers: the shortest ones."""
    sets: dict[tuple[str, ...], list[InputResult]] = {}
    for item in result.inputs:
        if item.different:
            sets.setdefault(tuple(sorted(item.names)), []).append(item)
    lines = []
    for names, items in sorted(sets.items(), key=lambda found: -len(found[1])):
        lines.append(f"  ! DIFF  {_names(list(names))}: on {_count(len(items), 'input')}")
        # One for each test first, and if possible no input that the reference refuses
        items = sorted(items, key=lambda i: ("raises" in i.expected.output, len(i.name)))
        firsts = list({item.test: item for item in reversed(items)}.values())[::-1]
        for item in (firsts + [i for i in items if i not in firsts])[:_ENOUGH]:
            lines.append(f"           {_short(item.name)}    (from {item.test})")
            for shown, who in item.different:
                expected, got = _first_difference(item.expected, shown)
                lines.append(f"               reference: {expected}")
                lines.append(f"               {_names(who)}: {got}")
            lines += ["    " + hint for hint in _hints(item, len(result.passed))]
    return lines


def _hints(item: InputResult, passed: int) -> list[str]:
    hints = []
    if item.start_agrees:
        hints.append("           this worked before: the starting code does the same as the reference")
    if len(item.different[0][1]) > max(1, passed / 2):
        hints.append("           most answers agree with each other, so check whether the reference is wrong")
    return hints


def _first_difference(expected: Shown, got: Shown) -> tuple[str, str]:
    """The first value that isn't the same."""
    one, two = expected.output.split("\n"), got.output.split("\n")
    at = next((i for i, (a, b) in enumerate(zip(one, two)) if a != b), min(len(one), len(two)))
    if got.exit_code and at >= len(two) - 1:
        wanted = one[at] if at < len(one) and one[at] else "no error"
        if two[-1] == "raises AssertionError":
            return "passes the test's own check", "fails it"
        return _short(wanted), _short(two[-1])
    return tuple(_short(side[at]) if at < len(side) else "nothing" for side in (one, two))


def _short(text: str) -> str:
    text = _line(text)
    return text if len(text) <= 160 else text[:157] + "..."


def comparison_to_dict(result: Comparison) -> dict:
    def shown(s: Shown) -> dict:
        return {"exit_code": s.exit_code, "timed_out": s.timed_out, "output": s.output, "errors": s.errors}

    return {
        "task": result.task.name,
        "graded": result.graded,
        "passed": result.passed,
        "failed": result.failed,
        "not_used": result.unusable,
        "different": result.different,
        "not_compared": result.untried,
        "inputs_made_from_the_tests": result.own,
        "inputs": [
            {
                "name": i.name,
                **({"test": i.test} if i.test else {}),
                "skipped": i.skipped,
                "reference": shown(i.expected),
                "starting_code_agrees": i.start_agrees,
                "different": [{"answers": names, **shown(s)} for s, names in i.different],
                "not_the_same_every_time": i.unsteady,
            }
            for i in result.inputs
        ],
    }


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def _differ(names: list[str], total: int, noun: str) -> str:
    return f"{len(names)} of {_count(total, noun)} {'differs' if len(names) == 1 else 'differ'}"


def _names(names: list[str], most: int = 4) -> str:
    more = f" and {len(names) - most} more" if len(names) > most else ""
    return ", ".join(names[:most]) + more


def _line(text: str) -> str:
    return "".join(c if c.isprintable() else " " for c in text)
