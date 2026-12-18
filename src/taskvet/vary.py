"""Inputs for ``taskvet compare``, made from the task's own Python tests.

A test that checks ``rename(1, "Grace")`` shows how the solution is used, so it's a good
start for inputs the tests don't have: change one value, such as ``" Grace "``, and print
what the test would have checked. The reference solution and the answers can then be
compared on it. This idea is known as test amplification.

The unchanged test is run the same way. An answer that already shows something else there,
such as an object that prints differently, is not compared on that test.
"""

from __future__ import annotations

import ast
import copy
import json
import shutil
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path, PurePath

from .mutate import Source, spread

SECONDS = 5  # how long one version of a test may take
_MOST_CASES = 6  # of a parametrized test
_FROM_SOLUTION = 6  # values in the solution to try in one place
_FROM_TESTS = 25  # values that other tests have in the same place
_WITHOUT = 3  # strings of the solution to leave out of a string in one place
_RAISES = {"raises", "assertRaises", "assertRaisesRegex"}
_ONE_VALUE = {"assertTrue", "assertFalse", "assertIsNone", "assertIsNotNone", "assertIsInstance", "assertNotIsInstance"}
# Other methods called assert... are the tests' own. They may accept several answers, so they are left to check
_TWO_VALUES = {f"assert{name}" for name in (
    "Equal NotEqual AlmostEqual NotAlmostEqual Is IsNot In NotIn Less LessEqual Greater GreaterEqual CountEqual "
    "ListEqual TupleEqual SetEqual DictEqual SequenceEqual MultiLineEqual Regex NotRegex").split()}  # fmt: skip
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


@dataclass
class Version:
    key: str
    code: str  # the whole test function
    statement: str = ""  # the changed line
    value: str = ""  # the new value, as code


@dataclass
class VariedTest:
    file: int
    name: str
    owner: str | None  # its class
    fixtures: list[str]
    control: Version
    versions: list[Version] = field(default_factory=list)


@dataclass
class Plan:
    files: list[tuple[str, str]]  # path, text
    tests: list[VariedTest]

    def write(self, folder: Path, versions: dict[str, list[Version]]) -> Path:
        """Write the script that runs the given versions (by the key of the test's control) and what it needs."""
        files = []
        for number, (path, text) in enumerate(self.files):
            tests = [
                {"name": t.name, "class": t.owner, "fixtures": t.fixtures, "tries": [(v.key, v.code) for v in versions[t.control.key]]}
                for t in self.tests
                if t.file == number and t.control.key in versions
            ]
            files.append({"path": path, "text": text, "tests": tests})
        folder.mkdir()
        (folder / "plan.json").write_text(json.dumps({"seconds": SECONDS, "files": files}))
        return Path(shutil.copy(Path(__file__).with_name("tryout.py"), folder))


def is_test_file(path: PurePath) -> bool:
    return path.suffix == ".py" and (path.name.startswith("test_") or path.name.endswith("_test.py"))


def make_plan(tests: dict[str, str], sources: Iterable[Source]) -> Plan:
    """Every version of every test that taskvet can change.

    ``tests``: the text of the test files, by their path where they run. ``sources``: the solution, for values that
    matter to it.
    """
    plan = Plan([], [])
    wanted = _numbers_and_strings(filter(None, (_parse(source.after) for source in sources)))
    for path, text in sorted(tests.items()):
        tree = _parse(text)
        if tree is None:
            continue
        functions = [(case, owner) for node, owner in _functions(tree) for case in _cases(node, owner)]
        for function, _ in functions:
            _Reveal().visit(function)
            _forget_expected(function)
            ast.fix_missing_locations(function)
        values = _Values(wanted, [function for function, _ in functions])
        for function, owner in functions:
            number = len(plan.tests)
            fixtures = [a.arg for a in function.args.args][1 if owner else 0 :]
            control = Version(f"{number}", ast.unparse(function))
            test = VariedTest(len(plan.files), function.name, owner, fixtures, control)
            for i, (code, statement, value) in enumerate(_versions(function, values), 1):
                test.versions.append(Version(f"{number}.{i}", code, statement, value))
            if test.versions:
                plan.tests.append(test)
        plan.files.append((path, text))
    return plan


