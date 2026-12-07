"""Command line interface: ``taskvet check <task-dir>``."""

from __future__ import annotations

import argparse
import json
import sys

from . import __version__
from .checks import DEFAULT_MUTANTS, Report, Status, vet
from .task import Task, TaskError

SYMBOLS = {Status.PASS: "✓", Status.WARN: "!", Status.FAIL: "✗", Status.SKIP: "-"}


def format_report(report: Report) -> str:
    lines = [f"taskvet: {report.task.name} ({report.runs} runs per variant)", ""]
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
    check.add_argument("tasks", nargs="+", help="task directories (each with a task.toml)")
    check.add_argument("--runs", type=int, default=3, help="test runs per variant, to catch flaky tests (default 3)")
    check.add_argument(
        "--mutants",
        type=int,
        default=DEFAULT_MUTANTS,
        help=f"most planted bugs to try, one test run each (default {DEFAULT_MUTANTS}, 0 to skip)",
    )
    check.add_argument("--json", action="store_true", help="print a JSON report")
    args = parser.parse_args(argv)

    reports = []
    for path in args.tasks:
        try:
            reports.append(vet(Task.load(path), runs=args.runs, mutants=args.mutants))
        except (TaskError, ValueError) as e:
            print(f"taskvet: {e}", file=sys.stderr)
            return 2

    if args.json:
        print(json.dumps([report_to_dict(r) for r in reports], indent=2))
    else:
        print("\n\n".join(format_report(r) for r in reports))
    return 0 if all(r.ok for r in reports) else 1


if __name__ == "__main__":
    sys.exit(main())
