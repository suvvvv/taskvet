"""BenchFlow's task.md layout of a Harbor task, which SkillsBench uses."""

import pytest

from taskvet.checks import Status
from taskvet.cli import load_task
from taskvet.harbor import HarborTask
from taskvet.mutate import read_instructions
from taskvet.task import TaskError
from taskvet.taskmd import parse

from test_harbor import IMAGE, checks, needs_docker

SETTINGS = """---
schema_version: '1.3'
metadata:
  author_name: Someone
  difficulty_explanation: >-
    Long text: with a colon,
    over two lines.
  task_type:
  - calculation
  tags: [a, b]
verifier:
  type: test-script
  timeout_sec: 120.0
  hardening:
    cleanup_conftests: true
  env:
    VERSION: 1.10
agent:
  timeout_sec: 300.0
sandbox:
  network_mode: no-network
  cpus: 1
  memory_mb: 2048
  gpus: 0
oracle:
  timeout_sec: 60
  env:
    MODE: "fast"  # a comment
---

Write the answer to `/app/answer.txt`.
"""


def make_task_md(root, solve: str, test: str, settings: str = SETTINGS):
    files = {
        "task.md": settings,
        "environment/Dockerfile": f"FROM {IMAGE}\nWORKDIR /app\n",
        "oracle/solve.sh": f"#!/bin/bash\nset -e\n{solve}\n",
        "verifier/test.sh": f"#!/bin/bash\nmkdir -p /logs/verifier\nif {test}; then r=1; else r=0; fi\necho $r > /logs/verifier/reward.txt\n",
    }
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return root


def test_settings_are_read_with_harbor_names(tmp_path):
    task = load_task(str(make_task_md(tmp_path, "true", "true")))
    assert isinstance(task, HarborTask)
    assert (task.solution_mount, task.tests_mount) == ("/oracle", "/verifier")
    assert (task.solution_dir.name, task.tests_dir.name) == ("oracle", "verifier")
    assert task.timeout_seconds == 120.0 and task.solve_timeout == 60
    assert not task.agent.online and task.agent.options["memory_mb"] == 2048
    assert task.verify_env == {"VERSION": "1.10"}  # text, not the number 1.1
    assert task.solve_env["MODE"] == "fast"


def test_the_prompt_is_the_text_after_the_settings(tmp_path):
    make_task_md(tmp_path, "true", "true")
    assert read_instructions(tmp_path, "task.md") == "Write the answer to `/app/answer.txt`.\n"


def test_older_and_converted_spellings(tmp_path):
    settings = SETTINGS.replace("sandbox:", "environment:").replace("oracle:", "solution:")
    make_task_md(tmp_path, "true", "true", settings.replace("\n\nWrite", "\n\n## prompt\n\nWrite"))
    (tmp_path / "oracle").rename(tmp_path / "solution")
    (tmp_path / "verifier").rename(tmp_path / "tests")
    task = load_task(str(tmp_path))
    assert (task.solution_mount, task.tests_mount) == ("/solution", "/tests")
    assert not task.agent.online and task.solve_env["MODE"] == "fast"
    assert read_instructions(tmp_path, "task.md") == "Write the answer to `/app/answer.txt`.\n"


@pytest.mark.parametrize(
    "change, message",
    [
        (("agent:", "sandbox:\n  cpus: 2\nagent:"), "both sandbox: and environment:"),
        (("type: test-script", "type: llm-judge"), "llm-judge"),
    ],
)
def test_settings_taskvet_cant_use_are_reported(tmp_path, change, message):
    settings = SETTINGS.replace("sandbox:", "environment:") if "both" in message else SETTINGS
    make_task_md(tmp_path, "true", "true", settings.replace(*change))
    with pytest.raises(TaskError, match=message):
        load_task(str(tmp_path))


def test_settings_indented_under_metadata_are_reported(tmp_path):
    # As in a SkillsBench task PR: BenchFlow keeps these as metadata and runs the task with its defaults.
    head, _, rest = SETTINGS.partition("verifier:")
    settings_part, _, body = ("verifier:" + rest).partition("---")
    indented = "".join(f"  {line}\n" if line else "\n" for line in settings_part.rstrip("\n").split("\n"))
    make_task_md(tmp_path, "true", "true", f"{head}{indented}---{body}")
    with pytest.raises(TaskError, match=r"verifier:, agent:, sandbox:, oracle: are indented under metadata:"):
        load_task(str(tmp_path))


def test_lists_and_nested_settings():
    data = parse("a:\n  b:\n    c: 'it''s'\n  items:\n    - x\n    - 'y'\nlist:\n- 1\nz: ~\n")
    assert data == {"a": {"b": {"c": "it's"}, "items": ["x", "y"]}, "list": ["1"], "z": None}


@needs_docker
def test_the_oracle_and_verifier_run_where_benchflow_puts_them(tmp_path):
    solve = 'test "$(dirname "$0")" = /oracle && echo 42 > /app/answer.txt'
    test = '[ "$(dirname "$0")" = /verifier ] && grep -qx 42 /app/answer.txt'
    found = checks(make_task_md(tmp_path, solve, test), mutants=0)
    assert found["Reference solution passes"].status == Status.PASS
    assert found["Tests fail without the solution"].status == Status.PASS
    assert found["Files the instruction names are there"].status == Status.PASS
