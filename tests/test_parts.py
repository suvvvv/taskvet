"""Leaving out one part of the reference solution."""

import ast
import re
import shutil

import pytest

from taskvet.checks import Status, vet
from taskvet.mutate import Source
from taskvet.parts import describe, parts_of
from taskvet.task import Task

from test_examples import EXAMPLES
from test_harbor import EXAMPLE, load_task, needs_docker


def _plain(lines):
    """Details without the [id] used to mark a warning as checked."""
    return [re.sub(r"  \[[0-9a-f]{8}\]$", "", line) for line in lines]


def parts(before, after, instructions=None, path="m.py"):
    return parts_of([Source(path, before, after)], 100, instructions)


def same(a, b):
    return ast.dump(ast.parse(a)) == ast.dump(ast.parse(b))


BEFORE = "def f(x):\n    return x\n\ndef g(x):\n    return x\n\nMIDDLE = 1\n\ndef old():\n    return 1\n\nLAST = 1\n"
AFTER = "def f(x):\n    return x + 1\n\ndef g(x):\n    return x + 2\n\nMIDDLE = 1\n\nLAST = 1\n"


def test_each_part_is_left_out_on_its_own():
    f, g, old = parts(BEFORE, AFTER)
    assert same(f.source, AFTER.replace("x + 1", "x"))
    assert same(g.source, AFTER.replace("x + 2", "x"))
    assert same(old.source, AFTER.replace("LAST", "def old():\n    return 1\n\nLAST"))


def test_parts_are_shown_as_a_diff():
    f, _, old = parts(BEFORE, AFTER)
    assert describe(f) == ["can be left out: m.py:2", "    - return x", "    + return x + 1"]
    assert describe(old) == [
        "can be left out: m.py:9 (code that the solution deletes)",
        "    - def old():",
        "    -     return 1",
    ]


def test_long_parts_show_some_old_and_some_new_code_without_comments():
    [part] = parts("".join(f"a{i} = 0\n" for i in range(9)), "# why\n" + "".join(f"b{i} = 0\n" for i in range(20)))
    assert describe(part) == [
        "can be left out: m.py:1-21",
        *(f"    - a{i} = 0" for i in range(4)),
        "    - ... 5 more lines",
        *(f"    + b{i} = 0" for i in range(4)),
        "    + ... 16 more lines",
    ]


def test_changes_with_only_a_blank_line_between_them_are_separate_parts():
    assert [p.line for p in parts("a = 1\n\nb = 1\n", "a = 2\n\nb = 2\n")] == [1, 3]


def test_blocks_that_need_each_other_are_one_part():
    before = "def f():\n    return [\n        1,\n    ]\n"
    after = "def f():\n    return list((\n        1,\n    ))\n"
    [part] = parts(before, after)
    assert same(part.source, before)


def test_new_files_have_no_parts():
    assert parts(None, "x = 1\n") == []


def test_code_that_does_not_parse_is_skipped():
    assert parts("x = 1\n", "x = (\n") == []
    assert parts("print 'python 2'\n", "print('python 3')\n") == []


def test_changes_that_tests_should_not_have_to_notice_are_skipped():
    before = "def f(x):\n    return x\n"
    for after in (
        "# why\ndef f(x):\n    return x\n",
        'def f(x):\n    """Docs."""\n    return x\n',
        "def f(x: int) -> int:\n    return x\n",
        "def f(x):\n    assert x\n    return x\n",
        "import typing as t\n\ndef f(x):\n    return x\n",
        "def f(x):\n    return (x)\n",
    ):
        assert parts(before, after) == [], after


def test_imports_matter_in_a_package_init():
    assert len(parts("", "from .core import run\n", path="pkg/__init__.py")) == 1
    assert len(parts("", "from .core import run\n", path="__init__.py")) == 1


def test_error_text_matters_only_if_the_instructions_mention_it():
    before, after = 'raise ValueError("wrong")\n', 'raise ValueError("bad size")\n'
    assert parts(before, after, "Reject bad input.") == []
    assert len(parts(before, after, 'Say "bad size".')) == 1
    assert len(parts(before, after)) == 1  # no instructions, so it may matter


def test_the_limit_is_spread_over_all_parts():
    before = "".join(f"a{i} = 0\nb{i} = 0\n" for i in range(10))
    after = "".join(f"a{i} = 1\nb{i} = 0\n" for i in range(10))
    assert [p.line for p in parts_of([Source("m.py", before, after)], 2)] == [1, 11]
    assert parts_of([Source("m.py", before, after)], 0) == []


def test_an_untested_part_is_reported():
    report = vet(Task.load(EXAMPLES / "unfinished-fix"), runs=1)
    needed, bugs = report.checks[-2:]
    assert needed.status is Status.WARN
    assert needed.summary == "the tests fail without 1 of 2 part(s); 1 of the 1 left out shown to give a wrong result"
    assert _plain(needed.details[:3]) == [
        "can be left out: users.py:11",
        "    - self.names[user_id] = name",
        "    + self.names[user_id] = name.strip()",
    ]
    assert bugs.status is Status.SKIP  # there is nothing to plant a bug in, so only this check finds it
    assert report.ok


SHOP = "RATE = 5\n\ndef shipping(total, member=False):\n    return RATE\n\ndef label(name):\n    return name\n"
FIXED = SHOP.replace("return RATE", "return 0 if total > 100 else RATE / 2 if member else RATE").replace(
    "return name", "return name.strip()"
)
EDIT = "sed -i -e 's|return RATE|return 0 if total > 100 else RATE / 2 if member else RATE|' -e 's|return name|return name.strip()|'"


@needs_docker
@pytest.mark.parametrize("solve", ["cp /solution/shipping.py /app/shop/shipping.py", EDIT + " /app/shop/shipping.py"])
def test_parts_are_left_out_in_containers(tmp_path, solve):
    root = tmp_path / "task"
    shutil.copytree(EXAMPLE, root)
    (root / "environment" / "shop" / "shipping.py").write_text(SHOP)
    (root / "solution" / "shipping.py").write_text(FIXED if solve.startswith("cp") else "# not used\n")
    (root / "solution" / "solve.sh").write_text(f"#!/bin/bash\nset -e\n{solve}\n")
    needed = vet(load_task(str(root)), runs=1).checks[-2]
    assert (needed.status, needed.summary.split(";")[0]) == (Status.WARN, "the tests fail without 1 of 2 part(s)")
    assert _plain(needed.details[:3]) == [
        "can be left out: /app/shop/shipping.py:7",
        "    - return name",
        "    + return name.strip()",
    ]
