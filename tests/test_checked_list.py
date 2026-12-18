"""A suite's list of checked warnings, kept outside the task folders (--checked)."""

import re
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from taskvet.checks import Status, read_checked_list, task_keys, vet
from taskvet.cli import main
from taskvet.task import Task, TaskError

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"
NOT_CAUGHT = re.compile(r"not caught: .*  \[([0-9a-f]{8})\]$")


def _ids(check) -> list[str]:
    return [m.group(1) for m in map(NOT_CAUGHT.match, check.details) if m]


def test_a_suite_list_marks_warnings_as_checked_by_task(tmp_path):
    task = tmp_path / "suite" / "weak"
    shutil.copytree(EXAMPLES / "weak-boundary-test", task)
    first = vet(Task.load(task), runs=1).checks[-1]
    ids = _ids(first)
    assert first.status is Status.WARN and ids  # grading.py:3, two planted bugs on one line

    listed = tmp_path / "checked.txt"
    # Listed for another task only: it still shows here, with a hint naming this task (by its name; the folder works too)
    listed.write_text(f"# checked by hand, 18 Dec\nother-task {ids[0]}\n")
    other = vet(Task.load(task), runs=1, checked=listed).checks[-1]
    assert other.status is Status.WARN and _ids(other) == ids
    assert any(d.endswith("or 'grade-weak-boundary-test [id]' as a line in checked.txt") for d in other.details)

    listed.write_text(listed.read_text() + f"weak {ids[0].upper()}  grading.py:3 is harmless\n")
    quiet = vet(Task.load(task), runs=1, checked=listed).checks[-1]
    assert quiet.status is Status.PASS
    assert quiet.summary == "4 of 6 planted bugs caught, 2 marked as checked"
    assert "2 planted bug(s) marked as checked in taskvet-checked.txt or checked.txt" in quiet.details
    assert not (task / "taskvet-checked.txt").exists()


def test_a_task_is_named_by_its_instance_id_name_or_folder(tmp_path):
    root = tmp_path / "fix-pr0-add-is-method"
    root.mkdir()
    (root / "task.toml").write_text('[task]\nname = "prospect/fix-pr0-add-is-method"\n[metadata]\ninstance_id = "echo-0001"\n')
    task = SimpleNamespace(root=root, name="prospect/fix-pr0-add-is-method")
    assert task_keys(task) == ["echo-0001", "prospect/fix-pr0-add-is-method", "fix-pr0-add-is-method"]

    listed = tmp_path / "checked.txt"
    listed.write_text("echo-0001 aaaaaaaa\nprospect/fix-pr0-add-is-method bbbbbbbb\nfix-pr0-add-is-method cccccccc\nfix-other dddddddd\n")
    found = read_checked_list(listed, task)
    assert found.ids == {"aaaaaaaa", "bbbbbbbb", "cccccccc"}
    assert (found.file, found.key) == ("checked.txt", "echo-0001")


def test_a_line_without_an_id_is_an_error(tmp_path):
    listed = tmp_path / "checked.txt"
    listed.write_text("weak aaaaaaaa\nweak\n")
    with pytest.raises(TaskError, match=r"checked.txt:2: expected '<task> <id>'"):
        read_checked_list(listed, SimpleNamespace(root=tmp_path / "weak", name="weak"))


def test_a_missing_list_stops_before_any_task_runs(tmp_path, capsys):
    assert main(["check", str(EXAMPLES / "weak-boundary-test"), "--checked", str(tmp_path / "nope.txt")]) == 2
    assert "--checked" in capsys.readouterr().err
