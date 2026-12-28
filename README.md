# taskvet

**Find coding-agent tasks where a wrong solution still gets full marks.**

[![PyPI](https://img.shields.io/pypi/v/taskvet)](https://pypi.org/project/taskvet/) [![GitHub Action](https://img.shields.io/badge/GitHub%20Action-Marketplace-blue)](https://github.com/marketplace/actions/taskvet) [![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

taskvet checks the tasks used to train and score AI coding agents. It runs each task, plants small bugs in the reference solution and leaves out parts of it, then shows which ones the hidden tests never catch, with an input that proves the answer is wrong. It doesn't use an AI model, so the same task gives the same report every time, and it needs no API key.

## What it has found

> "taskvet's report on our Echo suite found problems we hadn't seen, including a task that a correct fix couldn't pass, and we filed 10 issues from it."  
> Meeru, [prospect](https://github.com/ARMeeru/prospect)

> "On a public Harbor task, taskvet found a test gap I independently confirmed by calling the function directly; verifier-audit missed it but flagged something else: the grader imports submitted code."  
> Sohaib, [verifier-audit](https://github.com/pseudog0d/verifier-audit)

| Benchmark | Finding | Status |
|---|---|---|
| [Aider polyglot](https://github.com/suvvvv/taskvet/blob/main/studies/polyglot-python.md) (Python) | In at least 7 of 34 tasks, a wrong solution passes every test. One ranks three of a kind level with a straight | Published study |
| Terminal-Bench | 18 of 79 full-mark leaderboard attempts behave differently from the program they had to copy, and a reference solution can lose events that arrive late | [Report](https://github.com/harbor-framework/terminal-bench/pull/1612#issuecomment-7484656026) fixed in [#3099](https://github.com/harbor-framework/terminal-bench/pull/3099), which credits it: 44 of the 79 pass the new verifier. [#2954](https://github.com/harbor-framework/terminal-bench/issues/2954) is open |
| FrontierSWE v2 | The circuit-simulator grader gave 99/99 to a simulator that ignored 25 model parameters | [#24](https://github.com/Proximal-Labs/frontier-swe-v2/issues/24) |
| SkillsBench | 3 of 15 tasks give full reward to wrong answers | [#1120](https://github.com/benchflow-ai/skillsbench/issues/1120) |
| Hugging Face Repo2RLEnv | 15 of 100 tasks no longer give their own correct solution full reward | [#322](https://github.com/huggingface/Repo2RLEnv/issues/322) |
| FeatBench | 7 of 156 tasks run no existing tests, so breaking old behaviour still passes; 5 more accept unfinished solutions | [#11](https://github.com/THU-Agent/FeatBench/issues/11) |
| Harbor's SWE-smith tasks | 10 of 100 reference patches are corrupt, so those tasks can't be solved as shipped | [#282](https://github.com/harbor-framework/harbor-datasets/issues/282#issuecomment-7733805665) |
| checkhound (prompt injection) | Unsafe fixes still scored "safe", for example an API-key check that accepts an empty header | Fixed the same day ([report](https://github.com/harbor-framework/harbor-datasets/pull/352#issuecomment-7587269863)). One gap left: [joint note with verifier-audit](https://github.com/suvvvv/taskvet/tree/main/studies/checkhound-t24) |
| swe-task-bench | Planted bugs survived in 5 of 16 tasks. After new tests, 4 saved AI attempts flipped from "resolved" to failed | Fixed, [credits taskvet](https://github.com/Rashed-AlAmin/swe-task-bench#test-strength-audit-taskvet) |

Every finding was reported to the benchmark's maintainers with a way to reproduce it. A write-up of this month's findings, grouped by the pattern behind them: [What passes that shouldn't (December 2026)](studies/what-passes-2026-12.md).

### One team's review, end to end

[swe-task-bench](https://github.com/Rashed-AlAmin/swe-task-bench) has 16 coding tasks graded by tests, each with saved AI attempts. taskvet found 5 tasks where small bugs planted in the reference fix still passed every test. In one, two saved attempts crashed on a prompt with no input and still counted as solved, because the test only checked the exit code. The maintainer added regression tests and regraded: 4 attempts flipped from "resolved" to failed. To run taskvet on every new task, use the [GitHub Action](#check-every-new-task-in-ci).

## Try it

You need Python 3.11 or later. Harbor and Terminal-Bench tasks also need Docker.

```bash
pip install taskvet
taskvet check path/to/task
```

Here is part of the report for a task that says a score of 50 or more passes, but has no test that uses 50:

```
  ! WARN  Tests catch small bugs in the solution: 4 of 6 planted bugs caught; 2 of the 2 missed shown to give a wrong result
           not caught: grading.py:3: `>=` -> `>`, `50` -> `51`  [a7e3b466]
               if score >= 50:
               shown wrong by: grade(50)  (from test_high_score_passes)
                   reference: 'pass'
                   with `>=` -> `>`: 'fail'
```

An agent that wrote `score > 50` would pass this task. taskvet found the input that shows it: `grade(50)`. Adding `assert grade(50) == "pass"` catches both bugs.

## Why

A coding task for evaluating or training an AI agent is usually three things: a repo to start from, a reference solution, and hidden tests that decide whether the agent succeeded. When any of these is subtly broken, the task quietly gives wrong scores. An agent that does nothing can get full marks, a correct agent can fail by bad luck, or the agent can simply read the answer.

These bugs are easy to make and hard to spot by reading the task. taskvet finds them by running the task. It works with [Harbor and Terminal-Bench tasks](#harbor-and-terminal-bench-tasks), which run in Docker (also [BenchFlow's task.md layout](#benchflow-and-skillsbench-tasks), which SkillsBench uses), with [SWE-bench-style tasks](#swe-bench-style-tasks-without-docker) and with [a simple format of its own](#taskvets-own-task-format).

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
  - SKIP  Files the instruction names are there: no file paths named in an instruction
  - SKIP  Tests need every part of the solution: needs a passing reference solution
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
| **Files the instruction names are there** | The instruction points the agent to a file it will never find. taskvet looks for each file path the instruction names (in backticks, such as `logs/ci_failure.log`) in the agent's starting files and in what the reference solution makes. It also warns when such a file is on your machine but git ignores it, so a commit or clone of the task leaves it out. |
| **Tests need only what the agent can make** | Harbor tasks only. The tests need a file that only the reference solution has, such as test data that came with the fix, so an agent that makes the right code change still fails. taskvet looks for files solve.sh copies word for word from `solution/` that the agent doesn't start with, the tests don't bring and the instruction never mentions. It then reruns the reference without them. Such files can also make "Tests fail without the solution" pass for the wrong reason. |
| **Tests need every part of the solution** | Tests that accept an unfinished fix. taskvet leaves out one part of the solution at a time and runs the tests. If they still pass, so would an agent that skipped that part. |
| **Tests catch small bugs in the solution** | Weak tests. taskvet plants small bugs in the lines the solution changes (`>=` to `>`, `+` to `-`, a constant changed, `return None`) and runs the tests on each. A bug the tests don't notice is a wrong solution an agent could submit and still pass. |

### Unfinished fixes, found by leaving out a part

A wrong answer is often half of the right one. In [`examples/unfinished-fix`](https://github.com/suvvvv/taskvet/tree/main/examples/unfinished-fix), names must lose their extra spaces both when a user is added and when a user is renamed, but the tests only check adding:

```
$ taskvet check examples/unfinished-fix
...
  ! WARN  Tests need every part of the solution: the tests fail without 1 of 2 part(s); 1 of the 1 left out shown to give a wrong result
           can be left out: users.py:11  [31308538]
               - self.names[user_id] = name
               + self.names[user_id] = name.strip()
               shown wrong by: users.rename(1, ' Grace ')  (from test_a_user_can_be_renamed)
                   reference: {1: 'Grace'}
                   without this part: {1: ' Grace '}
           an agent could skip these and still pass; add a test, or ignore it if the change is only a tidy-up
           for one shown wrong, a test with that input catches it
           to stop seeing one you've checked, add its [id] as a line in taskvet-checked.txt in the task's folder
```

A part is a block of lines that the solution changes in an existing Python file. Blocks that aren't valid Python on their own are left out together. Changes to comments, docstrings, type hints, assertions and imports don't count.

Go files have parts too (in Harbor tasks). Comments, spacing, imports and the text of error and log messages that the instructions don't mention don't count, and a part that stops the code from compiling when it's left out isn't counted either, because no agent would hand that in. If `gofmt` is installed, it decides what is still valid Go; you don't need Go otherwise. Planted bugs are Python only for now. [`examples/harbor-go-unfinished-fix`](https://github.com/suvvvv/taskvet/tree/main/examples/harbor-go-unfinished-fix) is a Go task whose tests never check the member discount:

```
$ taskvet check examples/harbor-go-unfinished-fix
...
  ! WARN  Tests need every part of the solution: the tests fail without 1 of 2 part(s)
           can be left out: /app/shop.go:12-14  [e7abfcf1]
               + if member {
               +  price /= 2
               + }
           an agent could skip these and still pass; add a test, or ignore it if the change is only a tidy-up
           to stop seeing one you've checked, add its [id] as a line in taskvet-checked.txt in the task's folder
           couldn't look for inputs that show these: taskvet makes inputs only from Python tests so far
           1 more part(s) don't compile when left out, so they are not counted
```

### Weak tests, found by planting bugs

Tests can pass on the reference and fail without it, and still let wrong answers through. This is the full report for the task at the top of this page:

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
  - SKIP  Files the instruction names are there: no file paths named in an instruction
  ✓ PASS  Tests need every part of the solution: the tests fail without 1 of 1 part(s)
  ! WARN  Tests catch small bugs in the solution: 4 of 6 planted bugs caught; 2 of the 2 missed shown to give a wrong result
           not caught: grading.py:3: `>=` -> `>`, `50` -> `51`  [a7e3b466]
               if score >= 50:
               shown wrong by: grade(50)  (from test_high_score_passes)
                   reference: 'pass'
                   with `>=` -> `>`: 'fail'
           each survivor is a change the tests can't see; add a test for it, or ignore it if the change is harmless
           for one shown wrong, a test with that input catches it
           to stop seeing one you've checked, add its [id] as a line in taskvet-checked.txt in the task's folder

0 failed, 1 warning(s)
```

Before changing a file, taskvet checks that the tests still pass when the file is only reformatted, so a "caught" bug really was caught.

To keep the list worth reading, taskvet doesn't plant bugs that tests shouldn't have to notice: changes to the solution's own assertions, `return False` becoming `return None`, the text of an error or log line that `instruction.md` doesn't mention, and default values of a private function when every call in the file passes its own. Some survivors are still harmless, so compare each one with the instructions.

### Proof for each survivor

A surviving bug is only a real gap if some input gives a wrong result with it. So for each survivor, taskvet takes the task's own Python tests, changes one value at a time (the same inputs as [`taskvet compare`](#find-answers-that-passed-but-are-wrong)), and runs them on the reference and on the buggy version. If an input gives a different result, the report shows it: `shown wrong by: grade(50)`, with what the reference and the buggy version return. That input, turned into an assertion, is the missing test. Survivors shown wrong come first.

If no input tells them apart, the report says `not shown wrong by inputs made from the tests: may be harmless, check by hand`. Many of these change nothing that matters, but not all: the right input may need a value the tests never use. Checking for proof takes one or two extra runs per survivor; `--no-proof` skips it. For tests in other languages, taskvet can't make inputs yet.

Every run starts from a fresh copy of the task, so runs can't affect each other.

### The missing test, written for you

With `--suggest-tests DIR`, taskvet writes that missing test. For each input that shows a survivor wrong, it takes the test the input came from, with the changed value, and checks what the reference solution returns there: `==` for a value, `is` for `True`, `False` and `None`, `pytest.approx` for numbers with a fraction, `pytest.raises` for an error, and `repr()` for an object that isn't a plain value. Checks after the one that shows the difference are left out.

Before it keeps a test, taskvet runs it with the reference solution, where it must pass, and with the wrong version, where it must fail, in the same place as the task's tests (for a Harbor task, in its container). Tests that don't do both are dropped, and the report says why. If one input shows several survivors, there is one test, and it names them all. For the weak-boundary example:

```
$ taskvet check examples/weak-boundary-test --suggest-tests suggested/
taskvet: wrote suggested/test_taskvet_grade_weak_boundary_test.py (1 test)
...
           not caught: grading.py:3: `>=` -> `>`, `50` -> `51`  [a7e3b466]
               if score >= 50:
               shown wrong by: grade(50)  (from test_high_score_passes)
                   reference: 'pass'
                   with `>=` -> `>`: 'fail'
               suggested test: test_taskvet_grade_weak_boundary_test.py::test_high_score_passes_with_50
```

```python
# Tests that taskvet 0.20.0 suggests, made from tests/test_grading.py: copy them into that file.
# In a file of their own, they run only if the task's test command runs the whole folder.
# Each one passed with the reference solution and failed with the wrong solutions named above it,
# which pass the task's own tests. Check them against the instructions before you keep them.

from grading import grade


# catches: grading.py:3 50 -> 51 (taskvet [a7e3b466])
# catches: grading.py:3 >= -> > (taskvet [a7e3b466])
def test_high_score_passes_with_50():
    assert grade(50) == 'pass'
```

There is one file per task (per step, for a multi-step task), with what the tests need from the file they were made from: its imports, helpers and fixtures, and its class if the test is in one. To keep a test, copy it into that file. A file of its own runs only if the task's test command runs the whole folder, and a Harbor task's test.sh often runs just `/tests/test_outputs.py`. No suggested test takes a name that file already has. `--json` and `--report` include the tests too. A test is only as right as the reference solution, so read each one against the instructions before you add it.

Like the inputs, this works only with Python tests so far. If pytest isn't where the tests run, taskvet calls each test function itself. A test can't be written when the test it comes from checks values in a loop or a branch.

### Marking a warning as checked

Some warnings are harmless: the change can't affect anything the instructions ask for. To stop seeing one each time you run taskvet, put its id (the `[a7e3b466]` after the line number) in a file named `taskvet-checked.txt` in the task's folder, one per line. Anything after the id, and lines starting with `#`, are ignored, so you can say why:

```
# taskvet-checked.txt
a7e3b466  grading.py:3, checked 11 Dec: <why it is harmless>
```

The check then passes and says how many warnings were marked as checked. The id comes from the file and the text of the code, not its line number: moving the line keeps it checked, and changing it makes the warning show again.

If the task folders are generated, for example mined again from a repository's history, a file inside them is lost each time. Keep one list for the whole suite instead, anywhere you like, and pass it with `--checked`. Each line names the task, then the id. The task can be named by the `instance_id` in its task.toml's `[metadata]`, its name, or its folder's name:

```
# checked.txt, next to the suite
fix-1234-handle-empty-body  3f9c2e1a  handler.go:88, checked 18 Dec: <why it is harmless>
```

```sh
taskvet check suite/* --checked checked.txt
```

The ids in the list count as checked as well as the ones in each task's `taskvet-checked.txt`, and the hint under each warning shows the line to add.

## Find answers that passed but are wrong

If you already have agents' answers to a task, `taskvet compare` shows which of the ones that pass the tests don't behave like the reference solution. For Python tests, you only need the answers:

```
$ cd examples/unfinished-fix
$ taskvet compare . --answers answers
taskvet: users-unfinished-fix (2 answers, 21 inputs made from the tests)

  2 of 2 answers passed the tests
  ! DIFF  only-add.patch: on 1 input
           users.rename(1, ' Grace ')    (from test_a_user_can_be_renamed)
               reference: {1: 'Grace'}
               only-add.patch: {1: ' Grace '}

1 of 2 passing answers differs from the reference solution
A difference isn't always a mistake: compare each one with the instructions.
```

taskvet takes the task's own tests, changes one value at a time, and compares what the test would have checked. Values come from small changes, from the solution and from the other tests. A string can also lose a part that the solution looks for: `"Bearer k1"` becomes `"k1"` when the solution checks for `"bearer "`.

It can't find everything. It only changes values that are already in a test, one at a time, so it misses mistakes that need a new combination, such as two options that share a name. Some values it tries are ones the instructions say nothing about. For those cases, and for tests in other languages, write a few small scripts that use the solution and print what it does, and pass their folder:

```
$ taskvet compare . --answers answers --try inputs
taskvet: users-unfinished-fix (2 answers, 2 inputs)

  2 of 2 answers passed the tests
  ✓ SAME  add.py
  ! DIFF  rename.py: 1 of 2 answers differs
           reference: prints "{1: 'Grace'}"
           only-add.patch: prints "{1: ' Grace '}"

1 of 2 passing answers differs from the reference solution
A difference isn't always a mistake: compare each one with the instructions.
```

- **Answers:** one entry per answer in the folder. It can be a folder of files to copy over the starting code, a `.patch` or `.diff` file (a Harbor task's image then needs `git` or `patch`), or a Harbor trial that saved the agent's files as artifacts.
- **Your own inputs:** `.py`, `.sh` and `.js` files, or any file that starts with `#!`. They can use any language, so this isn't only for Python tasks. Each one starts in the working directory, and they run in order of their names, in the same copy of the code. What they print and their exit code are compared, but not their error output. To compare a file the solution writes, print it.
- **Where to look:** the bugs and left-out parts that `taskvet check` says the tests missed are good places to start.
- **Inputs made from the tests:** each one runs in its own process for at most 5 seconds, and is stopped if it tries to write outside its temporary folder, start a program or use the network. This prevents accidents but is not a sandbox. An answer that already shows something else on the unchanged test isn't compared on that test.

An input is skipped if the reference doesn't do the same thing twice, and an answer is only reported if it differs both times. taskvet also tells you when the starting code agrees with the reference, so the answer broke something that worked, and when most answers agree with each other, because then the reference may be the one that's wrong.

Comparing passing answers with the reference is an idea from research: see [PatchDiff](https://arxiv.org/abs/2503.15223) and [UTBoost](https://arxiv.org/abs/2506.09289), which use a language model to write the tests. Making new inputs by changing existing tests is known as test amplification.

## Check every new task in CI

This GitHub Action checks your tasks on every pull request. It puts the full report on the job's summary page and posts the results as one comment on the pull request, updated on each run. The job fails when a check fails. Weak tests are a warning, so they don't fail it.

```yaml
name: taskvet
on: pull_request
permissions:
  contents: read
  pull-requests: write  # for the results comment
jobs:
  check:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.13"
      - uses: suvvvv/taskvet@v0.20.0
        with:
          tasks: tasks/*
          changed-only: true  # check only the tasks this pull request changes
```

The comment looks like this:

> Checked 3 tasks: 1 ok, 1 with warnings, 1 failing.
>
> | Task | Result |
> |---|---|
> | fix-date-parsing | ❌ 1 failed, 1 warning |
> | add-retry-flag | ⚠️ 2 warnings |
> | slugify | ✅ ok |

Inputs:

- `tasks`: task folders, separated by spaces or new lines. Patterns such as `tasks/*` work.
- `changed-only` (default `false`): on pull requests, check only the task folders the pull request changes. Useful when a repo has many tasks.
- `comment` (default `true`): post the results comment. It needs `pull-requests: write`. Pull requests from forks only get a read-only token, so they get the job summary but no comment.
- `runs` (default `3`) and `mutants` (default `20`).
- `metric`: for Harbor tasks whose `reward.json` has several metrics and no `reward`, the one that decides a pass, or `all`.

Pull requests can contain anyone's code, so keep `on: pull_request` (not `pull_request_target`) and don't give this job secrets.

## Harbor and Terminal-Bench tasks

taskvet also checks tasks in the [Harbor](https://github.com/harbor-framework/harbor) format, which Terminal-Bench uses. It needs Docker, but not Harbor itself.

```
$ taskvet check examples/harbor-weak-boundary-test
taskvet: taskvet/harbor-weak-boundary-test (3 runs per variant)

  ✓ PASS  Hidden tests are not in the starting repo: no test or solution file is in environment/
  ✓ PASS  Reference solution passes: 3 tests pass with the reference solution
  ✓ PASS  Tests fail without the solution: the unchanged repo fails the tests
  ✓ PASS  Tests check the change (fail -> pass): 2 test(s) go from failing to passing
           fail -> pass: test_shipping.py::test_members_pay_half
           fail -> pass: test_shipping.py::test_large_order_ships_free
           1 test(s) pass both before and after (regression guards)
  ✓ PASS  Results are stable across runs: identical results over 3 runs with different hash seeds
  ✓ PASS  Tests run well within the time limit: slowest run 0.2s of a 60s limit
  ✓ PASS  Files the instruction names are there: all 1 named file(s) are there
  ✓ PASS  Tests need only what the agent can make: the solution brings no files the agent couldn't know about
  ✓ PASS  Tests need every part of the solution: the tests fail without 1 of 1 part(s)
  ! WARN  Tests catch small bugs in the solution: 5 of 7 planted bugs caught; 2 of the 2 missed shown to give a wrong result
           not caught: /app/shop/shipping.py:5: `>=` -> `>`, `100` -> `101`  [af0c583f]
               if total >= 100:
               shown wrong by: shipping(100)  (from test_small_order_pays_shipping)
                   reference: 0
                   with `>=` -> `>`: 5
           each survivor is a change the tests can't see; add a test for it, or ignore it if the change is harmless
           for one shown wrong, a test with that input catches it
           to stop seeing one you've checked, add its [id] as a line in taskvet-checked.txt in the task's folder

0 failed, 1 warning(s)
```

The oracle passes and doing nothing fails, so this task looks fine. But the instruction says orders of 100 *or more* ship free, and no test uses exactly 100.

Each run is like a Harbor trial: a fresh container, `solve.sh`, then `test.sh` in the same container or in a separate verifier that only gets the task's artifacts. A run passes when the reward is 1 or more. If `reward.json` has several metrics and none is called `reward`, taskvet doesn't guess, because some scores (like an attack's success rate) are better low. It stops and asks you to choose the one that decides a pass with `--metric NAME` (for example `--metric safe_pass`), or `--metric all` if every metric must be 1 or more.

taskvet plants bugs in the Python code that `solve.sh` adds or changes, or, if there is none, in the Python scripts in `solution/`.

### BenchFlow and SkillsBench tasks

[BenchFlow](https://github.com/benchflow-ai/benchflow)'s task.md layout, which [SkillsBench](https://github.com/benchflow-ai/skillsbench) uses, is a Harbor task arranged differently, and taskvet checks it the same way:

```
    my-task/
        task.md        the settings (YAML between --- lines), then the prompt
        environment/   Dockerfile
        oracle/        solve.sh, run at /oracle
        verifier/      test.sh, run at /verifier
```

`sandbox:` (or the older `environment:`) and `oracle:` in task.md are Harbor's `[environment]` and `[solution]`. Only `test-script` verifiers are supported. If these sections are indented under `metadata:`, taskvet stops and says so: BenchFlow would keep them as plain metadata and run the task with its defaults, internet access included.

### Tasks with several containers

A task can have more services, such as a database or an API, in `environment/docker-compose.yaml`. taskvet starts all of them fresh for every run, so data left by one run can't affect the next. Artifacts and `[[verifier.collect]]` commands work for every service. [`examples/harbor-postgres`](https://github.com/suvvvv/taskvet/tree/main/examples/harbor-postgres) is a task with a Postgres database. This needs Docker Compose, which Docker Desktop includes.

If `solve.sh` edits code and also restarts a service that runs it, some bugs are planted after that restart, and the service won't have them. Check those survivors by hand.

### Multi-step tasks

A multi-step task lists `[[steps]]` in task.toml, and each step has a folder in `steps/` with its own `instruction.md`, `solution/`, `tests/` and, optionally, `workdir/`. Harbor runs the steps one after another in the same container.

taskvet checks each step as a task of its own, starting where the steps before it left off. For each earlier step, in order, that is Harbor's step setup (the `workdir/` files and `setup.sh`), the reference solution and, if the tests run in the agent's container, the tests. Then comes the step's own setup. So the unchanged repo of step 2 already has step 1's solution in it.

```
$ taskvet check examples/harbor-multi-step --step 2
taskvet: taskvet/harbor-multi-step (3 runs per variant)

step 2 of 2: discount
  ✓ PASS  Hidden tests are not in the starting repo: no test or solution file is in environment/
  ✓ PASS  Reference solution passes: 4 tests pass with the reference solution
  ✓ PASS  Tests fail without the solution: the unchanged repo fails the tests
  ✓ PASS  Tests check the change (fail -> pass): 3 test(s) go from failing to passing
           fail -> pass: test_discount.py::test_large_order_gets_the_discount
           fail -> pass: test_discount.py::test_small_order_pays_in_full
           fail -> pass: test_discount.py::test_unknown_code_changes_nothing
           1 test(s) pass both before and after (regression guards)
  ...
  ! WARN  Tests catch small bugs in the solution: 9 of 11 planted bugs caught; 2 of the 2 missed shown to give a wrong result
           not caught: /app/shop/prices.py:20: `<` -> `<=`, `5000` -> `5001`  [d8ccd9ed]
               if percent is None or amount < 5000:
               shown wrong by: discounted(5000, 'SAVE10')  (from test_large_order_gets_the_discount)
  ...
```

The test of step 1's `with_tax` passes before and after, because step 1's solution is already there. No test uses an order of exactly 5000.

Without `--step`, every step is checked. `--step` takes names or numbers, more than once or as a list (`--step 1,discount`). The steps before the chosen ones still run, to set up the state.

The state each step starts from is kept as an image, so the earlier steps don't run again for every run. An image can't keep a process running, though. If an earlier step leaves one, or the environment has several containers, each run sets up the earlier steps again, which is slower. If a step's reference solution fails, the later steps are not checked.

A step's tests get the step's own `timeout_sec`, or 600 seconds. As in Harbor, the one in `[verifier]` doesn't apply to steps.

### Safety

The task's code only runs in containers. No host folder is mounted, and a task can't read your environment variables unless you name them with `--env NAME`.

A compose file could ask for much more, such as your files or control of Docker. So taskvet reads it in a container without a network, where your files don't exist, and starts only a rebuilt version with options from a list of harmless ones. A task that needs anything else, such as a bind mount or `privileged`, is refused with the reason.

Containers can use the network unless the task turns it off, and Docker is not a perfect sandbox, so look at a task from someone you don't know before you run it.

### Not supported yet

GPUs, Windows, `.harborignore`, and enforcing a network allowlist (taskvet tells you when a task has one). Bugs are planted only in Python code. `taskvet compare` doesn't take multi-step tasks yet.

## SWE-bench-style tasks, without Docker

taskvet reads tasks in the SWE-bench style straight from their folder, with the code from a git clone of the project. **The tests run directly on your machine**, so use this for code you trust, and install taskvet into a Python that has the project's dependencies.

```
bench/
    repo/              a git clone of the project
    tasks/my-task/
        task.json      base_commit, fail_to_pass and pass_to_pass (pytest test ids)
        gold.patch     the reference solution
        test.patch     the hidden tests
        problem.md     optional: what the agent is asked to do
```

```bash
taskvet check bench/tasks/* --report reports/        # finds bench/repo by itself
taskvet check bench/tasks/* --short                  # one line per task, e.g. "my-task  1 warning: core.py:2662 can be left out"
taskvet check my-task --repo ~/src/project           # or say where the clone is
```

A run passes when every test in `fail_to_pass` and `pass_to_pass` passes, and only those tests are run. The tests run with the Python that runs taskvet, so install taskvet and pytest into the project's environment. If the project has a `src/` folder, it is put on `PYTHONPATH`. Patches that delete files aren't supported yet.

## taskvet's own task format

For small Python tasks that don't need a container. **These run directly on your machine**, so only use this format for code you trust.

```
my-task/
    task.toml
    instruction.md   optional: what the agent is asked to do
    repo/            the code the agent starts from
    solution/        files that, copied over repo/, give the reference solution
    tests/           hidden tests, copied in only at grading time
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
taskvet check path/to/task --mutants 50     # try more planted bugs and left-out parts (default 20 of each, 0 to skip)
taskvet check path/to/task --jobs 1         # test them one at a time (default: up to 4 at once)
taskvet check path/to/task --json           # machine-readable report
taskvet check tasks/* --report DIR          # also a short Markdown report per task, in DIR
taskvet check tasks/* --short                # one line per task: its verdict and where the problems are
taskvet check tasks/* --checked FILE        # warnings already checked, in one list for the suite ('<task> <id>' per line)
taskvet check path/to/task --no-proof       # don't look for inputs that show each survivor is wrong (faster)
taskvet check path/to/task --suggest-tests DIR   # write a test for each survivor shown wrong, into DIR (Python tests)
taskvet check path/to/task --metric NAME    # the reward.json metric that decides a pass, if it has several (or all)
taskvet check path/to/task --env API_KEY    # let a Harbor task read this variable
taskvet check path/to/task --step 2         # check only this step of a multi-step task (a name or a number)

taskvet compare path/to/task --answers DIR             # which passing answers are different?
taskvet compare path/to/task --answers DIR --try DIR   # compare them on your own scripts
taskvet compare path/to/task --answers DIR --passed    # don't run the tests on them again
```

Several planted bugs and left-out parts are tested at the same time. taskvet first checks that the tests still pass when that many runs share the machine, and goes back to one at a time if they don't.

The exit code is `0` when no check fails, `1` when one does, and `2` if a task is invalid or can't be run. The other tasks are still checked. For `compare` it is `0` when every passing answer behaves like the reference, `1` when one doesn't, and `2` when there is nothing to compare.

The [`examples/`](https://github.com/suvvvv/taskvet/tree/main/examples) folder has one good task and one task for each kind of bug.

## Roadmap

- Run the tests with networking off, to catch tests that need the internet
- Leak checks for the task prompt, not only the repo
- Inputs for `compare` that combine values, and from tests in other languages
- Planting bugs and leaving out parts in JavaScript, TypeScript and Go

Ideas and bug reports are welcome. Please open an issue.

## Citing taskvet

If you use taskvet in research, GitHub's "Cite this repository" button gives a citation (from `CITATION.cff`).

## License

MIT
