"""Tests for the wrong solutions that the task's tests miss.

``taskvet check`` shows some of them giving a wrong result, on an input made from one of the task's tests (see
compare.prove). Here that input becomes a pytest test: the same test with one value changed, which checks that the
solution gives what the reference solution gives there. Each test is run with the reference solution, where it must
pass, and with each wrong solution it is for, where it must fail. Only the tests that do are kept.

Python only, like the inputs.
"""

from __future__ import annotations

import ast
import builtins
import copy
import json
import re
import shutil
import tempfile
import textwrap
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from . import __version__
from .compare import Case, Proof
from .mutate import Mutant
from .runner import Input, Variant
from .task import TaskError

_SHOW, _RAISES = "_taskvet_show", "_taskvet_raises"
_LONGEST = 300  # characters of a value that a test may compare with
_SECONDS = 300  # for the tests in one file
_ADDRESS = re.compile(r"0x(?![0-9a-fA-F])")  # where tryout.py left out a place in memory
PYTHON_ONLY = "taskvet writes tests only from Python tests so far"


class Unwritable(Exception):
    """The input can't be made into a test. The message says why."""


@dataclass
class SuggestedTest:
    file: str  # the file it's in
    name: str  # its function
    code: str  # the function, with a comment for each wrong solution it catches
    catches: list[str]


@dataclass
class Suggestions:
    files: dict[str, str] = field(default_factory=dict)  # file name -> text
    tests: dict[Mutant, SuggestedTest] = field(default_factory=dict)  # for each survivor that got one
    dropped: dict[Mutant, str] = field(default_factory=dict)  # why a survivor that was shown wrong got none


def file_stem(task_name: str) -> str:
    """The start of the name of the files with the tests for a task (or a step of one), without its owner's name:
    test_taskvet_t24 for org/t24."""
    return "test_taskvet_" + _identifier(task_name.rsplit("/", 1)[-1])


def suggest(
    runner,
    proofs: dict[Mutant, Proof | None],
    label: Callable[[Mutant], str],
    stem: str,
    jobs: int = 1,
    progress: Callable[[str], None] = lambda step: None,
) -> Suggestions:
    """A test for each survivor in ``proofs`` that was shown wrong, if it can be written and it passes with the
    reference and fails with the survivor. One test for each input; it names all the survivors it catches (by
    ``label``), and it takes no name that the test file it was made from has, so it can be copied into it.
    The files are called ``stem``.py, or ``stem``_<test file>.py if the inputs come from several."""
    found = Suggestions()
    groups: dict[tuple, list[Mutant]] = {}
    for mutant in sorted(proofs, key=lambda m: (m.path, m.line, m.description, m.source)):
        case = proofs[mutant].case if proofs[mutant] else None
        if case:
            groups.setdefault((case.path, case.owner, case.name, case.code), []).append(mutant)
    paths = sorted({path for path, *_ in groups})
    file_of = {path: f"{stem}.py" if len(paths) == 1 else f"{stem}_{_identifier(PurePosixPath(path).stem)}.py" for path in paths}

    tests: list[_Test] = []
    texts = {path: proofs[mutants[0]].case.text for (path, *_), mutants in groups.items()}
    taken = set().union(set(), *map(_defined, texts.values()))  # the tests are to be copied into those files
    for (path, *_), mutants in groups.items():
        case = proofs[mutants[0]].case
        until = max(_first_difference(case.reference, proofs[m].case.wrong) for m in mutants)
        name = _unique(f"{case.name}_with_{_slug(case.value)}", taken)
        try:
            function, pytest = write_test(case, name, until, _top_names(case.text))
        except Unwritable as e:
            found.dropped.update(dict.fromkeys(mutants, str(e)))
            continue
        tests.append(_Test(file_of[path], case, function, pytest, mutants))
    if not tests:
        return found

    with tempfile.TemporaryDirectory(prefix="taskvet-") as tmp:
        folder = Path(tmp) / "suggested"
        folder.mkdir()
        files = _files(tests, label)
        for name, text in files.items():
            (folder / name).write_text(text)
        next_to = {name: path for path, name in file_of.items() if name in files}
        plan = {"seconds": _SECONDS, "files": [{"name": name, "next_to": next_to[name]} for name in files]}
        (folder / "tests.json").write_text(json.dumps(plan))
        script = Input(Path(shutil.copy(Path(__file__).with_name("trytests.py"), folder)), "python3", _SECONDS * len(files) + 60)

        progress("trying the suggested tests with the reference solution")
        reference, why = _outcomes(runner, script, None)
        passing = [test for test in tests if reference.get(test.function.name) == "passed"]
        for test in tests:
            if test not in passing:
                failed = test.function.name in reference
                reason = "it failed with the reference solution" if failed else f"it couldn't run with the reference solution: {why}"
                found.dropped.update(dict.fromkeys(test.mutants, reason))
        wrong = [m for test in passing for m in test.mutants]
        progress(f"trying the suggested tests with {len(wrong)} wrong solution(s)")
        with ThreadPoolExecutor(max(1, jobs)) as pool:
            results = dict(zip(wrong, pool.map(lambda m: _outcomes(runner, script, m), wrong)))

    kept = []
    for test in passing:
        caught = []
        for mutant in test.mutants:
            outcome, why = results[mutant]
            if outcome.get(test.function.name) == "failed":
                caught.append(mutant)
            elif test.function.name in outcome:
                found.dropped[mutant] = "the test passed with this wrong solution too"
            else:
                found.dropped[mutant] = f"the test couldn't run with this wrong solution: {why}"
        if caught:
            test.mutants = caught
            kept.append(test)
    found.files = _files(kept, label)
    for test in kept:
        code = "\n".join([*_comments(test.mutants, label), ast.unparse(test.function)])
        made = SuggestedTest(test.file, test.function.name, code, [label(m) for m in test.mutants])
        found.tests.update(dict.fromkeys(test.mutants, made))
    return found


