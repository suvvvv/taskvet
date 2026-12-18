"""A thin wrapper around the ``docker`` command line.

Containers never get a host folder mounted or a host environment variable the
user didn't name: files go in and out as tar streams.
"""

from __future__ import annotations

import io
import math
import subprocess
import tarfile
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .task import TaskError


class DockerError(TaskError):
    """Docker isn't available, or a docker command that should work failed."""


def run(
    *args: str, stdin: bytes | None = None, timeout: float | None = None, env: dict[str, str] | None = None
) -> bytes:
    try:
        done = subprocess.run(["docker", *args], input=stdin, capture_output=True, timeout=timeout, env=env)
    except FileNotFoundError:
        raise DockerError("Harbor tasks need Docker, and the docker command was not found") from None
    except subprocess.TimeoutExpired:
        raise DockerError(f"docker {args[0]} took longer than {timeout:g}s") from None
    if done.returncode != 0:
        tail = "\n".join(done.stderr.decode(errors="replace").strip().splitlines()[-15:])
        raise DockerError(f"docker {args[0]} failed:\n{tail}")
    return done.stdout


def cpu_count() -> int:
    """CPUs Docker can use. Also the check that Docker is running."""
    return int(run("info", "--format", "{{.NCPU}}"))


def build(
    context: Path,
    tag: str,
    timeout: float,
    *,
    dockerfile: Path | None = None,
    target: str | None = None,
    args: tuple[tuple[str, str], ...] = (),
) -> None:
    options = ["--file", str(dockerfile)] if dockerfile else []
    if target:
        options += ["--target", target]
    for key, value in args:
        options += ["--build-arg", f"{key}={value}"]
    run("build", "--quiet", "--tag", tag, *options, str(context), timeout=timeout)


def remove_image(name: str) -> None:
    """Remove an image by its tag or id. Docker can keep an image whose container was only just removed, so an image
    still there is tried once more."""
    for _ in range(2):
        subprocess.run(["docker", "rmi", "--force", name], capture_output=True)
        if subprocess.run(["docker", "image", "inspect", name], capture_output=True).returncode != 0:
            return
        time.sleep(1)


def tar_folder(folder: Path, replace: dict[str, str] | None = None, max_size: float = math.inf) -> bytes:
    """The folder's contents as a tar owned by root, without files over ``max_size`` bytes.

    ``replace`` swaps the text of some files (by relative path).
    """
    replace = replace or {}
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        for path in sorted(folder.rglob("*")):
            rel = path.relative_to(folder).as_posix()
            info = tar.gettarinfo(path, arcname=rel)
            if info is None or info.size > max_size:  # None: a socket, for example
                continue
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            if rel in replace:
                data = replace[rel].encode()
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
            elif info.isreg():
                with path.open("rb") as f:
                    tar.addfile(info, f)
            else:
                tar.addfile(info)
    return buffer.getvalue()


