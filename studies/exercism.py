"""Vet every Exercism Python practice exercise with taskvet.

Each exercise has a stub (the code a learner, or an agent, starts from), an
example solution and a test file, which is exactly the shape of a coding task.
Coding-agent benchmarks such as Aider's polyglot benchmark are built from
Exercism exercises.

    git clone --depth 1 https://github.com/exercism/python exercism-python
    python studies/exercism.py exercism-python --results results.json

The exercises are read from your local clone and converted in a temporary
directory; nothing from Exercism is stored in this repository.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import tempfile
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

from taskvet.checks import vet
from taskvet.cli import report_to_dict
from taskvet.task import Task

TIMEOUT_SECONDS = 20


def convert(exercise: Path, into: Path) -> Path:
    """Lay an exercise out as a taskvet task: stub -> repo/, example -> solution/, test file -> tests/."""
    files = json.loads((exercise / ".meta" / "config.json").read_text())["files"]
    [solution], [example] = files["solution"], files["example"]
    task = into / exercise.name
    for folder in ("repo", "solution", "tests"):
        (task / folder).mkdir(parents=True)
    for path in exercise.iterdir():
        if path.is_file() and not path.name.startswith(".") and path.name not in files["test"]:
            shutil.copy(path, task / "repo" / path.name)
    shutil.copy(exercise / example, task / "solution" / solution)
    for test in files["test"]:
        shutil.copy(exercise / test, task / "tests" / test)
    docs = sorted((exercise / ".docs").glob("instructions*.md"))
    (task / "instruction.md").write_text("\n".join(doc.read_text() for doc in docs))
    (task / "task.toml").write_text(
        f'name = "{exercise.name}"\n'
        'test_command = "python -m pytest -q tests"\n'
        f"timeout_seconds = {TIMEOUT_SECONDS}\n"
    )
    return task


def vet_exercise(exercise: Path, runs: int, mutants: int) -> dict:
    with tempfile.TemporaryDirectory(prefix="exercism-") as tmp:
        task = Task.load(convert(exercise, Path(tmp)))
        return report_to_dict(vet(task, runs=runs, mutants=mutants))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("clone", type=Path, help="local clone of exercism/python")
    parser.add_argument("--results", type=Path, default=Path("exercism-results.json"))
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--mutants", type=int, default=30)
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--only", nargs="*", help="exercise names to run (default: all)")
    args = parser.parse_args()

    exercises = sorted(p for p in (args.clone / "exercises" / "practice").iterdir() if p.is_dir())
    if args.only:
        exercises = [e for e in exercises if e.name in args.only]
    commit = subprocess.run(
        ["git", "-C", str(args.clone), "rev-parse", "HEAD"], capture_output=True, text=True
    ).stdout.strip()

    reports = {}
    with ProcessPoolExecutor(args.jobs) as pool:
        futures = {pool.submit(vet_exercise, e, args.runs, args.mutants): e.name for e in exercises}
        for done, future in enumerate(as_completed(futures), 1):
            name = futures[future]
            reports[name] = future.result()
            print(f"[{done}/{len(exercises)}] {name}", flush=True)

    args.results.write_text(
        json.dumps(
            {
                "exercism_commit": commit,
                "runs": args.runs,
                "mutants": args.mutants,
                "timeout_seconds": TIMEOUT_SECONDS,
                "exercises": dict(sorted(reports.items())),
            },
            indent=1,
        )
    )
    print(f"Wrote {args.results}")


if __name__ == "__main__":
    main()
