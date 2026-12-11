"""Files the instruction names: are they there for the agent?

Only paths written as code (between backticks) count, and only ones that clearly are files: with a folder and a
common file extension, such as `logs/ci_failure.log`, or absolute, such as `/app/data`. A path counts as there if it
is in the agent's starting environment or the reference solution makes it.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path, PurePosixPath

_EXTENSIONS = set(
    "md txt log json jsonl yaml yml toml ini cfg conf env csv tsv xml html htm css sql db sqlite diff patch "
    "py pyi go rs js mjs cjs ts tsx jsx java kt scala c h cc cpp hpp cs rb php sh bash zsh ps1 lua r swift "
    "proto graphql tf lock mod sum gradle properties pem crt key pub gz zip tar parquet npy pkl png jpg jpeg "
    "gif svg pdf wav mp3 mp4 bin dat".split()
)
_CODE = re.compile(r"`([^`\n]+)`")
_FENCE = re.compile(r"```.*?```", re.S)
_NOT_A_PATH = re.compile(r"[\s*?{}\[\]<>$|;=,()'\"~\\]")


def named_paths(instructions: str | None) -> list[str]:
    """The file paths the instruction names, in order, each once."""
    found: list[str] = []
    for match in _CODE.finditer(_FENCE.sub("", instructions or "")):
        text = re.sub(r"(:\d+)+$", "", match.group(1).strip().split("::")[0])  # file.py:12, test.py::name
        if not text or "://" in text or text.startswith("-") or _NOT_A_PATH.search(text) or "/" not in text:
            continue
        absolute = text.startswith("/")
        text = text.rstrip("/") if absolute else text
        extension = PurePosixPath(text).suffix.lower().lstrip(".")
        if text and (extension in _EXTENSIONS or (absolute and not extension)) and text not in found:
            found.append(text)
    return found


def missing_locally(paths: list[str], *folders: Path) -> list[str]:
    """The relative paths found in none of ``folders``, not even as the end of a longer path."""
    files = [p.relative_to(f).as_posix() for f in folders if f.is_dir() for p in f.rglob("*")]
    return [
        path
        for path in paths
        if not path.startswith("/") and not any(f == path.lstrip("./") or f.endswith("/" + path.lstrip("./")) for f in files)
    ]


def ignored_by_git(paths: list[str], folder: Path) -> dict[str, str]:
    """Named files that are in ``folder`` on this machine but that git ignores, so a commit leaves them out.

    By the path the instruction uses, the rule that ignores it (such as ``.gitignore:51:*.log``).
    """
    files = {p.relative_to(folder).as_posix(): p for p in folder.rglob("*") if p.is_file()} if folder.is_dir() else {}
    found = {}
    for path in paths:
        tail = path.lstrip("/").removeprefix("./")
        for rel, file in files.items():
            if rel == tail or rel.endswith("/" + tail) or tail.endswith("/" + rel):
                try:
                    done = subprocess.run(
                        ["git", "-C", str(file.parent), "check-ignore", "-v", file.name],
                        capture_output=True, text=True, timeout=10,
                    )
                except (OSError, subprocess.TimeoutExpired):
                    return found
                if done.returncode == 0 and done.stdout.count(":") >= 2:
                    source, line, pattern = done.stdout.split("\t")[0].strip().split(":", 2)
                    found[path] = f"{PurePosixPath(source).name}:{line}:{pattern}"
                break
    return found


# Prints each path that exists neither as given (from the working folder) nor anywhere as the end of a longer path.
FIND_MISSING = r"""
for p in "$@"; do
  [ -e "$p" ] && continue
  case "$p" in
    /*) echo "$p" ;;
    *) hit=$(find / -xdev -path "*/${p#./}" -not -path "/proc/*" -print -quit 2>/dev/null); [ -n "$hit" ] || echo "$p" ;;
  esac
done
"""
