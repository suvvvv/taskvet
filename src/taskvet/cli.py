"""Command line interface: ``taskvet check <task-dir>`` and ``taskvet compare <task-dir>``."""

from __future__ import annotations

import argparse
import json
import re
import signal
import sys
import threading
import tomllib
from pathlib import Path, PurePosixPath

from . import __version__
from .answers import load_answers
from .checks import DEFAULT_MUTANTS, CheckResult, Report, Status, vet
from .compare import compare, comparison_to_dict, format_comparison, load_inputs
from . import swe, taskmd
from .harbor import HarborTask
from .task import Task, TaskError


def load_task(
    path: str, allowed_env: tuple[str, ...] = (), repo: str | None = None, metric: str | None = None
) -> Task | HarborTask:
    """Load a task in any format. taskvet's own has a test_command; Harbor's has tests/test.sh or steps/
    (or, laid out by BenchFlow, a task.md and verifier/test.sh);
    the SWE-bench style has task.json, gold.patch and test.patch."""
    root = Path(path).resolve()
    if metric is not None and not _is_harbor(root):
        raise TaskError(f"{root}: --metric is only for Harbor tasks, whose test.sh writes reward.json")
    if swe.is_swe_task(root):
        return swe.load(root, repo)
    if repo is not None:
        raise TaskError(f"{root}: --repo is only for tasks with task.json, gold.patch and test.patch")
    if _is_harbor(root):
        return HarborTask.load(root, allowed_env, metric)
    return Task.load(root)


def _is_harbor(root: Path) -> bool:
    if taskmd.is_task_md(root):
        return not swe.is_swe_task(root)  # BenchFlow's task.md layout of a Harbor task
    config = root / "task.toml"
    harbor_files = (root / "tests" / "test.sh").is_file() or (root / "steps").is_dir()
    return harbor_files and config.is_file() and not swe.is_swe_task(root) and not _has_test_command(config)


def _has_test_command(config: Path) -> bool:
    """Whether task.toml sets taskvet's own top-level test_command (the words alone, say in a test name, don't count)."""
    try:
        return "test_command" in tomllib.loads(config.read_text())
    except tomllib.TOMLDecodeError:
        return False  # the loader for the format the other files suggest reports the error


SYMBOLS = {Status.PASS: "✓", Status.WARN: "!", Status.FAIL: "✗", Status.SKIP: "-"}


def _show(step: str) -> None:
    """The current step, on one line that replaces itself. Only for someone watching a terminal."""
    if sys.stderr.isatty():
        print(f"\r\033[K{step}", end="", file=sys.stderr, flush=True)


def _step_header(report: Report, step) -> str:
    return f"step {step.number} of {len(report.task.steps)}: {step.name}"


def format_step(report: Report, step) -> list[str]:
    """One step's header, notes and checks, as format_report shows them."""
    lines = [_step_header(report, step), *(f"note: {note}" for note in step.notes)]
    for check in step.checks:
        lines.append(f"  {SYMBOLS[check.status]} {check.status.value:<4}  {check.name}: {check.summary}")
        lines += [f"           {d}" for d in check.details]
    return lines


def _print_finished_step(report: Report) -> None:
    """Print a step as soon as it's checked, on stderr, so a run that stops early keeps it. The full report still
    goes to stdout at the end."""
    _show("")
    print("\n".join([f"taskvet: {report.task.name}: finished", *format_step(report, report.steps[-1]), ""]),
          file=sys.stderr, flush=True)


def format_report(report: Report) -> str:
    lines = [f"taskvet: {report.task.name} ({report.runs} runs per variant)"]
    lines += [f"note: {note}" for note in getattr(report.task, "notes", ())] + [""]
    groups = [(None, [], report.checks)] if report.checks or not report.steps else []
    groups += [(_step_header(report, step), step.notes, step.checks) for step in report.steps]
    for header, notes, checks in groups:
        if header:
            lines += [*([""] if lines[-1] else []), header, *(f"note: {note}" for note in notes)]
        for check in checks:
            lines.append(f"  {SYMBOLS[check.status]} {check.status.value:<4}  {check.name}: {check.summary}")
            lines += [f"           {d}" for d in check.details]
    fails = sum(c.status is Status.FAIL for c in report.all_checks)
    warns = sum(c.status is Status.WARN for c in report.all_checks)
    lines += ["", f"{fails} failed, {warns} warning(s)" if (fails or warns) else "All checks passed"]
    return "\n".join(lines)


