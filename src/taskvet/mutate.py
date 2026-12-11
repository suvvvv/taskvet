"""Small bugs ("mutants") planted in the reference solution's changed Python code.

If the hidden tests still pass with a bug planted, they don't really check that
part of the solution. Only lines the solution changes are mutated, because
those are the lines the task is about.

Changes that no test should have to notice are left out: assertions, the text
of errors and log lines that the instructions don't mention, default values of
a private function that every call replaces, and ``return False`` becoming
``return None`` (it becomes ``return True`` instead).
"""

from __future__ import annotations

import ast
import difflib
from dataclasses import dataclass
from pathlib import Path

from . import taskmd
from .task import Task

_COMPARE_SWAPS = {
    ast.Eq: ast.NotEq, ast.NotEq: ast.Eq,
    ast.Lt: ast.LtE, ast.LtE: ast.Lt,
    ast.Gt: ast.GtE, ast.GtE: ast.Gt,
    ast.Is: ast.IsNot, ast.IsNot: ast.Is,
    ast.In: ast.NotIn, ast.NotIn: ast.In,
}
_BINOP_SWAPS = {ast.Add: ast.Sub, ast.Sub: ast.Add, ast.Mult: ast.FloorDiv, ast.FloorDiv: ast.Mult, ast.Div: ast.Mult}
_SYMBOLS = {
    ast.Eq: "==", ast.NotEq: "!=", ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">=",
    ast.Is: "is", ast.IsNot: "is not", ast.In: "in", ast.NotIn: "not in",
    ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.FloorDiv: "//", ast.Div: "/",
    ast.And: "and", ast.Or: "or",
}
_LOGGERS = {"log", "logger", "logging"}
_LOG_METHODS = {"debug", "info", "warning", "warn", "error", "exception", "critical"}


@dataclass(frozen=True)
class Source:
    """A Python or Go file that the solution adds or changes. Bugs are planted only in Python."""

    path: str  # relative to the workspace root, or absolute in a container
    before: str | None  # None for a new file
    after: str
    origin: str | None = None  # Harbor only: the file in solution/ that contains this code


@dataclass(frozen=True)
class Mutant:
    path: str
    line: int
    description: str
    source: str  # the whole mutated file
    file: Source

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.description}"


