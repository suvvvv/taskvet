"""Reading a task in the SWE-bench style, without Docker.

Such a task is a folder with these files:

    my-task/
        task.json     base_commit, fail_to_pass and pass_to_pass (test ids), and test_files
        gold.patch    the reference solution, as a patch
        test.patch    the hidden tests, as a patch
        problem.md    what the agent is asked to do (optional)

The code itself comes from a git clone of the project, at ``base_commit``. taskvet turns the task
into its own format in a temporary folder: the clone at that commit, the files that ``gold.patch``
changes and the files that ``test.patch`` changes. The tests then run on this machine, so use it only
for tasks you trust, with a Python that has the project's dependencies (install taskvet into it).

A run passes when every test in fail_to_pass and pass_to_pass passes: those are the only tests run.
"""

from __future__ import annotations

import atexit
import importlib.util
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

from .task import Task, TaskError

FILES = ("task.json", "gold.patch", "test.patch")


def is_swe_task(root: Path) -> bool:
    return all((root / name).is_file() for name in FILES)


def load(root: str | Path, repo: str | Path | None = None, timeout_seconds: float = 300) -> Task:
    """The task at ``root``, with its code from the git clone ``repo``.

    Without ``repo``, taskvet looks for a clone named ``repo`` next to the task's folder or one
    level above it (as in ``bench/repo`` and ``bench/tasks/my-task``).
    """
    root = Path(root).resolve()
    spec = _spec(root)
    if importlib.util.find_spec("pytest") is None:
        raise TaskError(
            f"pytest isn't installed in the Python that runs taskvet ({sys.executable}). "
            "The tests run with this Python, so install taskvet and pytest into the project's environment: "
            "pip install taskvet pytest"
        )
    clone = _find_clone(root, repo)
    commit = spec["base_commit"]
    tests = [*spec["fail_to_pass"], *spec["pass_to_pass"]]

    work = Path(tempfile.mkdtemp(prefix="taskvet-swe-"))
    atexit.register(shutil.rmtree, work, ignore_errors=True)
    code = work / "repo"
    code.mkdir()
    archive = _git(clone, "archive", "--format=tar", commit, what=f"{commit} in {clone}")
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        # The "data" filter refuses links and paths that point outside the folder (Python 3.11.4 and later)
        tar.extractall(code, **({"filter": "data"} if hasattr(tarfile, "data_filter") else {}))
    solution = _changed_files(code, root / "gold.patch", work / "solution", work / "scratch")
    hidden = _changed_files(code, root / "test.patch", work / "tests", work / "scratch")
    if not any(solution.iterdir()):
        raise TaskError(f"{root}/gold.patch changes no files")

    python = ["python", "-m", "pytest", "-p", "no:randomly", "-p", "no:xdist"]
    return Task(
        root=root,
        name=root.name,
        test_command=shlex.join([*python, *tests]),
        timeout_seconds=float(timeout_seconds),
        repo_dir=code,
        solution_dir=solution,
        tests_dir=hidden,
        tests_dest=".",
        env=(("PYTHONPATH", "src"),) if (code / "src").is_dir() else (),
        notes=(
            f"code from {_shown(clone)} at {commit[:12]}; a run passes if all "
            f"{len(spec['fail_to_pass'])} fail_to_pass and {len(spec['pass_to_pass'])} pass_to_pass tests pass",
        ),
        tests_replace_files=True,
        instructions_file="problem.md",
    )


def _shown(path: Path) -> str:
    """The path as the user would type it, without the home folder's full name, for reports that get shared."""
    for base, prefix in ((Path.cwd(), ""), (Path.home(), "~/")):
        try:
            return prefix + (path.relative_to(base).as_posix() or ".")
        except ValueError:
            pass
    return str(path)


def _spec(root: Path) -> dict:
    path = root / "task.json"
    try:
        spec = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as e:
        raise TaskError(f"{path}: {e}") from e
    if not isinstance(spec, dict) or not isinstance(spec.get("base_commit"), str) or not spec["base_commit"].strip():
        raise TaskError(f"{path}: base_commit is required")
    for key in ("fail_to_pass", "pass_to_pass"):
        value = spec.setdefault(key, [])
        if isinstance(value, str):  # SWE-bench itself stores these lists as JSON text
            try:
                value = spec[key] = json.loads(value)
            except json.JSONDecodeError as e:
                raise TaskError(f"{path}: {key} is not a list of test ids") from e
        if not isinstance(value, list) or not all(isinstance(t, str) and t for t in value):
            raise TaskError(f"{path}: {key} must be a list of test ids")
    if not spec["fail_to_pass"]:
        raise TaskError(f"{path}: fail_to_pass is empty, so nothing shows that the solution works")
    return spec


def _find_clone(root: Path, repo: str | Path | None) -> Path:
    if repo is not None:
        clone = Path(repo).expanduser().resolve()
        if not (clone / ".git").exists():
            raise TaskError(f"{clone} is not a git clone (--repo)")
        return clone
    for clone in (root.parent / "repo", root.parent.parent / "repo"):
        if (clone / ".git").exists():
            return clone.resolve()
    raise TaskError(f"{root}: say where the project's git clone is, with --repo PATH")


def _git(cwd: Path, *args: str, what: str, stdin: bytes | None = None) -> bytes:
    # The ceiling stops git from using a repository above cwd when cwd itself isn't one
    env = {**os.environ, "GIT_CEILING_DIRECTORIES": str(cwd.parent)}
    try:
        done = subprocess.run(["git", *args], cwd=cwd, input=stdin, capture_output=True, env=env)
    except FileNotFoundError as e:
        raise TaskError("git is needed to read this task") from e
    if done.returncode:
        error = done.stderr.decode(errors="replace").strip().splitlines()
        raise TaskError(f"git {args[0]} failed for {what}: {error[-1] if error else done.returncode}")
    return done.stdout


def _changed_files(code: Path, patch: Path, into: Path, scratch: Path) -> Path:
    """Copy into ``into`` every file that ``patch`` adds or changes in ``code``."""
    shutil.rmtree(scratch, ignore_errors=True)
    shutil.copytree(code, scratch, symlinks=True)
    _git(scratch, "apply", "--whitespace=nowarn", "-", what=patch.name, stdin=patch.read_bytes())
    into.mkdir()
    before, after = _files(code), _files(scratch)
    gone = sorted(set(before) - set(after))
    if gone:
        raise TaskError(f"{patch} deletes {', '.join(gone[:3])}: tasks whose patches delete files aren't supported yet")
    for rel, path in after.items():
        if rel not in before or before[rel].read_bytes() != path.read_bytes():
            (into / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, into / rel)
    shutil.rmtree(scratch)
    return into


def _files(root: Path) -> dict[str, Path]:
    return {p.relative_to(root).as_posix(): p for p in root.rglob("*") if p.is_file() and not p.is_symlink()}