def one_line(report: Report) -> str:
    """The task's name, its verdict and where the problems are, e.g.
    ``click-3484  1 warning: core.py:2662 can be left out``."""
    return f"{report.task.name}  {_verdict(report)}"


def _labelled(report: Report) -> list[tuple[str, CheckResult]]:
    """Each check, with the step it belongs to (as "step 2: "), if any."""
    return [("", c) for c in report.checks] + [(f"step {s.number}: ", c) for s in report.steps for c in s.checks]


def _verdict(report: Report) -> str:
    checks = _labelled(report)
    problems = [(at, c) for at, c in checks if c.status is Status.FAIL] + [(at, c) for at, c in checks if c.status is Status.WARN]
    if not problems:
        return "ok"
    fails = sum(c.status is Status.FAIL for _, c in problems)
    warns = len(problems) - fails
    counts = [f"{n} {word}" for n, word in ((fails, "failed"), (warns, "warning" if warns == 1 else "warnings")) if n]
    return f"{', '.join(counts)}: {'; '.join(at + _finding(c) for at, c in problems)}"


_LEFT_OUT = re.compile(r"can be left out: (\S+?):(\d+(?:-\d+)?)\b")
_NOT_CAUGHT = re.compile(r"not caught: (\S+?):(\d+):")


def _finding(check) -> str:
    """The first place a check points to, in a few words, or its summary."""
    for pattern, words in ((_LEFT_OUT, "can be left out"), (_NOT_CAUGHT, "bug not caught")):
        found = [m for m in map(pattern.match, check.details) if m]
        if found:
            path, line = found[0].groups()
            more = f" (+{len(found) - 1} more)" if len(found) > 1 else ""
            return f"{PurePosixPath(path).name}:{line} {words}{more}"
    summary = check.summary if len(check.summary) <= 70 else check.summary[:67] + "..."
    return f"{check.name.lower()}: {summary}"


def report_to_dict(report: Report) -> dict:
    """For a multi-step task, each check also has the name of its step, and "steps" lists them."""
    def check(c: CheckResult, step: str | None = None) -> dict:
        found = {**({"step": step} if step else {}), "name": c.name, "status": c.status.value, "summary": c.summary, "details": c.details}
        if c.tests:
            found["suggested_tests"] = [{"file": t.file, "name": t.name, "catches": t.catches, "code": t.code} for t in c.tests]
        return found

    found = {
        "task": report.task.name,
        "runs": report.runs,
        "ok": report.ok,
        "checks": [check(c) for c in report.checks] + [check(c, s.name) for s in report.steps for c in s.checks],
    }
    if files := suggested_files(report):
        found["suggested_test_files"] = files
    if report.steps:
        found["steps"] = [
            {"name": s.name, "number": s.number, "ok": all(c.status is not Status.FAIL for c in s.checks), "notes": s.notes}
            for s in report.steps
        ]
    return found


