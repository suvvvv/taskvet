# Can a wrong solution get full marks? Vetting 34 coding-benchmark tasks

Aider's [polyglot benchmark](https://github.com/Aider-AI/polyglot-benchmark) is a popular open benchmark for AI coding agents. Its Python part has 34 tasks, built from [Exercism](https://exercism.org) exercises. Each has a starting file, a reference solution and a test file. An agent passes a task when its code passes the tests.

I ran taskvet on all 34 (benchmark commit `7e0611e`).

## The basics hold up

| Check | Result |
|---|---|
| Hidden tests are not in the starting repo | 34 of 34 pass |
| Reference solution passes | 34 of 34 pass |
| Tests fail without the solution | 34 of 34 pass |
| Tests check the change (fail → pass) | 34 of 34 pass |
| Results are stable across runs (5 runs) | 34 of 34 pass |
| Tests run well within the time limit (20s) | 34 of 34 pass |

That's a well-built benchmark. No task can be passed by doing nothing, and none is flaky with its reference solution.

## Planting bugs

Then taskvet planted 1,165 small bugs in the reference solutions, one at a time, and ran the tests on each. The tests caught 1,087. **78 planted bugs, in 21 tasks, still passed every test.**

A surviving bug isn't automatically a problem. Some change nothing that matters, such as a price that is never used or an internal `return False` that becomes `return None`. So for the most suspicious survivors, I compared the buggy solution with the reference on valid inputs the tests don't include, and checked the differences against each task's instructions.

## 7 tasks where a wrong solution passes every test

| Task | What the wrong solution gets wrong | Example | Correct | Wrong solution |
|---|---|---|---|---|
| **connect** | Misses a neighbour in one direction, so it doesn't see a finished connection | `O X . .` / ` O O X .` | O wins | nobody wins |
| **poker** | Ranks three of a kind level with a straight | `KH 9H QD KC KS` vs `QS 8C JD 9D 10C` | the straight wins | three kings win |
| **dominoes** | Returns "chains" that aren't valid loops | `(3,2) (2,2)` | no chain | a chain |
| **two-bucket** | Gives up on a solvable puzzle | buckets 1 and 4, goal 2, start with two | 4 moves | error: "No more moves!" |
| **grep** | Leaves out file names when searching exactly two files | two files, one match each | `a.txt:hello` | `hello` |
| **rest-api** | Can't create a user when other users already exist | add Bob when Adam exists | Bob is created | nothing is created |
| **scale-generator** | Writes a flat key with sharps. Six of the twelve flat keys in the instructions can be broken this way (B♭, A♭, G♭, c, f, e♭) | C minor (`c`) | C D E♭ F G A♭ B♭ C | C D D♯ F G G♯ A♯ C |

Each example is one planted bug in the reference solution, and it passes all of the benchmark's own tests for that task. An agent that made the same mistake would be scored as correct. Often the gap is one missing case. For example, the only test that compares a straight with three of a kind uses three fours, which lose to the straight anyway.

**A test that only sometimes catches a bug.** In **robot-name**, a planted bug makes some names malformed, with an extra digit. The tests generate random names, so they only sometimes notice. The buggy solution passed 21 of 30 runs. taskvet's stability check runs the reference solution several times, but not the planted bugs, so it can't see this yet.

**A bug in a reference solution.** In **affine-cipher**, the reference rejects the key `a = 1`, although 1 and 26 are coprime and the instructions allow it. No test uses `a = 1`, so this doesn't affect scores.

**One is already fixed at the source.** Exercism has since added two-bucket tests that catch the bug above, but the benchmark's copy of the tests is older. The other six wrong solutions also pass Exercism's current tests (commit `9cdb9ea`, checked on 7 December 2026).

## What this does and doesn't show

- It shows that passing these tests doesn't always mean the solution is correct. It doesn't show how often agents actually make these mistakes, or that any benchmark ranking is wrong.
- The tests come from Exercism, where they're written to help people learn, not to grade agents. They do that job well.
- Seven is a minimum. I only counted tasks where I could show a valid input with a wrong answer, and I didn't fully investigate every survivor.

## Related work

- In November 2026, [tick-ai](https://github.com/Aider-AI/polyglot-benchmark/issues/17) reported the same kind of gap in this benchmark's JavaScript tasks, including the same rest-api bug ([#24](https://github.com/Aider-AI/polyglot-benchmark/issues/24)).
- Researchers have found weak tests in SWE-bench Verified too, and used modified solutions to strengthen them: [SWE-ABS](https://arxiv.org/abs/2603.00520) and [Probe to Generate](https://arxiv.org/abs/2604.01518).

## Reproduce it

```bash
git clone https://github.com/suvvvv/taskvet && cd taskvet
pip install -e . pytest
git clone --depth 1 https://github.com/Aider-AI/polyglot-benchmark
python studies/exercism.py polyglot-benchmark/python --runs 5 --mutants 300 --results polyglot.json
```

The numbers in this study are from taskvet 0.2.0. Later versions leave out some harmless bugs and list the rest by line, so they report fewer. To get the same numbers, run `git checkout 12c2871` in the taskvet folder first.

To see the seven wrong solutions pass the tests and then give the wrong answers in the table:

```bash
python studies/polyglot_wrong_solutions.py polyglot-benchmark/python
```

`studies/exercism.py` also runs on the full [Exercism Python track](https://github.com/exercism/python). There, taskvet flags two exercises, `ledger` and `markdown`, where the starting code already passes every test. That's by design, because they're refactoring exercises, but in a benchmark an agent that did nothing would pass them. The polyglot benchmark doesn't include either one.
