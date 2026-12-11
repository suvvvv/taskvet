"""The check that files the instruction names are there for the agent."""

import shutil
import subprocess

import pytest

from taskvet.checks import Status, check_named_files
from taskvet.named import ignored_by_git, missing_locally, named_paths

from test_harbor import checks, make_task, needs_docker

NAMED = "Files the instruction names are there"


def test_only_clear_file_paths_count():
    text = """Read `logs/ci_failure.log` and `docs/MIGRATION.md`, fix `src/foo.py:12` and `tests/test_a.py::test_b`.
Run `pytest`, use `self.data`, `request.json`, `text/html`, `*/15`, `1-5/2`, `/app`, `/app/out/`, `https://x.io/a.md`.
```bash
cat logs/in_a_code_block.log
```
And `logs/ci_failure.log` once more."""
    assert named_paths(text) == ["logs/ci_failure.log", "docs/MIGRATION.md", "src/foo.py", "tests/test_a.py", "/app", "/app/out"]


def test_a_file_in_the_repo_or_the_solution_is_there(tmp_path):
    (tmp_path / "repo" / "src").mkdir(parents=True)
    (tmp_path / "repo" / "src" / "app.py").write_text("")
    (tmp_path / "solution" / "out").mkdir(parents=True)
    (tmp_path / "solution" / "out" / "report.md").write_text("")
    paths = ["src/app.py", "out/report.md", "logs/build.log", "/etc/hosts"]
    assert missing_locally(paths, tmp_path / "repo", tmp_path / "solution") == ["logs/build.log"]


@pytest.mark.skipif(not shutil.which("git"), reason="git isn't installed")
def test_a_named_file_that_git_ignores_is_reported(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text("# build output\n*.log\n")
    (tmp_path / "environment" / "app" / "logs").mkdir(parents=True)
    (tmp_path / "environment" / "app" / "logs" / "ci.log").write_text("FAILED test_x")
    (tmp_path / "environment" / "app" / "notes.md").write_text("")
    assert ignored_by_git(["logs/ci.log", "notes.md"], tmp_path / "environment") == {"logs/ci.log": ".gitignore:2:*.log"}


def test_summary_and_details(tmp_path):
    from taskvet.task import Task

    (tmp_path / "repo").mkdir()
    task = Task(tmp_path, "t", "pytest", 60, tmp_path / "repo", tmp_path / "solution", tmp_path / "tests", "tests")
    assert check_named_files(task, None).status is Status.SKIP
    assert check_named_files(task, ([], [])).summary == "no file paths named in an instruction"
    assert check_named_files(task, (["a/b.py"], [])).summary == "all 1 named file(s) are there"
    result = check_named_files(task, (["a/b.py", "logs/x.log"], ["logs/x.log"]))
    assert (result.status, result.summary) == (Status.WARN, "1 of 2 named file(s) won't be there for the agent")
    assert result.details[0] == "logs/x.log: not in the agent's starting files, and the reference solution doesn't make it"


@needs_docker
def test_a_file_the_instruction_names_but_no_one_puts_there_is_reported(tmp_path):
    make_task(tmp_path, "mkdir -p /app/out && echo ok > /app/out/result.txt", "[ -e /app/out/result.txt ]",
              app={"src/app.py": "x = 1\n"})
    (tmp_path / "instruction.md").write_text(
        "Read `logs/ci_failure.log`, fix `src/app.py` and write `out/result.txt`. Then check `/etc/hostname`.\n"
    )
    result = checks(tmp_path, mutants=0)[NAMED]
    assert (result.status, result.summary) == (Status.WARN, "1 of 4 named file(s) won't be there for the agent")
    assert result.details[0].startswith("logs/ci_failure.log: not in the agent's starting files")