def markdown_report(report: Report) -> str:
    """A short report for one task, to keep next to it or paste into an issue."""
    checks = _labelled(report)
    fails = [(at, c) for at, c in checks if c.status is Status.FAIL]
    warns = [(at, c) for at, c in checks if c.status is Status.WARN]
    verdict = "All checks passed" if not (fails or warns) else _verdict(report)
    lines = [f"# taskvet: {report.task.name}", "", f"**{_cell(verdict)}** (taskvet {__version__}, {report.runs} runs per variant)"]
    lines += [f"\n{note}" for note in getattr(report.task, "notes", ())]
    if report.steps:  # a column with the step's number
        lines += ["", "| | Step | Check | Result |", "|---|---|---|---|"]
        rows = [(f"{s.number} | ", c) for s in report.steps for c in s.checks]
    else:
        lines += ["", "| | Check | Result |", "|---|---|---|"]
        rows = [("", c) for c in report.checks]
    lines += [f"| {SYMBOLS[c.status]} {c.status.value} | {number}{c.name} | {_cell(c.summary)} |" for number, c in rows]
    for at, check in fails + warns:
        lines += ["", f"## {at[:1].upper() + at[1:]}{check.name}", "", check.summary]
        if check.details:
            shown = check.details[:MARKDOWN_DETAILS]
            more = len(check.details) - len(shown)
            lines += ["", "```", *shown, *([f"... and {more} more lines (taskvet check --json shows all)"] if more else []), "```"]
    for name, text in suggested_files(report).items():
        lines += ["", f"## Suggested tests: {name}", "", SUGGESTED, "", "```python", text.rstrip("\n"), "```"]
    return "\n".join(lines) + "\n"


SUGGESTED = "Each test passed with the reference solution and failed with the wrong solutions named above it."


def suggested_files(report: Report) -> dict[str, str]:
    """The files with the tests that taskvet suggests for the task, by name."""
    return {name: text for check in report.all_checks for name, text in check.test_files.items()}


def write_tests(reports: list[Report], folder: str) -> None:
    """Write the files with the suggested tests, and say on stderr which."""
    out = Path(folder)
    out.mkdir(parents=True, exist_ok=True)
    written = 0
    for report in reports:
        tests = {(t.file, t.name) for check in report.all_checks for t in check.tests}
        for name, text in suggested_files(report).items():
            (out / name).write_text(text)
            count = sum(file == name for file, _ in tests)
            print(f"taskvet: wrote {out / name} ({count} test{'' if count == 1 else 's'})", file=sys.stderr)
            written += 1
    if not written:
        print("taskvet: no tests to suggest: no survivor was shown wrong by an input that a test can use", file=sys.stderr)


