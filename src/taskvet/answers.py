"""Answers that agents gave to a task, as saved in a folder: one entry per answer.

    answers/
        a/          files to copy over the code the agent started from
        b.patch     or a patch (.patch or .diff) to apply to it
        c/          or a Harbor trial, which has the files it saved in artifacts/
"""

from __future__ import annotations

import io
import json
import shutil
import subprocess
import tarfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from . import docker
from .task import TaskError

_PATCHES = (".patch", ".diff")
# With -c, git accepts a repo that another user owns, as in many task images. In a folder inside a repo, git would
# skip files without an error, so it isn't allowed to look for one further up.
_APPLY = """if command -v git >/dev/null; then
    export GIT_CEILING_DIRECTORIES="$(dirname "$(pwd -P)")"
    cd "$(pwd -P)" && git -c safe.directory="*" apply --whitespace=nowarn -
else patch -p1 --batch; fi"""


class AnswerError(TaskError):
    """This answer can't be used. The others still can."""


@dataclass(frozen=True)
class Answer:
    path: Path

    @property
    def name(self) -> str:
        return self.path.name

    @property
    def is_patch(self) -> bool:
        return self.path.suffix in _PATCHES and self.path.is_file()

    @property
    def is_trial(self) -> bool:
        return (self.path / "artifacts" / "manifest.json").is_file()

    def copy_to(self, workspace: Path) -> None:
        """Apply the answer to a copy of the starting repo on this machine."""
        if self.is_trial:
            raise AnswerError("it is a Harbor trial, but the task isn't a Harbor task")
        if self.is_patch:
            done = subprocess.run(["sh", "-c", _APPLY], cwd=workspace, input=self.path.read_bytes(), capture_output=True)
            if done.returncode != 0:
                raise AnswerError(_not_applied((done.stderr + done.stdout).decode(errors="replace")))
            return
        self._must_have_files(self.path)
        shutil.copytree(self.path, workspace, symlinks=True, dirs_exist_ok=True)

    def put_in(self, container: docker.Container, user: str | None) -> None:
        """Apply the answer to a fresh agent's container, in its working directory."""
        if self.is_trial:
            self._put_artifacts(container)
        elif self.is_patch:
            done = container.exec("sh", "-c", _APPLY, user=user, stdin=self.path.read_bytes())
            if done.exit_code != 0:
                raise AnswerError(_not_applied(done.output))
        else:
            self._must_have_files(self.path)
            container.put(docker.tar_folder(self.path), container.exec("pwd").output.strip())

    def _put_artifacts(self, container: docker.Container) -> None:
        try:
            saved = [
                (PurePosixPath(item["source"]), self.path / item["destination"])
                for item in json.loads((self.path / "artifacts" / "manifest.json").read_text())
                if item.get("status") == "ok" and item.get("service") in (None, "main")
            ]
        except (ValueError, KeyError, TypeError, AttributeError):
            raise AnswerError("its artifacts/manifest.json is not valid") from None
        inside = (self.path / "artifacts").resolve()
        saved = [(source, path) for source, path in saved if path.exists()]
        if not all(path.resolve().is_relative_to(inside) and source.is_absolute() for source, path in saved):
            raise AnswerError("its artifacts/manifest.json names a file outside artifacts/")
        if not any(path.is_file() or _has_files(path) for _, path in saved):
            raise AnswerError("this Harbor trial saved none of the agent's files")
        for source, path in saved:
            if path.is_dir():
                container.put(docker.tar_folder(path), str(source))
            else:
                container.put(_tar_file(path, source.name), str(source.parent))

    @staticmethod
    def _must_have_files(folder: Path) -> None:
        if not _has_files(folder):
            raise AnswerError("the folder is empty")


def load_answers(folder: str | Path) -> list[Answer]:
    folder = Path(folder).resolve()
    if not folder.is_dir():
        raise TaskError(f"the answers folder {folder} does not exist")
    entries = [p for p in sorted(folder.iterdir()) if not p.name.startswith(".")]
    answers = [Answer(p) for p in entries if p.is_dir() or p.suffix in _PATCHES]
    if not answers:
        raise TaskError(f"{folder} has no answers: add a folder, a .patch file or a Harbor trial for each one")
    return answers


def _has_files(folder: Path) -> bool:
    return any(p.is_file() for p in folder.rglob("*"))


def _not_applied(output: str) -> str:
    lines = output.strip().splitlines()
    return f"the patch doesn't apply: {lines[0]}" if lines else "the patch doesn't apply"


def _tar_file(path: Path, name: str) -> bytes:
    data, buffer = path.read_bytes(), io.BytesIO()
    info = tarfile.TarInfo(name)
    info.size, info.mode = len(data), path.stat().st_mode & 0o777
    if data.startswith((b"#!", b"\x7fELF")):
        info.mode |= 0o111  # a program, which can lose this when a trial is uploaded and downloaded
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()