def choose(tests: list[VariedTest], seconds: dict[str, float], budget: float, most: int) -> dict[str, list[Version]]:
    """The control and some versions of each test, shared out evenly, so that they take about ``budget`` seconds."""
    chosen = {t.control.key: [t.control] for t in tests}
    each = max(1, most // max(1, len(tests)))
    share = budget / max(1, len(tests))
    for test in tests:
        key = test.control.key
        fits = int(share / max(seconds.get(key, 0), 0.005))
        chosen[key] += spread(test.versions, max(1, min(each, fits)))
    return chosen


def _parse(text: str) -> ast.Module | None:
    try:
        return ast.parse(text)
    except (SyntaxError, ValueError):
        return None


def _numbers_and_strings(trees: Iterable[ast.AST]) -> dict[type, list]:
    """Those in the code, and the numbers next to them, where off-by-one mistakes show."""
    found: dict[type, list] = {int: [], float: [], str: []}
    for tree in trees:
        for node in ast.walk(tree):
            value = getattr(node, "value", None) if isinstance(node, ast.Constant) else None
            if isinstance(value, str) and len(value) <= 100:
                found[str].append(value)
            elif type(value) in (int, float):
                found[type(value)] += [value, value - 1, value + 1]
    return {kind: list(dict.fromkeys(values)) for kind, values in found.items()}


def _functions(tree: ast.Module):
    for node in tree.body:
        if isinstance(node, _FUNCTIONS) and node.name.startswith("test"):
            yield node, None
        elif isinstance(node, ast.ClassDef):
            for inner in node.body:
                if isinstance(inner, _FUNCTIONS) and inner.name.startswith("test"):
                    yield inner, node.name


def _cases(node: ast.FunctionDef | ast.AsyncFunctionDef, owner: str | None):
    """The test without decorators, once for each case if it's parametrized.

    The values of a case are assigned in the test, so that they can be changed. Other arguments are left to pytest.
    """
    if node.args.vararg or node.args.kwarg or node.args.kwonlyargs or node.args.defaults:
        return
    arguments = [a.arg for a in node.args.args][1 if owner else 0 :]
    cases = None
    for decorator in node.decorator_list:
        name = ast.unparse(decorator.func if isinstance(decorator, ast.Call) else decorator)
        if "mark." not in name or name.endswith((".skip", ".skipif", ".xfail")):
            return
        if name.endswith(".parametrize") and cases is None and len(decorator.args) >= 2:
            names, values = _literal(decorator.args[0]), decorator.args[1]
            names = [n.strip() for n in names.split(",")] if isinstance(names, str) else list(names or [])
            if names and set(names) <= set(arguments) and isinstance(values, (ast.List, ast.Tuple)):
                cases = [(names, parts) for v in values.elts if len(parts := _parts(v, len(names))) == len(names)] or None
    for names, parts in [([], [])] if cases is None else spread(cases, _MOST_CASES):
        function = copy.deepcopy(node)
        function.decorator_list, function.returns = [], None
        function.args.args = [a for a in function.args.args if a.arg not in names]
        for argument in function.args.args:
            argument.annotation = None
        function.body[:0] = [ast.Assign([ast.Name(n, ast.Store())], copy.deepcopy(p)) for n, p in zip(names, parts)]
        yield function


def _parts(case: ast.expr, count: int) -> list[ast.expr]:
    """The values of one case, for ``count`` arguments."""
    if isinstance(case, ast.Call) and ast.unparse(case.func).endswith("param"):
        return case.args
    return [case] if count == 1 else getattr(case, "elts", [])


def _literal(node: ast.AST):
    try:
        return ast.literal_eval(node)
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        return None


def _is_expected(node: ast.AST) -> bool:
    """Whether this side of a comparison is only the value that should come out."""
    if isinstance(node, ast.Call) and ast.unparse(node.func).endswith("approx"):
        return True
    return isinstance(node, ast.Constant) or _literal(node) is not None


def _show(values: list[ast.expr]) -> list[ast.stmt]:
    return [ast.Expr(ast.Call(ast.Name("_taskvet_show", ast.Load()), [value], [])) for value in values]


def _checked(test: ast.expr) -> list[ast.expr]:
    """What an assertion is about, without the values it should have."""
    if isinstance(test, ast.BoolOp):
        return [value for part in test.values for value in _checked(part)]
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        return _checked(test.operand)
    if isinstance(test, ast.Compare):
        return [side for side in (test.left, *test.comparators) if not _is_expected(side)] or [test]
    return [test]


class _Reveal(ast.NodeTransformer):
    """Makes a test show what it checks, instead of checking it."""

    def visit_Assert(self, node: ast.Assert):
        return _show(_checked(node.test))

    def visit_Expr(self, node: ast.Expr):
        call = node.value
        if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)):
            return node
        name, owner = call.func.attr, call.func.value
        if not (name.startswith("assert") and isinstance(owner, ast.Name) and owner.id == "self" and call.args):
            return node
        if name in _RAISES:
            skip = 2 if name == "assertRaisesRegex" else 1
            if len(call.args) <= skip:
                return node
            body = ast.Expr(ast.Call(call.args[skip], call.args[skip + 1 :], call.keywords))
            return ast.With([ast.withitem(self._raises())], [body])
        if name in _ONE_VALUE:
            return _show(_checked(call.args[0]))
        if name in _TWO_VALUES:
            values = [value for value in call.args[:2] if not _is_expected(value)] or [call.args[0]]
            return _show([part for value in values for part in _checked(value)])
        return node

    def visit_With(self, node: ast.With):
        for item in node.items:
            called = item.context_expr.func if isinstance(item.context_expr, ast.Call) else None
            name = called.attr if isinstance(called, ast.Attribute) else getattr(called, "id", None)
            if name in _RAISES:
                item.context_expr = self._raises()
        return self.generic_visit(node)

    @staticmethod
    def _raises() -> ast.expr:
        return ast.Call(ast.Name("_taskvet_raises", ast.Load()), [], [])


