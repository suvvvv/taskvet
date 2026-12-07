from taskvet.mutate import Source, mutants_of


def descriptions(before, after):
    return [(m.line, m.description) for m in mutants_of([Source("m.py", before, after)], 100)]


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
