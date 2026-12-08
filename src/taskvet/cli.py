"""Command line interface: ``taskvet check <task-dir>``."""

from __future__ import annotations

import argparse
import json
import signal
import sys
import threading
from pathlib import Path

from . import __version__
from .checks import DEFAULT_MUTANTS, Report, Status, vet
from .harbor import HarborTask
from .task import Task, TaskError


def load_task(path: str, allowed_env: tuple[str, ...] = ()) -> Task | HarborTask:
    """Load a task in either format. taskvet's own has a test_command; Harbor's has tests/test.sh or steps/."""
    root = Path(path).resolve()
    config = root / "task.toml"
    harbor_files = (root / "tests" / "test.sh").is_file() or (root / "steps").is_dir()
    if harbor_files and config.is_file() and "test_command" not in config.read_text():
        return HarborTask.load(root, allowed_env)
    return Task.load(root)


SYMBOLS = {Status.PASS: "✓", Status.WARN: "!", Status.FAIL: "✗", Status.SKIP: "-"}


def _show(step: str) -> None:
    """The current step, on one line that replaces itself. Only for someone watching a terminal."""
    if sys.stderr.isatty():
        print(f"\r\033[K{step}", end="", file=sys.stderr, flush=True)


def format_report(report: Report) -> str:
    lines = [f"taskvet: {report.task.name} ({report.runs} runs per variant)"]
    lines += [f"note: {note}" for note in getattr(report.task, "notes", ())] + [""]
    for check in report.checks:
        lines.append(f"  {SYMBOLS[check.status]} {check.status.value:<4}  {check.name}: {check.summary}")
        lines += [f"           {d}" for d in check.details]
    fails = sum(c.status is Status.FAIL for c in report.checks)
    warns = sum(c.status is Status.WARN for c in report.checks)
    lines += ["", f"{fails} failed, {warns} warning(s)" if (fails or warns) else "All checks passed"]
    return "\n".join(lines)


def report_to_dict(report: Report) -> dict:
    return {
        "task": report.task.name,
        "runs": report.runs,
        "ok": report.ok,
        "checks": [
            {"name": c.name, "status": c.status.value, "summary": c.summary, "details": c.details}
            for c in report.checks
        ],
    }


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
    check.add_argument(
        "--env",
        action="append",
        default=[],
        metavar="NAME",
        help="let Harbor tasks read this environment variable (repeatable; by default they can read none)",
    )
    check.add_argument("--json", action="store_true", help="print a JSON report")
    args = parser.parse_args(argv)

    if threading.current_thread() is threading.main_thread():
        # Exit normally when stopped, so containers and images are still removed
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    reports, invalid = [], False
    for path in args.tasks:
        try:
            task = load_task(path, tuple(args.env))
            reports.append(vet(task, args.runs, args.mutants, lambda step: _show(f"{task.name}: {step}"), args.jobs))
        except (TaskError, ValueError) as e:
            _show("")
            print(f"taskvet: {e}", file=sys.stderr)
            invalid = True
        finally:
            _show("")

    if args.json:
        print(json.dumps([report_to_dict(r) for r in reports], indent=2))
    elif reports:
        print("\n\n".join(format_report(r) for r in reports))
    if invalid:
        return 2
    return 0 if all(r.ok for r in reports) else 1


if __name__ == "__main__":
    sys.exit(main())
