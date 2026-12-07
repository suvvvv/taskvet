"""Show the wrong solutions that pass every test, from studies/polyglot-python.md.

For each task, this plants the listed bug in the reference solution, runs the
benchmark's own tests on it, and then compares it with the reference on one
valid input that the tests don't include.

    git clone --depth 1 https://github.com/Aider-AI/polyglot-benchmark
    python studies/polyglot_wrong_solutions.py polyglot-benchmark/python
"""

from __future__ import annotations

import argparse
import json
import os
import tempfile
import types
from pathlib import Path

from exercism import convert
from taskvet.mutate import generate_mutants
from taskvet.runner import Variant, run_tests
from taskvet.task import Task


def grep_two_files(module):
    with tempfile.TemporaryDirectory() as folder:
        before = os.getcwd()
        os.chdir(folder)
        try:
            for name in ("a.txt", "b.txt"):
                Path(name).write_text("hello\n")
            return module.grep("hello", "", ["a.txt", "b.txt"])
        finally:
            os.chdir(before)


def add_second_user(module):
    adam = {"name": "Adam", "owes": {}, "owed_by": {}, "balance": 0}
    return module.RestAPI({"users": [adam]}).post("/add", json.dumps({"user": "Bob"}))


# task: (line, planted bug, input)
CASES = {
    "connect": (4, "`1` -> `2`", lambda m: m.ConnectGame("O X . .\n O O X .").get_winner()),
    "poker": (33, "`3` -> `4`", lambda m: m.best_hands(["KH 9H QD KC KS", "QS 8C JD 9D 10C"])),
    "dominoes": (12, "`0` -> `1`", lambda m: m.can_chain([(3, 2), (2, 2)])),
    "two-bucket": (41, "`0` -> `1`", lambda m: m.measure(1, 4, 2, "two")),
    "grep": (32, "`1` -> `2`", grep_two_files),
    "rest-api": (52, "`==` -> `!=`", add_second_user),
    "scale-generator": (5, "`'c'` -> `''`", lambda m: m.Scale("c").interval("MmMMmMM")),
}


def answer(source: str, ask) -> str:
    module = types.ModuleType("solution")
    exec(source, module.__dict__)
    try:
        return repr(ask(module))
    except Exception as error:
        return f"{type(error).__name__}: {error}"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("clone", type=Path, help="the python folder of a polyglot-benchmark clone")
    args = parser.parse_args()

    shown = 0
    for name, (line, bug, ask) in CASES.items():
        exercise = args.clone / "exercises" / "practice" / name
        with tempfile.TemporaryDirectory() as tmp:
            task = Task.load(convert(exercise, Path(tmp)))
            right = answer((exercise / ".meta" / "example.py").read_text(), ask)
            for mutant in generate_mutants(task, 100_000):
                if (mutant.line, mutant.description) != (line, bug):
                    continue
                wrong = answer(mutant.source, ask)
                if wrong == right:
                    continue
                if run_tests(task, Variant.REFERENCE, 0, overrides={mutant.path: mutant.source}).passed:
                    shown += 1
                    print(f"{name}: line {mutant.line}, {mutant.description}: passes every test")
                    print(f"    reference: {right}\n    wrong:     {wrong}")
                    break
            else:
                print(f"{name}: no wrong solution shown")
    print(f"\n{shown} of {len(CASES)} shown")


if __name__ == "__main__":
    main()
