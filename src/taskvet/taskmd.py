"""BenchFlow's task.md format, which SkillsBench uses.

It is a Harbor task laid out differently::

    task.md        Harbor's settings as YAML between --- lines, then what the agent is asked to do
    environment/   as in Harbor
    oracle/        solve.sh, run at /oracle (Harbor's solution/, at /solution)
    verifier/      test.sh, run at /verifier (Harbor's tests/, at /tests)

``sandbox:`` is Harbor's ``environment`` and ``oracle:`` is Harbor's ``solution``. Before July 2026
``sandbox:`` was called ``environment:``; both are read. A converted task can keep solution/ and tests/.

taskvet has no dependencies, so it reads the YAML itself: mappings, lists of plain values and plain
values, which is all the settings use. Anything else (text blocks, inline lists) only appears in
``metadata:``, which taskvet doesn't need, and is kept as text.
"""

from __future__ import annotations

import re
from pathlib import Path

from .task import TaskError

FILE = "task.md"
_NUMERIC = {"timeout_sec", "build_timeout_sec", "cpus", "memory_mb", "storage_mb", "gpus"}
#: The sections a runner reads; anywhere else they do nothing.
_SECTIONS = ("verifier", "agent", "sandbox", "environment", "oracle", "solution")
_NUMBER = re.compile(r"[-+]?(\d+\.?\d*|\.\d+)([eE][-+]?\d+)?")


def is_task_md(root: Path) -> bool:
    """A task.md with settings and a test.sh, and no task.toml (which would make it a Harbor task)."""
    document = root / FILE
    if not document.is_file() or (root / "task.toml").exists():
        return False
    has_tests = any((root / folder / "test.sh").is_file() for folder in ("verifier", "tests"))
    return has_tests and document.read_text(encoding="utf-8", errors="replace").startswith("---")


def split(text: str) -> tuple[str | None, str]:
    """The settings and the prompt. None if the text doesn't start with settings."""
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        return None, text
    for end in range(1, len(lines)):
        if lines[end].strip() == "---":
            return "".join(lines[1:end]), "".join(lines[end + 1 :])
    return None, text


def prompt(text: str) -> str:
    """What the agent is asked to do: the text after the settings, without the ``## prompt`` heading
    BenchFlow puts on converted tasks."""
    body = split(text)[1].strip()
    return re.sub(r"\A## prompt\s*\n", "", body).strip() + "\n"


def config(root: Path) -> dict:
    """The settings, by Harbor's names, as task.toml would have them."""
    path = root / FILE
    front, _ = split(path.read_text(encoding="utf-8", errors="replace"))
    if front is None:
        raise TaskError(f"{path} has no settings between --- lines at the top")
    data = parse(front)
    metadata = data.get("metadata")
    nested = [key for key in _SECTIONS if isinstance(metadata, dict) and isinstance(metadata.get(key), dict)]
    if nested:
        listed = ", ".join(f"{key}:" for key in nested)
        raise TaskError(
            f"{path}: {listed} {'is' if len(nested) == 1 else 'are'} indented under metadata:, where BenchFlow keeps "
            "them as plain data and uses its defaults instead (network included). Move them to the top level."
        )
    if "sandbox" in data and "environment" in data:
        raise TaskError(f"{path} has both sandbox: and environment:, which are the same section")
    if "oracle" in data and "solution" in data:
        raise TaskError(f"{path} has both oracle: and solution:, which are the same section")
    names = {"sandbox": "environment", "oracle": "solution"}
    settings = {names.get(key, key): _numbers(value) for key, value in data.items() if isinstance(value, dict)}
    kind = settings.get("verifier", {}).get("type", "test-script")
    if kind != "test-script":
        raise TaskError(f"{root}: verifiers of type {kind} are not supported yet, only test-script")
    return settings


def parse(text: str) -> dict:
    """The simple YAML that task settings are written in."""
    lines = []
    for raw in text.splitlines():
        stripped = raw.strip()
        if stripped and not stripped.startswith("#"):
            lines.append((len(raw) - len(raw.lstrip(" ")), stripped))
    result, pos = {}, 0
    while pos < len(lines):
        if lines[pos][0] != 0:
            pos += 1  # not something a top-level section can start with
            continue
        block, pos = _mapping(lines, pos, 0)
        result.update(block)
    return result


def _mapping(lines: list[tuple[int, str]], pos: int, indent: int) -> tuple[dict, int]:
    result = {}
    while pos < len(lines) and lines[pos][0] == indent and not _is_item(lines[pos][1]):
        key, sep, value = lines[pos][1].partition(":")
        pos += 1
        if not sep:
            continue
        key, value = _plain(key.strip()), _strip_comment(value.strip())
        nested = pos < len(lines) and lines[pos][0] > indent
        if value == "" and nested:
            if _is_item(lines[pos][1]):
                result[key], pos = _list(lines, pos, lines[pos][0])
            else:
                result[key], pos = _mapping(lines, pos, lines[pos][0])
        elif value == "" and pos < len(lines) and lines[pos][0] == indent and _is_item(lines[pos][1]):
            result[key], pos = _list(lines, pos, indent)  # a list may sit at its key's indent
        elif value[:1] in ("|", ">"):
            text = []
            while pos < len(lines) and lines[pos][0] > indent:
                text.append(lines[pos][1])
                pos += 1
            result[key] = "\n".join(text)
        else:
            result[key] = _plain(value)
            while pos < len(lines) and lines[pos][0] > indent:  # a value that goes on for more lines
                pos += 1
    return result, pos


def _list(lines: list[tuple[int, str]], pos: int, indent: int) -> tuple[list, int]:
    items = []
    while pos < len(lines) and lines[pos][0] == indent and _is_item(lines[pos][1]):
        items.append(_plain(_strip_comment(lines[pos][1][1:].strip())))
        pos += 1
        while pos < len(lines) and lines[pos][0] > indent:  # an item with more under it: not used in settings
            pos += 1
    return items, pos


def _is_item(text: str) -> bool:
    return text == "-" or text.startswith("- ")


def _strip_comment(value: str) -> str:
    quote = value[:1]
    if quote in ("'", '"'):
        end = 1
        while end < len(value):
            if value[end] == quote and value[end + 1 : end + 2] == quote == "'":
                end += 2  # '' is a quote inside '...'
            elif value[end] == quote and value[end - 1] != "\\":
                return value[: end + 1]
            else:
                end += 1
        return value
    return value.split(" #", 1)[0].rstrip()


def _plain(value: str):
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        inner = value[1:-1]
        return inner.replace("''", "'") if value[0] == "'" else inner.replace('\\"', '"')
    if value in ("", "~", "null", "Null", "NULL"):
        return None
    if value in ("true", "True", "TRUE"):
        return True
    if value in ("false", "False", "FALSE"):
        return False
    return value  # numbers stay text: an env value such as 1.10 must not become 1.1


def _numbers(section: dict) -> dict:
    """The settings Harbor reads as numbers, as numbers."""
    result = dict(section)
    for key, value in section.items():
        if key in _NUMERIC and isinstance(value, str) and _NUMBER.fullmatch(value):
            result[key] = int(value) if re.fullmatch(r"[-+]?\d+", value) else float(value)
        elif isinstance(value, dict) and key != "env":
            result[key] = _numbers(value)
    return result
