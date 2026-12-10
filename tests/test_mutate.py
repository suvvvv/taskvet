import re

import pytest

from taskvet.checks import _by_line
from taskvet.mutate import Source, mutants_of


def _plain(lines):
    """Details without the [id] used to mark a warning as checked."""
    return [re.sub(r"  \[[0-9a-f]{8}\]$", "", line) for line in lines]


def descriptions(before, after, instructions=None):
    return [(m.line, m.description) for m in mutants_of([Source("m.py", before, after)], 100, instructions)]


def test_only_lines_the_solution_changes_are_mutated():
    before = "def f(x):\n    return x + 1\n\ndef g(x):\n    return x\n"
    after = "def f(x):\n    return x + 1\n\ndef g(x):\n    return x * 2\n"
    assert descriptions(before, after) == [
        (5, "`return ...` -> `return None`"),
        (5, "`*` -> `//`"),
        (5, "`2` -> `3`"),
    ]


def test_new_files_are_mutated_everywhere_but_docstrings_are_not():
    after = 'def ok(a, b):\n    """Both must hold."""\n    return a and not b\n'
    assert descriptions(None, after) == [
        (3, "`return ...` -> `return None`"),
        (3, "`and` -> `or`"),
        (3, "`not x` -> `x`"),
    ]


def test_each_mutant_changes_one_site_and_still_parses():
    after = "def h(n):\n    return n >= 10 and n < 20\n"
    mutants = mutants_of([Source("m.py", None, after)], 100)
    sources = {m.description: m.source for m in mutants}
    assert "n > 10 and n < 20" in sources["`>=` -> `>`"]
    assert "n >= 10 and n <= 20" in sources["`<` -> `<=`"]
    for m in mutants:
        compile(m.source, m.path, "exec")


def test_files_that_do_not_parse_are_skipped():
    assert descriptions(None, "def broken(:\n") == []


def test_the_limit_is_spread_over_all_files():
    files = [Source(f"{name}.py", None, "x = 1\n" * 10) for name in "ab"]
    assert [(m.path, m.line) for m in mutants_of(files, 4)] == [("a.py", 1), ("a.py", 6), ("b.py", 1), ("b.py", 6)]


def test_returned_booleans_are_swapped_not_replaced_by_none():
    assert descriptions(None, "def f():\n    return False\n") == [(2, "`False` -> `True`")]


def test_assertions_in_the_solution_are_left_alone():
    assert descriptions(None, "assert size > 0 and size < 10, 'bad size'\n") == []


def test_error_text_is_changed_only_if_the_instructions_mention_it():
    after = 'raise ValueError("tree missing")\n'
    changed = [(1, "`'tree missing'` -> `''`")]
    assert descriptions(None, after, "Raise an error for bad input.") == []
    assert descriptions(None, after, 'Raise a ValueError with "tree\n  missing".') == changed
    assert descriptions(None, after) == changed  # no instructions, so it may matter


def test_only_the_text_of_an_error_is_left_alone():
    after = 'raise ApiError(404, "not found", code="E7")\n'
    assert descriptions(None, after, "") == [(1, "`404` -> `405`"), (1, "`'E7'` -> `''`")]


def test_log_text_is_left_alone_but_other_calls_are_not():
    after = 'log.info("a")\nself._logger.error("b")\nlogging.warning("c", 1)\nresult.error("d")\nmath.log("e")\n'
    assert descriptions(None, after, "") == [(3, "`1` -> `2`"), (4, "`'d'` -> `''`"), (5, "`'e'` -> `''`")]


@pytest.mark.parametrize(
    "calls, planted",
    [
        ("_get(5)", False),
        ("_get(most=5)", False),
        ("_get()", True),
        ("_get(5) + _get()", True),
        ("_get(*sizes)", True),
        ("_get(**options)", True),
        ("_get(5) + use(_get)", True),  # whoever gets it may call it without the argument
        ("0", True),  # it's called somewhere else
    ],
)
def test_a_default_that_every_call_replaces_is_left_alone(calls, planted):
    after = f"def _get(most=1000):\n    return most\n\nresult = {calls}\n"
    assert ((1, "`1000` -> `1001`") in descriptions(None, after)) == planted


def test_defaults_of_methods():
    after = "class Form:\n    def _get(self, files=10, *, size=20):\n        return files\n\n    def get(self, files=30):\n        return self._get({})\n"
    default = {10: (2, "`10` -> `11`"), 20: (2, "`20` -> `21`"), 30: (5, "`30` -> `31`")}

    def planted(call):
        return [value for value, bug in default.items() if bug in descriptions(None, after.format(call))]

    assert planted("files, size=1") == [30]  # get() is public, so anyone can call it
    assert planted("files") == [20, 30]
    assert planted("size=1") == [10, 30]


def test_planting_skips_the_same_places_as_counting():
    after = 'def f(x):\n    assert x > 0\n    if x > 9:\n        raise ValueError("big")\n    return x > 5\n'
    mutants = mutants_of([Source("m.py", None, after)], 100, "")
    assert [m.description for m in mutants] == ["`>` -> `>=`", "`9` -> `10`", "`return ...` -> `return None`", "`>` -> `>=`", "`5` -> `6`"]
    assert "x > 10" in mutants[1].source and "x > 6" in mutants[4].source
    assert all("assert x > 0" in m.source and "'big'" in m.source for m in mutants)


def test_missed_bugs_are_listed_by_line_with_the_code():
    after = "STEPS = [(0, 1), (1, 0)]\nok = a < b  # \x1b[2J\n"
    missed = [m for m in mutants_of([Source("m.py", None, after)], 100) if m.description != "`0` -> `1`"]
    assert _plain(_by_line(missed)) == [
        "not caught: m.py:1: `1` -> `2` (2 places)",
        "    STEPS = [(0, 1), (1, 0)]",
        "not caught: m.py:2: `<` -> `<=`",
        "    ok = a < b  #  [2J",
    ]


def test_long_lines_are_shortened():
    [_, code] = _by_line(mutants_of([Source("m.py", None, "x = 1  # " + "y" * 200 + "\n")], 100))
    assert len(code.strip()) == 100 and code.endswith("...")