@dataclass
class _Test:
    file: str
    case: Case
    function: ast.FunctionDef | ast.AsyncFunctionDef
    pytest: bool  # whether it needs pytest's own functions
    mutants: list[Mutant]


def _outcomes(runner, script: Input, mutant: Mutant | None) -> tuple[dict[str, str], str]:
    """The outcome of each suggested test, by its name, with the reference (and ``mutant`` planted in it, if given).
    Second: what went wrong, if a file's tests couldn't run."""
    try:
        with runner.workplace(Variant.REFERENCE, None, [script], 0, with_tests=True, mutant=mutant) as use:
            done = use(script)
    except TaskError as e:
        return {}, str(e).strip().splitlines()[-1]
    if done.timed_out:
        return {}, f"it took longer than {script.seconds:g} seconds"
    found, why = {}, "taskvet couldn't run pytest"
    for line in done.output.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        found.update(row["tests"])
        if not row["tests"]:
            said = [text for text in row["output"].strip().splitlines() if text.strip()]
            why = f"pytest says {said[-1].strip()!r}" if said else why
    return found, why


def _first_difference(reference: tuple[str, ...], wrong: tuple[str, ...]) -> int:
    """Which value the wrong solution first shows otherwise, from 0. After the last: it raises an error later."""
    return next((i for i, (a, b) in enumerate(zip(reference, wrong)) if a != b), min(len(reference), len(wrong)))


def write_test(
    case: Case, name: str, until: int, names: set[str] = frozenset()
) -> tuple[ast.FunctionDef | ast.AsyncFunctionDef, bool]:
    """The input as a test called ``name``. It checks each value the reference showed, up to value number ``until``
    (from 0), and leaves out what comes after it. ``names``: those the test file has, such as its imports.
    Also returns whether the test uses pytest's own functions. Raises Unwritable if it can't be written."""
    function = ast.parse(case.code).body[0]
    function.name = name
    writer = _Writer(case.reference, until, names)
    function.body = writer.statements(function.body) or [ast.Pass()]
    if not writer.done and writer.count != len(case.reference):
        raise Unwritable("taskvet couldn't tell which check showed which value")
    if any(isinstance(node, ast.Name) and node.id in (_SHOW, _RAISES) for node in ast.walk(function)):
        raise Unwritable("it checks values in a loop, a branch or a function of its own")
    return ast.fix_missing_locations(function), writer.pytest


