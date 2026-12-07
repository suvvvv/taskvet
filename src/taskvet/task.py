"""Loading a task directory.

A task is a directory with a ``task.toml`` file and three folders:

    my-task/
        task.toml
        repo/       the code the agent starts from
        solution/   files that, copied over repo/, give the reference solution
        tests/      hidden tests, copied in only at grading time
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path


class TaskError(Exception):
    """The task directory or its task.toml is invalid."""


@dataclass(frozen=True)
class Task:
    root: Path
    name: str
    test_command: str
    timeout_seconds: float
    repo_dir: Path
    solution_dir: Path
    tests_dir: Path
    tests_dest: str

    @classmethod
    def load(cls, root: str | Path) -> "Task":
        root = Path(root).resolve()
        config_path = root / "task.toml"
        if not config_path.is_file():
            raise TaskError(f"{root} has no task.toml")
        try:
            config = tomllib.loads(config_path.read_text())
        except tomllib.TOMLDecodeError as e:
            raise TaskError(f"{config_path}: {e}") from e

        test_command = config.get("test_command")
        if not isinstance(test_command, str) or not test_command.strip():
            raise TaskError(f"{config_path}: test_command is required")

        timeout = config.get("timeout_seconds", 300)
        if not isinstance(timeout, (int, float)) or timeout <= 0:
            raise TaskError(f"{config_path}: timeout_seconds must be a positive number")

        def folder(key: str, default: str) -> Path:
            path = root / config.get(key, default)
            if not path.is_dir():
                raise TaskError(f"{config_path}: {key} folder {path} does not exist")
            return path

        tests_dir = folder("tests", "tests")
        return cls(
            root=root,
            name=config.get("name", root.name),
            test_command=test_command,
            timeout_seconds=float(timeout),
            repo_dir=folder("repo", "repo"),
            solution_dir=folder("solution", "solution"),
            tests_dir=tests_dir,
            tests_dest=config.get("tests_dest", tests_dir.name),
        )