class _Mutator(ast.NodeTransformer):
    """Walks a module, recording every mutation site on changed lines and applying the target one."""

    def __init__(self, changed_lines: set[int], instructions: str | None, target: int | None = None):
        self.changed_lines = changed_lines
        self.instructions = None if instructions is None else _one_line(instructions)
        self.target = target
        self.sites: list[tuple[int, str]] = []

    def visit(self, node: ast.AST) -> ast.AST:
        return node if getattr(node, "never_used", False) else super().visit(node)

    def _on_changed_line(self, node: ast.AST) -> bool:
        return getattr(node, "lineno", None) in self.changed_lines

    def _site(self, node: ast.AST, description: str) -> bool:
        """Record a site. Returns True if it's the one to apply."""
        self.sites.append((node.lineno, description))
        return len(self.sites) - 1 == self.target

    def visit_Compare(self, node: ast.Compare) -> ast.AST:
        if self._on_changed_line(node):
            for i, op in enumerate(node.ops):
                swap = _COMPARE_SWAPS.get(type(op))
                if swap and self._site(node, f"`{_SYMBOLS[type(op)]}` -> `{_SYMBOLS[swap]}`"):
                    node.ops[i] = swap()
        return self.generic_visit(node)

    def visit_BinOp(self, node: ast.BinOp) -> ast.AST:
        swap = _BINOP_SWAPS.get(type(node.op))
        if swap and self._on_changed_line(node):
            if self._site(node, f"`{_SYMBOLS[type(node.op)]}` -> `{_SYMBOLS[swap]}`"):
                node.op = swap()
        return self.generic_visit(node)

    def visit_BoolOp(self, node: ast.BoolOp) -> ast.AST:
        if self._on_changed_line(node):
            swap = ast.Or if isinstance(node.op, ast.And) else ast.And
            if self._site(node, f"`{_SYMBOLS[type(node.op)]}` -> `{_SYMBOLS[swap]}`"):
                node.op = swap()
        return self.generic_visit(node)

    def visit_UnaryOp(self, node: ast.UnaryOp) -> ast.AST:
        if isinstance(node.op, ast.Not) and self._on_changed_line(node):
            if self._site(node, "`not x` -> `x`"):
                return self.generic_visit(node.operand)
        return self.generic_visit(node)

    def visit_Return(self, node: ast.Return) -> ast.AST:
        # True and False are swapped in visit_Constant, and callers rarely tell False from None
        returns_something = node.value is not None and not (
            isinstance(node.value, ast.Constant) and (node.value.value is None or isinstance(node.value.value, bool))
        )
        if returns_something and self._on_changed_line(node):
            if self._site(node, "`return ...` -> `return None`"):
                node.value = ast.Constant(None)
                return node
        return self.generic_visit(node)

    def visit_Assert(self, node: ast.Assert) -> ast.AST:
        # The solution checking itself. A correct solution never fails its own assertions
        return node

    def visit_Raise(self, node: ast.Raise) -> ast.AST:
        if isinstance(node.exc, ast.Call):
            self._leave_unspecified_text(node.exc)
        return self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> ast.AST:
        if isinstance(node.func, ast.Attribute) and node.func.attr in _LOG_METHODS:
            owner = node.func.value
            name = owner.attr if isinstance(owner, ast.Attribute) else getattr(owner, "id", "")
            if name.lower().strip("_") in _LOGGERS:
                self._leave_unspecified_text(node)
        return self.generic_visit(node)

    def _leave_unspecified_text(self, call: ast.Call) -> None:
        """Mark the messages passed to ``call`` that the instructions don't mention. Without instructions, mark none."""
        for arg in call.args:
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and self.instructions is not None:
                arg.unspecified = _one_line(arg.value) not in self.instructions

    def visit_Expr(self, node: ast.Expr) -> ast.AST:
        # Leave docstrings and other bare constants alone
        if isinstance(node.value, ast.Constant):
            return node
        return self.generic_visit(node)

    def visit_JoinedStr(self, node: ast.JoinedStr) -> ast.AST:
        # The literal parts of an f-string can't be replaced independently
        return node

    def visit_Constant(self, node: ast.Constant) -> ast.AST:
        if not self._on_changed_line(node) or getattr(node, "unspecified", False):
            return node
        value = node.value
        if isinstance(value, bool):
            if self._site(node, f"`{value}` -> `{not value}`"):
                return ast.copy_location(ast.Constant(not value), node)
        elif isinstance(value, (int, float)):
            if self._site(node, f"`{value!r}` -> `{value + 1!r}`"):
                return ast.copy_location(ast.Constant(value + 1), node)
        elif isinstance(value, str) and value:
            if self._site(node, f"`{_short(value)}` -> `''`"):
                return ast.copy_location(ast.Constant(""), node)
        return node


def _parse(text: str) -> ast.Module:
    """The code, with the default values marked that can't matter: those of a private function that every call replaces."""
    tree = ast.parse(text)
    functions: dict[str, list[tuple[ast.FunctionDef | ast.AsyncFunctionDef, bool]]] = {}
    calls: dict[str, list[ast.Call]] = {}
    mentions: dict[str, int] = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                functions.setdefault(child.name, []).append((child, isinstance(node, ast.ClassDef)))
        name = node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else None
        if name:
            mentions[name] = mentions.get(name, 0) + 1
        if isinstance(node, ast.Call):
            called = node.func
            name = called.id if isinstance(called, ast.Name) else getattr(called, "attr", None)
            calls.setdefault(name, []).append(node)
    for name, found in functions.items():
        # Only if all its uses are in view: one function of that name, which is always called and never passed around
        if not name.startswith("_") or name.endswith("__") or len(found) > 1 or mentions.get(name, 0) != len(calls.get(name, ())):
            continue
        [(function, method)] = found
        if not calls.get(name) or function.decorator_list:
            continue
        arguments = function.args
        positional = [a.arg for a in (*arguments.posonlyargs, *arguments.args)][1 if method else 0 :]
        defaults = dict(zip(reversed(positional), reversed(arguments.defaults)))
        defaults |= {a.arg: d for a, d in zip(arguments.kwonlyargs, arguments.kw_defaults) if d}
        for argument, default in defaults.items():
            default.never_used = all(_passes(call, argument, positional) for call in calls[name])
    return tree


