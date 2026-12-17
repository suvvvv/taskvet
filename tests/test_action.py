"""The script behind the GitHub Action."""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def run_action(tmp_path, tasks, cwd=ROOT, **extra_env):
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
        **extra_env,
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


def load_comment_module():
    spec = importlib.util.spec_from_file_location("action_comment", ROOT / "action_comment.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


REPORT = """taskvet: alpha (2 runs per variant)

All checks passed

taskvet: beta (2 runs per variant)
  ! WARN  something

0 failed, 2 warning(s)

taskvet: gamma (2 runs per variant)
  ✗ FAIL  something

1 failed, 1 warning(s)
"""


def test_the_comment_lists_failing_tasks_first():
    comment = load_comment_module()
    rows = comment.summarize(REPORT)
    assert rows == [("alpha", 0, 0), ("beta", 0, 2), ("gamma", 1, 1)]
    body = comment.comment_body(rows, "https://example.com/run")
    assert body.startswith(comment.MARKER)
    assert "Checked 3 tasks: 1 ok, 1 with warnings, 1 failing." in body
    assert body.index("gamma") < body.index("beta") < body.index("alpha")
    assert "❌ 1 failed, 1 warning" in body
    assert "⚠️ 2 warnings" in body
    assert "https://example.com/run" in body


def pull_request_event(tmp_path, base_sha="0" * 40):
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"number": 7, "base": {"sha": base_sha}}}))
    return str(event)


def test_a_pull_request_gets_a_comment(tmp_path):
    result, _ = run_action(
        tmp_path, "examples/good",
        GITHUB_EVENT_PATH=pull_request_event(tmp_path), COMMENT="true", TASKVET_COMMENT_DRY_RUN="1",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "<!-- taskvet-report -->" in result.stdout
    assert "| slugify-good | ✅ ok |" in result.stdout


def git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True, capture_output=True)


def repo_with_two_tasks(tmp_path):
    repo = tmp_path / "repo"
    for name in ("a", "b"):
        shutil.copytree(ROOT / "examples" / "good", repo / "tasks" / name)
    (repo / "README.md").write_text("tasks")
    git(repo, "init", "-q")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "base")
    base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True).stdout.strip()
    return repo, base


def test_changed_only_checks_just_the_changed_task(tmp_path):
    repo, base = repo_with_two_tasks(tmp_path)
    (repo / "tasks" / "b" / "NOTES.md").write_text("changed")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "change b")
    result, _ = run_action(
        tmp_path, "tasks/*", cwd=repo,
        GITHUB_EVENT_PATH=pull_request_event(tmp_path, base), CHANGED_ONLY="true",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("taskvet: slugify-good") == 1


def test_changed_only_with_no_task_changes_checks_nothing(tmp_path):
    repo, base = repo_with_two_tasks(tmp_path)
    (repo / "README.md").write_text("only the readme changed")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "docs")
    result, summary = run_action(
        tmp_path, "tasks/*", cwd=repo,
        GITHUB_EVENT_PATH=pull_request_event(tmp_path, base), CHANGED_ONLY="true",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "changes no task folders" in result.stdout
    assert "taskvet: slugify-good" not in result.stdout
    assert "changes no task folders" in summary


def test_action_yml_descriptions_with_a_colon_are_quoted():
    # An unquoted ": " inside a value makes GitHub reject the whole action.yml
    for line in (ROOT / "action.yml").read_text().splitlines():
        key, sep, value = line.strip().partition(": ")
        if sep and key == "description" and not value.startswith(('"', "'")):
            assert ": " not in value, line


def test_the_metric_input_is_passed_to_taskvet(tmp_path):
    # examples/good isn't a Harbor task, so taskvet refusing --metric shows the input got through
    result, _ = run_action(tmp_path, "examples/good", METRIC="safe_pass")
    assert result.returncode != 0
    assert "--metric is only for Harbor tasks" in result.stdout
