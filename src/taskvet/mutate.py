"""Small bugs ("mutants") planted in the reference solution's changed Python code.

If the hidden tests still pass with a bug planted, they don't really check that
part of the solution. Only lines the solution changes are mutated, because
those are the lines the task is about.
"""

from __future__ import annotations

import ast
import difflib
from dataclasses import dataclass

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


@dataclass(frozen=True)
class Source:
    """A Python file that the solution adds or changes."""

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

    def __init__(self, changed_lines: set[int], target: int | None = None):
        self.changed_lines = changed_lines
        self.target = target
        self.sites: list[tuple[int, str]] = []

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
        returns_something = node.value is not None and not (
            isinstance(node.value, ast.Constant) and node.value.value is None
        )
        if returns_something and self._on_changed_line(node):
            if self._site(node, "`return ...` -> `return None`"):
                node.value = ast.Constant(None)
                return node
        return self.generic_visit(node)

    def visit_Expr(self, node: ast.Expr) -> ast.AST:
        # Leave docstrings and other bare constants alone
        if isinstance(node.value, ast.Constant):
            return node
        return self.generic_visit(node)

    def visit_JoinedStr(self, node: ast.JoinedStr) -> ast.AST:
        # The literal parts of an f-string can't be replaced independently
        return node

    def visit_Constant(self, node: ast.Constant) -> ast.AST:
        if not self._on_changed_line(node):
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


def _sites(file: Source) -> list[tuple[int, str]]:
    """The line and description of every bug that can be planted in the file."""
    try:
        tree = ast.parse(file.after)
    except SyntaxError:
        return []
    survey = _Mutator(_changed_lines(file.before, file.after))
    survey.visit(tree)
    return survey.sites


def _plant(file: Source, index: int, line: int, description: str) -> Mutant:
    mutator = _Mutator(_changed_lines(file.before, file.after), target=index)
    mutated = mutator.visit(ast.parse(file.after))
    source = ast.unparse(ast.fix_missing_locations(mutated))
    return Mutant(file.path, line, description, source + "\n", file)


def control(file: Source) -> Mutant:
    """The file with no bug, rewritten the way mutants are. If the tests fail on it, its mutants prove nothing."""
    return Mutant(file.path, 0, "no change", ast.unparse(ast.parse(file.after)) + "\n", file)


def solution_sources(task: Task) -> list[Source]:
    sources = []
    for path in sorted(task.solution_dir.rglob("*.py")):
        rel = path.relative_to(task.solution_dir).as_posix()
        original = task.repo_dir / rel
        sources.append(Source(rel, original.read_text() if original.is_file() else None, path.read_text()))
    return sources


def mutants_of(sources: list[Source], limit: int) -> list[Mutant]:
    """Mutants of every file, spread evenly if there are more than ``limit``."""
    if limit <= 0:
        return []
    sites = [(file, i, *site) for file in sources for i, site in enumerate(_sites(file))]
    if len(sites) > limit:
        step = len(sites) / limit
        sites = [sites[int(i * step)] for i in range(limit)]
    return [_plant(*site) for site in sites]


def generate_mutants(task: Task, limit: int) -> list[Mutant]:
    return mutants_of(solution_sources(task), limit)