def _passes(call: ast.Call, argument: str, positional: list[str]) -> bool:
    """Whether the call certainly gives this argument a value."""
    if any(isinstance(a, ast.Starred) for a in call.args):
        return False
    return argument in positional[: len(call.args)] or any(k.arg == argument for k in call.keywords)


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _short(value: str) -> str:
    text = repr(value)
    return text if len(text) <= 24 else text[:21] + "..."


def _changed_lines(before: str | None, after: str) -> set[int]:
    after_lines = after.splitlines()
    if before is None:
        return set(range(1, len(after_lines) + 1))
    matcher = difflib.SequenceMatcher(a=before.splitlines(), b=after_lines, autojunk=False)
    changed: set[int] = set()
    for tag, _, _, j1, j2 in matcher.get_opcodes():
        if tag in ("replace", "insert"):
            changed.update(range(j1 + 1, j2 + 1))
    return changed


def _sites(file: Source, instructions: str | None) -> list[tuple[int, str]]:
    """The line and description of every bug that can be planted in the file."""
    try:
        tree = _parse(file.after)
    except SyntaxError:
        return []
    survey = _Mutator(_changed_lines(file.before, file.after), instructions)
    survey.visit(tree)
    return survey.sites


def _plant(file: Source, instructions: str | None, index: int, line: int, description: str) -> Mutant:
    mutator = _Mutator(_changed_lines(file.before, file.after), instructions, target=index)
    mutated = mutator.visit(_parse(file.after))
    source = ast.unparse(ast.fix_missing_locations(mutated))
    return Mutant(file.path, line, description, source + "\n", file)


def control(file: Source) -> Mutant:
    """The file with no bug, rewritten the way mutants are. If the tests fail on it, its mutants prove nothing."""
    if not file.path.endswith(".py"):
        return Mutant(file.path, 0, "no change", file.after, file)  # left-out parts of it aren't rewritten
    return Mutant(file.path, 0, "no change", ast.unparse(ast.parse(file.after)) + "\n", file)


def solution_sources(task: Task) -> list[Source]:
    sources = []
    for path in sorted(task.solution_dir.rglob("*.py")):
        rel = path.relative_to(task.solution_dir).as_posix()
        original = task.repo_dir / rel
        sources.append(Source(rel, original.read_text() if original.is_file() else None, path.read_text()))
    return sources


def spread(items: list, limit: int) -> list:
    """At most ``limit`` of the items, evenly spaced."""
    if len(items) <= limit:
        return items
    step = len(items) / max(limit, 1)
    return [items[int(i * step)] for i in range(limit)]


def mutants_of(sources: list[Source], limit: int, instructions: str | None = None) -> list[Mutant]:
    """Mutants of every file, spread evenly if there are more than ``limit``."""
    if limit <= 0:
        return []
    python = [file for file in sources if file.path.endswith(".py")]
    sites = [(file, instructions, i, *site) for file in python for i, site in enumerate(_sites(file, instructions))]
    return [_plant(*site) for site in spread(sites, limit)]


def read_instructions(root: Path, name: str = "instruction.md") -> str | None:
    """What the agent is asked to do, if the task has it in ``name``."""
    path = root / name
    if not path.is_file():
        return None
    text = path.read_text(encoding="utf-8", errors="replace")
    return taskmd.prompt(text) if name == taskmd.FILE else text


def generate_mutants(task: Task, limit: int) -> list[Mutant]:
    return mutants_of(solution_sources(task), limit, read_instructions(task.root, task.instructions_file))
