"""``taskvet compare``: do the answers that pass the tests also behave like the reference solution?

Every input is a small script that uses the solution and prints what it does. taskvet runs
it with the reference solution and with each answer that passes the tests, and reports the
answers that print something else or exit with another code.
"""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path

from .answers import Answer, AnswerError
from .harbor import HarborRunner, HarborTask
from .runner import Input, LocalRunner, Shown, Variant
from .task import Task, TaskError


@dataclass
class InputResult:
    name: str
    expected: Shown
    skipped: str | None = None  # why the reference can't be compared with on this input
    different: list[tuple[Shown, list[str]]] = field(default_factory=list)  # answers that do the same, most first
    unsteady: list[str] = field(default_factory=list)  # answers that differ only in some runs
    start_agrees: bool = False  # the code the agent started from does what the reference does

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


def compare(
    task: Task | HarborTask,
    answers: list[Answer],
    inputs: list[Input],
    grade: bool = True,
    progress: Callable[[str], None] = lambda step: None,
    jobs: int | None = None,
) -> Comparison:
    """Run every input with the reference and with each answer that passes the tests (``grade=False``: with all)."""
    if jobs is not None and jobs < 1:
        raise ValueError("jobs must be at least 1")
    harbor = isinstance(task, HarborTask)
    if harbor:
        progress("building images")
    with HarborRunner(task) if harbor else LocalRunner(task) as runner:
        progress("reference solution")
        if grade and not runner.run(Variant.REFERENCE, 0).passed:
            raise TaskError(f"{task.name}: the reference solution doesn't pass the tests, see `taskvet check`")
        first, second = (_try(runner, Variant.REFERENCE, None, inputs, i) for i in range(2))
        start = _try(runner, Variant.BASELINE, None, inputs, 0)
        results = []
        for item, one, two, before in zip(inputs, first, second, start):
            result = InputResult(item.name, one, start_agrees=before.same(one))
            if one.timed_out or two.timed_out:
                result.skipped = "the reference solution takes too long"
            elif not one.same(two):
                result.skipped = "the reference solution doesn't do the same thing every time"
            results.append(result)

        def attempt(answer: Answer) -> list[list[Shown]] | None:
            """What the answer does in each run, or None if it fails the tests."""
            if grade and not runner.run_answer(answer).passed:
                return None
            runs = [_try(runner, Variant.BASELINE, answer, inputs, 0)]
            if any(not r.skipped and not got.same(r.expected) for r, got in zip(results, runs[0])):
                runs.append(_try(runner, Variant.BASELINE, answer, inputs, 1))  # to be sure
            return runs

        outcomes, unusable = _attempt_all(runner, attempt, answers, jobs or runner.capacity, progress)

    passed = [a for a in answers if outcomes.get(a) is not None]
    for i, result in enumerate(results):
        if result.skipped:
            continue
        for answer in passed:
            shown = [run[i] for run in outcomes[answer]]
            wrong = [not s.same(result.expected) for s in shown]
            if all(wrong):
                group = next((names for other, names in result.different if other.same(shown[0])), None)
                if group is None:
                    result.different.append((shown[0], group := []))
                group.append(answer.name)
            elif any(wrong):
                result.unsteady.append(answer.name)
        result.different.sort(key=lambda found: -len(found[1]))
    return Comparison(
        task=task,
        graded=grade,
        passed=[a.name for a in passed],
        failed=[a.name for a in answers if a in outcomes and outcomes[a] is None],
        unusable=unusable,
        inputs=results,
    )


def _try(
    runner: LocalRunner | HarborRunner, variant: Variant, answer: Answer | None, inputs: list[Input], run_index: int
) -> list[Shown]:
    """What each input shows. They run one after another in the same place, until one has to be stopped."""
    shown: list[Shown] = []
    while len(shown) < len(inputs):
        with runner.workplace(variant, answer, inputs, run_index) as use:
            for item in inputs[len(shown) :]:
                shown.append(use(item))
                if shown[-1].timed_out:  # it may still be running, so the next one gets a fresh place
                    break
    return shown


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
    lines = [f"taskvet: {result.task.name} ({_count(total, 'answer')}, {_count(len(result.inputs), 'input')})"]
    lines += [f"note: {note}" for note in getattr(result.task, "notes", ())] + [""]
    if result.graded:
        lines.append(f"  {len(result.passed)} of {_count(total, 'answer')} passed the tests")
    if result.failed:
        lines.append(f"           failed: {_names(result.failed)}")
    lines += [f"           not used: {name}: {_line(why)}" for name, why in result.unusable.items()]
    if not result.passed:
        return "\n".join([*lines, "", "No answers to compare"])

    for item in result.inputs:
        if item.skipped:
            lines.append(f"  - SKIP  {item.name}: {item.skipped}")
            continue
        if item.different:
            lines.append(f"  ! DIFF  {item.name}: {_differ(item.names, len(result.passed), 'answer')}")
            for shown, names in item.different:
                lines.append(f"           reference: {item.expected.describe(shown)}")
                lines.append(f"           {_names(names)}: {shown.describe(item.expected)}")
            if item.start_agrees:
                lines.append("           this worked before: the starting code does the same as the reference")
            if len(item.different[0][1]) > max(1, len(result.passed) / 2):
                lines.append("           most answers agree with each other, so check whether the reference is wrong")
        else:
            lines.append(f"  ✓ SAME  {item.name}")
        if item.unsteady:
            lines.append(f"           not the same every time: {_names(item.unsteady)}")

    which = "passing answer" if result.graded else "answer"
    lines += ["", f"{_differ(result.different, len(result.passed), which)} from the reference solution"]
    if result.different:
        lines.append("A difference isn't always a mistake: compare each one with the instructions.")
    return "\n".join(lines)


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
        "inputs": [
            {
                "name": i.name,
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