MARKDOWN_DETAILS = 40


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def write_reports(reports: list[Report], folder: str) -> None:
    out = Path(folder)
    out.mkdir(parents=True, exist_ok=True)
    for report in reports:
        name = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in report.task.name)
        (out / f"{name}.md").write_text(markdown_report(report))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="taskvet",
        description="Vet coding-agent eval tasks before a model ever sees them.",
    )
    parser.add_argument("--version", action="version", version=f"taskvet {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser("check", help="run every check on one or more task directories")
    check.add_argument("tasks", nargs="+", help="task directories (each with a task.toml), in taskvet's or Harbor's format")
    check.add_argument("--runs", type=int, default=3, help="test runs per variant, to catch flaky tests (default 3)")
    check.add_argument(
        "--mutants",
        type=int,
        default=DEFAULT_MUTANTS,
        help=f"most planted bugs to try, and most parts to leave out, one test run each (default {DEFAULT_MUTANTS}, 0 to skip)",
    )
    check.add_argument(
        "--jobs", type=int, help="wrong solutions to test at the same time (default: up to 4, depending on the CPUs)"
    )
    check.add_argument("--short", action="store_true", help="print one line per task: its verdict and where the problems are")
    check.add_argument(
        "--no-proof",
        action="store_true",
        help="don't look for inputs that show a surviving wrong solution giving a wrong result (faster)",
    )
    check.add_argument(
        "--report", metavar="DIR", help="also write a short Markdown report for each task into this folder"
    )
    check.add_argument(
        "--suggest-tests",
        metavar="DIR",
        help="write a test for each surviving wrong solution shown giving a wrong result, into this folder "
        "(Python tests only; each passed with the reference and failed with the wrong solution)",
    )
    check.add_argument(
        "--step",
        action="append",
        default=[],
        metavar="NAME",
        help="for a multi-step Harbor task: check only this step, by name or number "
        "(repeatable, or a comma list; default: every step)",
    )
    check.add_argument(
        "--checked",
        metavar="FILE",
        type=Path,
        help="a list of warnings already checked, kept outside the task folders for a whole suite: "
        "one '<task> <id>' per line, where <task> is the task's instance_id, name or folder name",
    )
    against = sub.add_parser("compare", help="find answers that pass the tests but don't behave like the reference")
    against.add_argument("task", help="task directory, in taskvet's or Harbor's format")
    against.add_argument(
        "--answers", required=True, metavar="DIR", help="a folder, a .patch file or a Harbor trial for each answer"
    )
    against.add_argument(
        "--try",
        metavar="DIR",
        dest="inputs",
        help="scripts that use the solution and print what it does (default: taskvet makes inputs from the Python tests)",
    )
    against.add_argument(
        "--passed", action="store_true", help="the answers are known to pass, so don't run the tests on them again"
    )
    against.add_argument("--jobs", type=int, help="answers to try at the same time (default: up to 4, depending on the CPUs)")
    for command in (check, against):
        command.add_argument(
            "--env",
            action="append",
            default=[],
            metavar="NAME",
            help="let Harbor tasks read this environment variable (repeatable; by default they can read none)",
        )
        command.add_argument("--json", action="store_true", help="print a JSON report")
        command.add_argument(
            "--repo",
            metavar="PATH",
            help="git clone with the code, for tasks with task.json, gold.patch and test.patch "
            "(default: a folder named repo next to the task's folder or one level above it)",
        )
        command.add_argument(
            "--metric",
            metavar="NAME",
            help="for Harbor tasks whose reward.json has several metrics: the one that must be 1 or more for a pass, "
            "or 'all' if every metric must be (default: reward; with several metrics and no reward, taskvet asks)",
        )
    args = parser.parse_args(argv)

    if threading.current_thread() is threading.main_thread():
        # Exit normally when stopped, so containers and images are still removed
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    return _compare(args) if args.command == "compare" else _check(args)


def _compare(args: argparse.Namespace) -> int:
    try:
        answers, inputs = load_answers(args.answers), load_inputs(args.inputs) if args.inputs else None
        task = load_task(args.task, tuple(args.env), args.repo, args.metric)
        result = compare(task, answers, inputs, not args.passed, lambda step: _show(f"{task.name}: {step}"), args.jobs)
    except (TaskError, ValueError) as e:
        _show("")
        print(f"taskvet: {e}", file=sys.stderr)
        return 2
    finally:
        _show("")
    print(json.dumps(comparison_to_dict(result), indent=2) if args.json else format_comparison(result))
    if len(result.untried) == len(result.passed):  # also if none passed
        return 2
    return 1 if result.different else 0


def _check(args: argparse.Namespace) -> int:
    if args.suggest_tests and args.no_proof:
        print("taskvet: --suggest-tests writes tests from the inputs that show the survivors, so it can't go with --no-proof", file=sys.stderr)
        return 2
    if args.checked and not args.checked.is_file():
        print(f"taskvet: --checked {args.checked}: no such file", file=sys.stderr)
        return 2
    reports, invalid = [], False
    for path in args.tasks:
        try:
            task = load_task(path, tuple(args.env), args.repo, args.metric)
            reports.append(
                vet(
                    task,
                    args.runs,
                    args.mutants,
                    lambda step: _show(f"{task.name}: {step}"),
                    args.jobs,
                    not args.no_proof,
                    args.step,
                    _print_finished_step,
                    bool(args.suggest_tests),
                    args.checked,
                )
            )
        except (TaskError, ValueError) as e:
            _show("")
            print(f"taskvet: {e}", file=sys.stderr)
            invalid = True
        finally:
            _show("")

    if args.report and reports:
        write_reports(reports, args.report)
    if args.suggest_tests and reports:
        write_tests(reports, args.suggest_tests)
    if args.json:
        print(json.dumps([report_to_dict(r) for r in reports], indent=2))
    elif reports and args.short:
        print("\n".join(one_line(r) for r in reports))
    elif reports:
        print("\n\n".join(format_report(r) for r in reports))
        if len(reports) > 1:
            print("\n" + "\n".join(one_line(r) for r in reports))
    if invalid:
        return 2
    return 0 if all(r.ok for r in reports) else 1


if __name__ == "__main__":
    sys.exit(main())
