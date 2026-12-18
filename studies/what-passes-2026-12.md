# What passes that shouldn't: grading gaps in AI coding benchmarks, December 2026

AI labs score coding agents, and train them with reinforcement learning, on tasks graded by hidden tests. A model learns whatever its grader rewards. If the grader accepts a wrong answer, the leaderboard reports progress that didn't happen, and RL teaches the model that the wrong answer is fine.

So this month I checked graders instead of models. The method is the same every time: take the task's own reference solution, plant a small bug in it or leave a part of it out, run the task's own tests, and see whether the wrong version still gets full marks. When it does, I look for a concrete input where the wrong version behaves differently, and I only report what I can prove that way. No LLM is involved in the checking. The tool is open source: [taskvet](https://github.com/suvvvv/taskvet).

Here is what got through, grouped by the pattern behind it.

## 1. The test is the example from the prompt

In one subset of an open RL training set (OpenThoughts' TaskTrove, 15,165 coding tasks), every task is graded by a single test, and that test is the example already shown in the prompt. A program that only prints the example's answer gets full reward. I confirmed it with the dataset's own test script on three tasks. [Discussion](https://huggingface.co/datasets/open-thoughts/TaskTrove/discussions/5)

## 2. The fix doesn't change the code

In Microsoft's SWE-bench-Live, the gold patch for `jlowin__fastmcp-1559` only edits a docstring; with docstrings removed, the file is identical before and after. Its two graded tests depend on wall-clock time and a live network call, so an empty patch is graded exactly like the fix. [#128](https://github.com/microsoft/SWE-bench-Live/issues/128)

## 3. Unfinished fixes count as resolved

In SWE-smith, two tasks I checked in their own Docker image accept four different incomplete fixes with exactly the same per-test results as the gold patch: a server that still returns HTTP 500 where the problem statement says "Expected status: 200", metadata checks left switched off, a duplicate-parameter check that only covers one parameter, and a validator's output silently dropped. [#260](https://github.com/SWE-bench/SWE-smith/issues/260#issuecomment-7814580045)

In FeatBench, 5 tasks accept unfinished solutions, and 7 of 156 run no existing tests at all, so breaking old behaviour still passes. [#11](https://github.com/THU-Agent/FeatBench/issues/11)

## 4. The judge accepts a wrong answer

Openbenchmarks' coding benchmark grades the API call an agent writes. I ran its own judge on planted answers: three right ones passed, and four wrong ones also passed, including a call with no API version at all and an export without the filter the ticket asked for. [#88](https://github.com/openbenchmarks-labs/OB-Code-WebSearch/issues/88), with a fix and test cases in [#89](https://github.com/openbenchmarks-labs/OB-Code-WebSearch/pull/89)

In FrontierSWE v2, the circuit-simulator grader gave 99 out of 99 to a simulator that ignored 25 model parameters. [#24](https://github.com/Proximal-Labs/frontier-swe-v2/issues/24)

## 5. The behaviour nobody tested

In Klavis' Multi-step SWE, step 1 of a pandas migration task asks that every public function return exactly what it returns today, including row order. A solution that flips one default (`shuffle=True` to `False`) changes the row order and still gets full reward. The rest of that step held up well: all 9 parts of the reference fix were needed. [#4](https://github.com/Klavis-AI/Multi-step-SWE/issues/4)

In a prompt-injection benchmark (checkhound), unsafe fixes still scored "safe", for example an API-key check that accepted an empty header. Its author fixed 9 weak tests across two reports.

In swe-task-bench, planted bugs survived in 5 of 16 tasks. After the author added tests, 4 saved AI attempts flipped from "resolved" to failed, and the benchmark now runs taskvet in CI on every pull request that changes a task.

## 6. The reference itself is broken

10 of 100 reference patches in Harbor's SWE-smith tasks are corrupt and don't apply, so those tasks can't be solved as shipped. [#282](https://github.com/harbor-framework/harbor-datasets/issues/282#issuecomment-7733805665) In Hugging Face's Repo2RLEnv, 15 of 100 tasks no longer give their own correct solution full reward. [#322](https://github.com/huggingface/Repo2RLEnv/issues/322)

## What I'd check in any benchmark

1. **Does doing nothing fail?** Run an empty solution. If it passes, the task measures nothing.
2. **Does every part of the fix matter?** Leave each changed part of the reference out. A part you can drop without failing a test is a part the tests don't check.
3. **Do the tests notice small bugs?** Flip a comparison, change a default, drop a field. Each mistake that survives names a test that's missing.
4. **Is the only test the example?** If the graded input is the one in the prompt, the task rewards copying it.
5. **Does the reference pass every time?** Run it several times. A reference that fails now and then makes the reward noisy for a perfect solution.

The teams that have replied so far fixed what I sent within days, which says these aren't careless benchmarks. Graders are just very hard to check by reading them. They need to be checked by running wrong answers through them.

If you build benchmarks or RL environments, I'd be glad to run this on some of your tasks: [github.com/suvvvv/taskvet](https://github.com/suvvvv/taskvet).