class _Writer:
    """Turns what a version of a test showed back into checks, in the order the values were shown."""

    def __init__(self, shown: tuple[str, ...], until: int, names: set[str]):
        self.shown, self.until, self.names = shown, until, names
        self.count = 0  # values used so far
        self.done = False  # the value that shows the difference is checked
        self.pytest = False

    def statements(self, body: list[ast.stmt]) -> list[ast.stmt]:
        out = []
        for statement in body:
            if self.done:
                break
            if _is_show(statement):
                value, last = self._next()
                out.append(self._check(statement.value.args[0], value, last))
            elif isinstance(statement, (ast.With, ast.AsyncWith)) and any(_is_raises(i.context_expr) for i in statement.items):
                out += self._raises(statement)
            elif isinstance(statement, (ast.With, ast.AsyncWith)):
                statement.body = self.statements(statement.body) or [ast.Pass()]
                out.append(statement)
            elif _checks_in(statement):
                raise Unwritable("it checks values in a loop, a branch or a function of its own")
            elif not isinstance(statement, ast.Pass):
                out.append(statement)
        return out

    def _next(self) -> tuple[str, bool]:
        if self.count >= len(self.shown):
            raise Unwritable("taskvet couldn't tell which check showed which value")
        value, last = self.shown[self.count], self.count == self.until
        self.count += 1
        self.done = last
        return value, last

    def _check(self, expr: ast.expr, value: str, last: bool) -> ast.stmt:
        test, why, pytest = _assertion(expr, value)
        if test is None:
            if last:
                raise Unwritable(why)
            return ast.Expr(expr)  # kept without a check, in case it changes something
        self.pytest |= pytest
        return test

    def _raises(self, statement: ast.With | ast.AsyncWith) -> list[ast.stmt]:
        if len(statement.items) > 1 or any(_checks_in(s) for s in statement.body):
            raise Unwritable("it checks values inside pytest.raises")
        value, _ = self._next()
        item = statement.items[0]
        if value == "raises nothing":
            if item.optional_vars is not None:
                raise Unwritable("it uses the error, but the reference raises none")
            return statement.body
        error = value.removeprefix("raises ")
        after = []
        if hasattr(builtins, error) or error in self.names:
            caught = ast.Name(error, ast.Load())
        else:  # an error the test file has no name for: check its name
            caught = ast.Name("Exception", ast.Load())
            if item.optional_vars is None:
                item.optional_vars = ast.Name("raised", ast.Store())
            seen = ast.Attribute(ast.Call(ast.Name("type", ast.Load()), [ast.Attribute(item.optional_vars, "value", ast.Load())], []), "__name__", ast.Load())
            after = [_assert(seen, ast.Eq(), ast.Constant(error))]
        item.context_expr = ast.Call(ast.Attribute(ast.Name("pytest", ast.Load()), "raises", ast.Load()), [caught], [])
        self.pytest = True
        return [statement, *after]


def _assertion(expr: ast.expr, shown: str) -> tuple[ast.stmt | None, str, bool]:
    """An assert that ``expr`` is what the reference showed, whether it uses pytest, and if it can't be written, why.

    A Python literal is compared as a value: with ``is`` for True, False and None, and with pytest.approx for
    numbers with a fraction, which tryout.py rounds. Anything else is compared by its repr."""
    if len(shown) > _LONGEST:
        return None, "the value to check is too long", False
    try:
        value = ast.literal_eval(shown)
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        if _ADDRESS.search(shown):
            return None, "the value to check is an object that prints differently every time", False
        return _assert(ast.Call(ast.Name("repr", ast.Load()), [expr], []), ast.Eq(), ast.Constant(shown)), "", False
    if value is None or isinstance(value, bool):
        return _assert(expr, ast.Is(), ast.Constant(value)), "", False
    expected = ast.parse(shown, mode="eval").body
    if _fractions(value):
        approx = ast.Call(ast.Attribute(ast.Name("pytest", ast.Load()), "approx", ast.Load()), [expected], [])
        return _assert(expr, ast.Eq(), approx), "", True
    return _assert(expr, ast.Eq(), expected), "", False


