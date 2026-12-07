# taskvet

**Vet coding-agent eval tasks before a model ever sees them.**

A coding task for evaluating or training an AI agent is usually three things: a repo to start from, a reference solution, and hidden tests that decide whether the agent succeeded. When any of these is subtly broken, the task quietly gives wrong scores. An agent that does nothing can get full marks, a correct agent can fail by bad luck, or the agent can simply read the answer.

These bugs are easy to make and hard to spot by reading the task. taskvet finds them by running the task.

```
$ taskvet check examples/flaky --runs 5
taskvet: slugify-flaky (5 runs per variant)

  ✓ PASS  Hidden tests are not in the starting repo: no hidden test is visible to the agent
  ✗ FAIL  Reference solution passes: tests exit with code 1
           failing: tests.test_textutil::test_tags_are_listed_in_order
  ✓ PASS  Tests fail without the solution: the unchanged repo fails the tests
  ✓ PASS  Tests check the change (fail -> pass): 1 test(s) go from failing to passing
           fail -> pass: tests.test_textutil::test_repeated_spaces_become_one_dash
           fails even with the solution: tests.test_textutil::test_tags_are_listed_in_order
  ✗ FAIL  Results are stable across runs: some results depend on the run
           reference result changes between runs (seed 0: fail, seed 1: pass, seed 2: fail, seed 3: pass, seed 4: pass)
           flaky on reference: tests.test_textutil::test_tags_are_listed_in_order (seed 0: failed, seed 1: passed, seed 2: failed, seed 3: passed, seed 4: passed)
           flaky on baseline: tests.test_textutil::test_tags_are_listed_in_order (seed 0: failed, seed 1: passed, seed 2: failed, seed 3: passed, seed 4: passed)
  ✓ PASS  Tests run well within the time limit: slowest run 0.1s of a 60s limit
  - SKIP  Tests catch small bugs in the solution: needs a passing reference solution

2 failed, 0 warning(s)
```

## What it checks

| Check | The bug it catches |
|---|---|
| **Hidden tests are not in the starting repo** | The agent can read the tests, or exact copies of them, and solve the task by reading the answer. Also warns about solution files that change nothing. |
| **Reference solution passes** | The task is broken: even the correct answer fails. |
| **Tests fail without the solution** | The tests pass on the unchanged repo, so an agent that does nothing scores full marks. |
| **Tests check the change (fail → pass)** | Lists which tests actually check the task (fail before, pass after) and which only guard against regressions (pass both ways). Fails if no test checks the change. |
| **Results are stable across runs** | Flaky tests. Each run uses a different `PYTHONHASHSEED`, so tests that depend on set or dict ordering are caught instead of passing by luck. |
| **Tests run well within the time limit** | Tests close to the limit time out on a slower grading machine. |
| **Tests catch small bugs in the solution** | Weak tests. taskvet plants small bugs in the lines the solution changes (`>=` to `>`, `+` to `-`, a constant changed, `return None`) and runs the tests on each. A bug the tests don't notice is a wrong solution an agent could submit and still pass. |

### Weak tests, found by planting bugs

Tests can pass on the reference and fail without it, and still let wrong answers through. Here the task says a score of 50 or more passes, but no test uses 50:

```
$ taskvet check examples/weak-boundary-test
taskvet: grade-weak-boundary-test (3 runs per variant)

  ✓ PASS  Hidden tests are not in the starting repo: no hidden test is visible to the agent
  ✓ PASS  Reference solution passes: 2 tests pass with the reference solution
  ✓ PASS  Tests fail without the solution: the unchanged repo fails the tests
  ✓ PASS  Tests check the change (fail -> pass): 2 test(s) go from failing to passing
           fail -> pass: tests.test_grading::test_high_score_passes
           fail -> pass: tests.test_grading::test_low_score_fails
  ✓ PASS  Results are stable across runs: identical results over 3 runs with different hash seeds
  ✓ PASS  Tests run well within the time limit: slowest run 0.1s of a 60s limit
  ! WARN  Tests catch small bugs in the solution: 4 of 6 planted bugs caught
           not caught: grading.py:3: `>=` -> `>`
           not caught: grading.py:3: `50` -> `51`
           each survivor is a change the tests can't see; add a test for it, or ignore it if the change is harmless

0 failed, 1 warning(s)
```

An agent that wrote `score > 50` would pass this task. Adding `assert grade(50) == "pass"` catches both survivors.

Every run builds a fresh copy of the task in a temporary directory, so runs can't affect each other.

## Study: 34 tasks from a real benchmark

I ran taskvet on the 34 Python tasks in Aider's polyglot benchmark. All of them pass the basic checks, but 78 of 1,165 planted bugs passed every test, and in at least 7 tasks a solution that gives wrong answers gets full marks. [Read the study](studies/polyglot-python.md).

## Install

Python 3.11 or later.

```bash
pip install git+https://github.com/suvvvv/taskvet
```

## Task layout

```
my-task/
    task.toml
    repo/        the code the agent starts from
    solution/    files that, copied over repo/, give the reference solution
    tests/       hidden tests, copied in only at grading time
```

```toml
# task.toml
name = "slugify-good"
test_command = "python -m pytest -q tests"
timeout_seconds = 60

# Optional: folder names, and where the hidden tests go in the workspace
# repo = "repo"
# solution = "solution"
# tests = "tests"
# tests_dest = "tests"
```

`python` in `test_command` runs with the interpreter taskvet runs under. Per-test results (the fail → pass check and per-test flakiness) need pytest for now. Other test runners still get the whole-run checks.

## Usage

```bash
taskvet check path/to/task                  # 3 runs per variant
taskvet check tasks/* --runs 10             # more runs catch rarer flakes
taskvet check path/to/task --mutants 50     # try more planted bugs (default 20, 0 to skip)
taskvet check path/to/task --json           # machine-readable report
```

The exit code is `0` when no check fails, `1` when one does, and `2` for an invalid task. That makes it easy to use in CI for a repository of tasks.

The [`examples/`](examples) folder has one good task and one task for each kind of bug.

## Roadmap

- Run tasks in a container with networking off, to catch tests that need the internet
- Leak checks for the task prompt, not only the repo
- Go, JavaScript and Java test runners
- A GitHub Action

Ideas and bug reports are welcome. Please open an issue.

## License

MIT