def _forget_expected(function: ast.AST) -> None:
    """Leave out ``expected = ...`` if the test only compares with it, because changing it tells nothing."""
    uses: dict[str, int] = {}
    for node in ast.walk(function):
        if isinstance(node, ast.Name):
            uses[node.id] = uses.get(node.id, 0) + 1
    shown: dict[str, int] = {}
    for node in ast.walk(function):
        if _is_show(node) and isinstance(node.value.args[0], ast.Name):
            shown[node.value.args[0].id] = shown.get(node.value.args[0].id, 0) + 1
    useless = set()
    for node in function.body:
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name) and _literal(node.value) is not None:
            name = node.targets[0].id
            if len(node.targets) == 1 and uses[name] == 1 + shown.get(name, 0):
                useless.add(name)

    class Remove(ast.NodeTransformer):
        def visit_Expr(self, node):
            return ast.Pass() if _is_show(node) and getattr(node.value.args[0], "id", None) in useless else node

        def visit_Assign(self, node):
            return ast.Pass() if getattr(node.targets[0], "id", None) in useless else node

    Remove().visit(function)


def _is_show(node: ast.AST) -> bool:
    return isinstance(node, ast.Expr) and isinstance(node.value, ast.Call) and getattr(node.value.func, "id", "") == "_taskvet_show"


class _Values:
    """Other values to put in the place of one in a test."""

    def __init__(self, solution: dict[type, list], functions: list[ast.AST]):
        self.solution = solution
        self.by_role: dict[tuple, dict[str, ast.expr]] = {}  # what the tests of this file have in each kind of place
        self.negative = False
        for function in functions:
            for path in _sites(function):
                node = _at(function, path)
                if _literal(node) is not None:
                    self.by_role.setdefault(_role(function, path), {}).setdefault(ast.unparse(node), node)
            self.negative |= any(isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.USub) for n in ast.walk(function))

    def others(self, function: ast.AST, path: tuple) -> list[ast.expr]:
        node = _at(function, path)
        elsewhere = [n for n in self.by_role.get(_role(function, path), {}).values() if _kind(n) == _kind(node)]
        return [*self._changed(node), *copy.deepcopy(spread(elsewhere, _FROM_TESTS))]

    def _changed(self, node: ast.AST) -> list[ast.expr]:
        if isinstance(node, ast.Constant):
            value = node.value
            if isinstance(value, bool):
                values = [not value]
            elif isinstance(value, (int, float)):
                values = [value + 1, value - 1, type(value)(0), *spread(self.solution[type(value)], _FROM_SOLUTION)]
                if not self.negative:  # it may make no sense here
                    values = [v for v in values if v >= 0]
            elif isinstance(value, str):
                values = [f" {value} ", value.swapcase(), value[:-1], value[1:], value + value[-1:], ""]
                values += spread(self.solution[str], _FROM_SOLUTION)
                values += spread(_without(value, self.solution[str]), _WITHOUT)
            else:
                return []
            return [ast.parse(repr(v), mode="eval").body for v in dict.fromkeys(values)]
        if isinstance(node, ast.Dict):
            return [
                ast.Dict(node.keys[:i] + node.keys[i + 1 :], node.values[:i] + node.values[i + 1 :])
                for i in range(min(3, len(node.keys)))
            ]
        if isinstance(node, ast.Tuple) or not node.elts:  # a tuple usually needs its length
            return []
        items = node.elts
        lists = [items[1:], items[:-1], items[::-1], [*items, items[0]], []]
        return [ast.List(copy.deepcopy(new), ast.Load()) for new in lists]