def tar_texts(files: dict[str, str]) -> bytes:
    """A tar with these files, by their absolute path."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        for path, text in files.items():
            info, data = tarfile.TarInfo(path.lstrip("/")), text.encode()
            info.size, info.mode = len(data), 0o644
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


@dataclass
class ExecResult:
    exit_code: int | None  # None if it timed out
    output: str
    duration: float
    errors: str = ""  # only if they were asked for separately

    @property
    def timed_out(self) -> bool:
        return self.exit_code is None


class Container:
    """A running container that is removed when the ``with`` block ends."""

    removed = False

    def __init__(
        self,
        image: str,
        *,
        env: dict[str, str] | None = None,
        workdir: str | None = None,
        cpus: float | None = None,
        memory_mb: int | None = None,
        network: bool = True,
    ):
        args = ["run", "--detach", "--init", "--label", "taskvet"]
        for key, value in (env or {}).items():
            args += ["--env", f"{key}={value}"]
        if workdir:
            args += ["--workdir", workdir]
        if cpus:
            args += ["--cpus", str(cpus)]
        if memory_mb:
            args += ["--memory", f"{memory_mb}m"]
        args += ["--network", "bridge" if network else "none"]
        self.online = network
        self.id = run(*args, image, "sh", "-c", "sleep infinity").decode().strip()

    @classmethod
    def running(cls, container_id: str) -> "Container":
        """A container that something else started, and will remove."""
        container = cls.__new__(cls)
        container.id = container_id
        return container

    def __enter__(self) -> "Container":
        return self

    def __exit__(self, *exc) -> None:
        self.removed = True
        subprocess.run(["docker", "rm", "--force", "--volumes", self.id], capture_output=True)

    def commit(self, tag: str) -> str:
        """Save the container's files as an image, and return its id."""
        return run("commit", self.id, tag).decode().strip()

    def set_network(self, online: bool) -> None:
        """Connect or disconnect a container that was started with a network."""
        if online != self.online:
            run("network", "connect" if online else "disconnect", "bridge", self.id)
            self.online = online

    def exec(
        self,
        *command: str,
        user: str | None = None,
        env: dict[str, str] | None = None,
        timeout: float | None = None,
        stdin: bytes | None = None,
        split: bool = False,
    ) -> ExecResult:
        """Run a command. Its error output is mixed in with the rest, unless ``split`` asks for it separately."""
        args = ["docker", "exec"]
        if stdin is not None:
            args.append("--interactive")
        if user is not None:
            args += ["--user", user]
        for key, value in (env or {}).items():
            args += ["--env", f"{key}={value}"]
        start = time.monotonic()
        try:
            done = subprocess.run(
                [*args, self.id, *command],
                input=stdin,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE if split else subprocess.STDOUT,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as e:
            return ExecResult(None, (e.stdout or b"").decode(errors="replace"), time.monotonic() - start)
        output, errors = done.stdout.decode(errors="replace"), (done.stderr or b"").decode(errors="replace")
        return ExecResult(done.returncode, output, time.monotonic() - start, errors)

    def must_exec(self, *command: str, stdin: bytes | None = None) -> None:
        """Run a setup command as root; failing is an error in taskvet's setup, not in the task's tests."""
        result = self.exec(*command, user="root", stdin=stdin)
        if result.exit_code != 0:
            raise DockerError(f"`{' '.join(command)}` failed in the container:\n{result.output.strip()}")

    def put(self, tar: bytes, folder: str) -> None:
        self.must_exec("mkdir", "-p", folder)
        run("cp", "-", f"{self.id}:{folder}", stdin=tar)

    def get(self, path: str) -> bytes | None:
        """A file or folder as a tar stream, or None if it doesn't exist."""
        try:
            return run("cp", "--follow-link", f"{self.id}:{path}", "-")
        except DockerError as e:
            if "Could not find the file" in str(e) or "no such file or directory" in str(e).lower():
                return None
            raise

    def read(self, path: str) -> bytes | None:
        """A file's content, or None if there is no such file."""
        data = self.get(path)
        if data is None:
            return None
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            member = tar.next()
            file = tar.extractfile(member) if member and member.isreg() else None
            return file.read() if file else None

    def write(self, path: str, text: str) -> None:
        """Replace a file's content, keeping its owner and mode, and drop any bytecode compiled from the old one."""
        self.must_exec("sh", "-c", 'cat > "$1"', "sh", path, stdin=text.encode())
        p = PurePosixPath(path)
        self.must_exec("sh", "-c", 'rm -f "$1"/__pycache__/"$2".*.pyc', "sh", str(p.parent), p.stem)

    def changed_files(self) -> set[str]:
        """Paths added or changed since the image, folders included.

        Docker misses an edit that keeps a file's size and modification time; see ``checksums``.
        """
        lines = run("diff", self.id).decode(errors="replace").splitlines()
        return {line[2:] for line in lines if line[:2] in ("A ", "C ")}

    def checksums(self, pattern: str) -> set[tuple[str, str]]:
        """(path, checksum) of the files in the working directory whose name matches."""
        find = 'd=$(pwd -P); [ "$d" = / ] || find "$d" -xdev -type f -name "$1" -exec cksum {} +'
        lines = self.exec("sh", "-c", find, "sh", pattern, user="root").output.splitlines()
        parts = [line.split(" ", 2) for line in lines]
        return {(p[2], f"{p[0]} {p[1]}") for p in parts if len(p) == 3 and p[0].isdigit() and p[1].isdigit()}


def sanitize(tar: bytes, exclude: list[str]) -> bytes:
    """Artifacts as the verifier should get them: no links out, special files or setuid bits (as Harbor does)."""
    out = io.BytesIO()
    with tarfile.open(fileobj=io.BytesIO(tar)) as source, tarfile.open(fileobj=out, mode="w") as target:
        for member in source:
            inside = PurePosixPath(*PurePosixPath(member.name).parts[1:])
            if any(inside.match(pattern) for pattern in exclude):
                continue
            try:
                clean = tarfile.data_filter(member, "/taskvet-artifact")
            except tarfile.FilterError:
                continue
            clean = clean.replace(uid=0, gid=0, uname="", gname="", deep=False)
            if clean.mode is None:
                clean = clean.replace(mode=0o755, deep=False)
            target.addfile(clean, source.extractfile(member) if member.isreg() else None)
    return out.getvalue()
