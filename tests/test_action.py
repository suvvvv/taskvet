"""The script behind the GitHub Action."""

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def run_action(tmp_path, tasks, cwd=ROOT):
    # The action calls `python`, so make that the interpreter running the tests
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "python").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    (bin_dir / "python").chmod(0o755)
    summary = tmp_path / "summary.md"
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "PYTHONPATH": str(ROOT / "src"),
        "GITHUB_STEP_SUMMARY": str(summary),
        "TASKS": tasks,
        "RUNS": "2",
        "MUTANTS": "0",
    }
    result = subprocess.run(["bash", str(ROOT / "action.sh")], cwd=cwd, env=env, capture_output=True, text=True)
    return result, summary.read_text() if summary.exists() else ""


def test_good_task_passes_and_is_in_the_summary(tmp_path):
    result, summary = run_action(tmp_path, "examples/good")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "slugify-good" in result.stdout
    assert "slugify-good" in summary


def test_a_bad_task_fails_the_job(tmp_path):
    result, summary = run_action(tmp_path, "examples/good\nexamples/tests-pass-without-fix")
    assert result.returncode == 1
    assert "slugify-good" in summary
    assert "FAIL" in summary


def test_a_pattern_skips_files(tmp_path):
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    (tasks / "README.md").write_text("not a task")
    (tasks / "good").symlink_to(ROOT / "examples" / "good")
    result, _ = run_action(tmp_path, "tasks/*", cwd=tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr


def test_a_pattern_that_matches_nothing_is_an_error(tmp_path):
    result, _ = run_action(tmp_path, "no-such-folder/*")
    assert result.returncode == 2
    assert "no task folders" in result.stdout


def test_a_misspelled_folder_is_an_error(tmp_path):
    result, summary = run_action(tmp_path, "examples/goood")
    assert result.returncode == 2
    assert "goood" in summary