def _fractions(value) -> bool:
    """A float, or a list, tuple or dict of numbers with one among them, which pytest.approx can compare."""
    if isinstance(value, float):
        return True
    items = list(value.values()) if isinstance(value, dict) else list(value) if isinstance(value, (list, tuple)) else []
    numbers = all(isinstance(item, (int, float)) and not isinstance(item, bool) for item in items)
    return numbers and any(isinstance(item, float) for item in items)


def _assert(left: ast.expr, op: ast.cmpop, right: ast.expr) -> ast.stmt:
    return ast.Assert(ast.Compare(left, [op], [right]))


def _is_show(node: ast.AST) -> bool:
    return isinstance(node, ast.Expr) and isinstance(node.value, ast.Call) and getattr(node.value.func, "id", "") == _SHOW


def _is_raises(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and getattr(node.func, "id", "") == _RAISES


def _checks_in(node: ast.AST) -> bool:
    return any(isinstance(n, ast.Name) and n.id in (_SHOW, _RAISES) for n in ast.walk(node))


# The files


def _files(tests: list[_Test], label: Callable[[Mutant], str]) -> dict[str, str]:
    by_file: dict[str, list[_Test]] = {}
    for test in tests:
        by_file.setdefault(test.file, []).append(test)
    return {name: _module(chosen, label) for name, chosen in by_file.items()}


def _module(tests: list[_Test], label: Callable[[Mutant], str]) -> str:
    """A test file with the tests (all made from the same file), and what they need of that file."""
    path, text = tests[0].case.path, tests[0].case.text
    tree = ast.parse(text)
    owners = list(dict.fromkeys(test.case.owner for test in tests if test.case.owner))
    used = set().union(*(_names(test.function) for test in tests))
    classes = {}
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name in owners:
            kept = copy.deepcopy(node)
            kept.body = [n for n in kept.body if not _is_test(n) and not _is_docstring(n)]
            classes[node.name] = kept
            used |= _names(kept)
    needed = _needed(tree, used, set(owners))
    if any(test.pytest for test in tests) and "pytest" not in set().union(set(), *map(_bound, needed)):
        at = sum(1 for _ in _future(needed))
        needed.insert(at, ast.Import([ast.alias("pytest")]))
    parts = [
        "\n".join([
            f"# Tests that taskvet {__version__} suggests, made from {path}: copy them into that file.",
            "# In a file of their own, they run only if the task's test command runs the whole folder.",
            "# Each one passed with the reference solution and failed with the wrong solutions named above it,",
            "# which pass the task's own tests. Check them against the instructions before you keep them.",
        ]),
        _lines(needed),
    ]
    for test in tests:
        if not test.case.owner:
            parts.append("\n".join([*_comments(test.mutants, label), ast.unparse(test.function)]))
    for owner in owners:
        head = copy.deepcopy(classes.get(owner) or ast.ClassDef(owner, [], [], [], []))
        members = [ast.unparse(member) for member in head.body]
        head.body = [ast.Pass()]
        top = ast.unparse(ast.fix_missing_locations(head)).rsplit("\n", 1)[0]
        for test in tests:
            if test.case.owner == owner:
                members.append("\n".join([*_comments(test.mutants, label), ast.unparse(test.function)]))
        parts.append(top + "\n" + "\n\n".join(textwrap.indent(member, "    ") for member in members))
    header, preamble, *functions = parts
    return "\n\n".join(filter(None, [header, preamble])) + "\n\n\n" + "\n\n\n".join(functions) + "\n"


def _lines(nodes: list[ast.stmt]) -> str:
    """Statements as code, with blank lines around functions and classes."""
    text = ""
    for before, node in zip([None, *nodes], nodes):
        roomy = isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        roomy |= isinstance(before, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        text += ("\n\n\n" if roomy else "\n") if before else ""
        text += ast.unparse(node)
    return text


def _comments(mutants: list[Mutant], label: Callable[[Mutant], str]) -> list[str]:
    return [f"# catches: {label(m)}" for m in mutants]


def _needed(tree: ast.Module, used: set[str], owners: set[str]) -> list[ast.stmt]:
    """The statements at the top of the test file that the tests need: imports, helpers, fixtures and settings
    whose names they use, and anything that sets something up, such as ``sys.path.insert(...)``."""
    candidates = [
        node
        for node in tree.body
        if not _is_test(node)
        and not (isinstance(node, ast.ClassDef) and (node.name in owners or any(map(_is_test, node.body))))
        and not _is_docstring(node)
        and not _is_main(node)
    ]
    used, kept = set(used), set()
    changed = True
    while changed:
        changed = False
        for node in candidates:
            if id(node) not in kept and (_always(node) or _bound(node) & used):
                kept.add(id(node))
                used |= _names(node)
                changed = True
    return [node for node in candidates if id(node) in kept]


def _always(node: ast.stmt) -> bool:
    if isinstance(node, ast.ImportFrom) and (node.module == "__future__" or any(a.name == "*" for a in node.names)):
        return True
    if _bound(node) & {"pytestmark", "pytest_plugins"} or not _bound(node):
        return True
    decorators = getattr(node, "decorator_list", [])
    return any(isinstance(d, ast.Call) and any(k.arg == "autouse" for k in d.keywords) for d in decorators)


def _future(nodes: list[ast.stmt]):
    for node in nodes:
        if not (isinstance(node, ast.ImportFrom) and node.module == "__future__"):
            return
        yield node


def _bound(node: ast.stmt) -> set[str]:
    """The names a statement at the top of a file sets."""
    found = set()
    for n in [node] if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) else ast.walk(node):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            found.add(n.name)
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            found |= {(a.asname or a.name).split(".")[0] for a in n.names if a.name != "*"}
        elif isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
            found.add(n.id)
    return found


def _names(node: ast.AST) -> set[str]:
    """The names it uses, and the fixtures its functions ask for."""
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)} | {n.arg for n in ast.walk(node) if isinstance(n, ast.arg)}