def _without(value: str, words: list[str]) -> list[str]:
    """The value without a string that the solution looks for, in any case: "Bearer k1" without "bearer " is "k1"."""
    found, lower = [], value.lower()
    if len(lower) != len(value):  # a few letters change length, and then the place found would be wrong
        return []
    for word in words:
        at = lower.find(word.lower()) if word.strip() and word != value else -1
        if at >= 0:
            found.append(value[:at] + value[at + len(word) :])
    return found


def _kind(node: ast.AST) -> tuple:
    return type(node), type(getattr(node, "value", None)), len(node.elts) if isinstance(node, ast.Tuple) else 0


def _role(function: ast.AST, path: tuple) -> tuple:
    """What the value is for: the variable it's assigned to, or the argument it is, and where inside that."""
    role: tuple = ()
    for i in range(len(path), 0, -1):
        parent, (name, index) = _at(function, path[: i - 1]), path[i - 1]
        if isinstance(parent, (ast.List, ast.Set)):
            role = ("item", *role)
        elif isinstance(parent, ast.Tuple):
            role = (index, *role)
        elif isinstance(parent, ast.Dict):
            key = parent.keys[index] if name == "values" else None
            role = (ast.unparse(key) if key else name, *role)
        elif isinstance(parent, ast.keyword):
            role = (parent.arg, *role)
        elif isinstance(parent, ast.Call):
            called = parent.func.attr if isinstance(parent.func, ast.Attribute) else ast.unparse(parent.func)
            return (called, name if name == "keywords" else index, *role)
        elif isinstance(parent, ast.Assign):
            return ("=", ast.unparse(parent.targets[0]), *role)
        else:
            return (type(parent).__name__, name, *role)
    return role


def _versions(function: ast.AST, values: _Values) -> Iterable[tuple[str, str, str]]:
    """(code, changed statement, new value) for the function with one value changed, each way once."""
    seen = {ast.unparse(function)}
    for path in _sites(function):
        for new in values.others(function, path):
            changed = copy.deepcopy(function)
            parent = _at(changed, path[:-1])
            name, index = path[-1]
            if index is None:
                setattr(parent, name, new)
            else:
                getattr(parent, name)[index] = new
            code = ast.unparse(ast.fix_missing_locations(changed))
            if code not in seen:
                seen.add(code)
                yield code, _statement(changed, path), ast.unparse(new)


def _sites(function: ast.AST) -> list[tuple]:
    """Where the values are: paths of (field, index) from the function down."""
    sites = []

    def walk(node: ast.AST, path: tuple) -> None:
        if isinstance(node, (ast.Constant, ast.List, ast.Tuple, ast.Dict)) and isinstance(getattr(node, "ctx", ast.Load()), ast.Load):
            sites.append(path)
        if isinstance(node, ast.JoinedStr) or (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)):
            return
        for name, value in ast.iter_fields(node):
            if name in ("args", "decorator_list", "returns", "annotation") and (node is function or name == "annotation"):
                continue
            for index, child in enumerate(value) if isinstance(value, list) else [(None, value)]:
                if isinstance(child, ast.AST):
                    walk(child, (*path, (name, index)))

    walk(function, ())
    return [path for path in sites if path]


def _at(node: ast.AST, path: tuple) -> ast.AST:
    for name, index in path:
        node = getattr(node, name) if index is None else getattr(node, name)[index]
    return node


def _statement(function: ast.AST, path: tuple) -> str:
    """The innermost statement on the path, without taskvet's own names."""
    node = function
    for i in range(1, len(path) + 1):
        step = _at(function, path[:i])
        if path[i - 1][0] == "decorator_list":
            return "@" + ast.unparse(step)
        if isinstance(step, ast.stmt):
            node = step
    if _is_show(node):
        node = node.value.args[0]
    return ast.unparse(node).splitlines()[0]