def _top_names(text: str) -> set[str]:
    try:
        return set().union(set(), *map(_bound, ast.parse(text).body))
    except (SyntaxError, ValueError):
        return set()


def _defined(text: str) -> set[str]:
    """The names a test file has, at its top and in its classes, which a test copied into it mustn't take."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return set()
    functions = {n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}
    return functions | set().union(set(), *map(_bound, tree.body))


def _is_test(node: ast.AST) -> bool:
    return isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test")


def _is_docstring(node: ast.AST) -> bool:
    return isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)


def _is_main(node: ast.AST) -> bool:
    return isinstance(node, ast.If) and "__main__" in ast.unparse(node.test)


def _identifier(text: str) -> str:
    return re.sub(r"_+", "_", re.sub(r"[^0-9a-zA-Z]", "_", text)).strip("_").lower() or "task"


def _slug(value: str) -> str:
    """A few words for a value, for the name of a test: k_live_1 for 'k_live_1', empty for ''."""
    try:
        shown = ast.literal_eval(value)
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        shown = value
    if isinstance(shown, (int, float)) and not isinstance(shown, bool) and shown < 0:
        shown = f"minus {-shown}"
    words = re.sub(r"[^0-9a-zA-Z]+", "_", str(shown)).strip("_").lower()[:30].strip("_")
    return words or "empty"


def _unique(name: str, taken: set[str]) -> str:
    found, number = name, 1
    while found in taken:
        number += 1
        found = f"{name}_{number}"
    taken.add(found)
    return found
