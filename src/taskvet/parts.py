"""The reference solution with one part left out.

A wrong answer is often an unfinished one: it fixes two of the three places that
need it. If the hidden tests still pass when a part of the solution is missing,
they would pass that answer too.

A part is a block of changed lines in a file that already existed. Blocks that
only make sense together, such as the two ends of a new ``try``, are one part.

Parts that no test should have to notice are skipped: comments, docstrings, type
hints, assertions, imports (except in ``__init__.py``, where they decide what the
package offers), and the text of errors and log lines that the instructions
don't mention.

Go files are split the same way. Comments, spacing, imports and the text of
error and log messages are skipped there, and a part that doesn't compile when
left out isn't counted.
"""

from __future__ import annotations

import ast
import difflib
import textwrap
import warnings
from dataclasses import dataclass

from . import golang
from .mutate import Mutant, Source, _Mutator, spread

_Block = tuple[int, int, int, int]  # lines [i1:i2] of the old file became lines [j1:j2] of the new one


@dataclass(frozen=True)
class Part(Mutant):
    """``source`` is the solution's file without this part."""

    removed: tuple[str, ...]  # the old lines, which are back when the part is left out
    added: tuple[str, ...]  # the solution's lines, which are missing then


class _Essence(_Mutator):
    """Drops everything that tests shouldn't have to notice, so that what's left can be compared."""

    def __init__(self, instructions: str | None, keep_imports: bool):
        super().__init__(set(), instructions)
        self.keep_imports = keep_imports

    def visit_Import(self, node: ast.Import | ast.ImportFrom) -> ast.AST | None:
        return node if self.keep_imports else None

    visit_ImportFrom = visit_Import

    def visit_Assert(self, node: ast.Assert) -> None:
        return None

    def visit_Pass(self, node: ast.Pass) -> None:
        return None

    def visit_Expr(self, node: ast.Expr) -> ast.AST | None:
        return None if isinstance(node.value, ast.Constant) else self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> ast.AST:
        node.returns = None
        return self.generic_visit(node)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_arg(self, node: ast.arg) -> ast.AST:
        node.annotation = None
        return node

    def visit_AnnAssign(self, node: ast.AnnAssign) -> ast.AST:
        node.annotation = ast.Constant(None)
        return self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> ast.AST:
        return ast.Constant("") if getattr(node, "unspecified", False) else node


def _essence(path: str, source: str, instructions: str | None) -> str:
    keep_imports = path.rsplit("/", 1)[-1] == "__init__.py"
    return ast.dump(_Essence(instructions, keep_imports).visit(ast.parse(source)))


def _blocks(before: list[str], after: list[str]) -> list[_Block]:
    opcodes = difflib.SequenceMatcher(a=before, b=after, autojunk=False).get_opcodes()
    return [tuple(lines) for tag, *lines in opcodes if tag != "equal"]


def _without(before: list[str], after: list[str], blocks: list[_Block]) -> str:
    """The new file with the old lines back in these blocks."""
    lines = list(after)
    for i1, i2, j1, j2 in reversed(blocks):
        lines[j1:j2] = before[i1:i2]
    return "\n".join(lines) + "\n"


def is_go(path: str) -> bool:
    return path.endswith(".go")


def _valid(path: str, source: str) -> bool:
    if is_go(path):
        return golang.valid(source)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            compile(source, "part", "exec", dont_inherit=True)
    except (SyntaxError, ValueError):
        return False
    return True


def _the_essence(path: str, source: str, instructions: str | None) -> str:
    return golang.essence(source, instructions) if is_go(path) else _essence(path, source, instructions)


def _parts(file: Source, instructions: str | None) -> list[Part]:
    if file.before is None or not _valid(file.path, file.after):
        return []
    before, after = file.before.splitlines(), file.after.splitlines()
    blocks = _blocks(before, after)
    whole = _the_essence(file.path, file.after, instructions)
    parts, start = [], 0
    while start < len(blocks):
        # Take as many blocks as it needs to still be valid code
        for end in range(start + 1, len(blocks) + 1):
            source = _without(before, after, blocks[start:end])
            if _valid(file.path, source):
                break
        else:
            start += 1
            continue
        i1, _, j1, _ = blocks[start]
        _, i2, _, j2 = blocks[end - 1]
        start = end
        if _the_essence(file.path, source, instructions) != whole:
            if not is_go(file.path):
                # Rewritten the way mutants are, so that the same control covers both
                source = ast.unparse(ast.parse(source)) + "\n"
            line = min(j1 + 1, max(len(after), 1))
            parts.append(Part(file.path, line, "left out", source, file, tuple(before[i1:i2]), tuple(after[j1:j2])))
    return parts


def parts_of(sources: list[Source], limit: int, instructions: str | None = None) -> list[Part]:
    """The parts of the solution, spread evenly if there are more than ``limit``."""
    return spread([part for file in sources for part in _parts(file, instructions)], limit)


_SHOWN = 5


def _diff(mark: str, lines: list[str]) -> list[str]:
    code = [f"    {mark} {line}" for line in lines if line.strip() and not line.lstrip().startswith(("#", "//"))]
    if len(code) > _SHOWN:
        code = code[: _SHOWN - 1] + [f"    {mark} ... {len(code) - _SHOWN + 1} more lines"]
    return code


def describe(part: Part) -> list[str]:
    """Where the part is, followed by its code as a diff."""
    where = f"{part.path}:{part.line}"
    if len(part.added) > 1:
        where += f"-{part.line + len(part.added) - 1}"
    elif not part.added:
        where += " (code that the solution deletes)"
    code = textwrap.dedent("\n".join(part.removed + part.added)).split("\n")
    split = len(part.removed)
    return [f"can be left out: {where}", *_diff("-", code[:split]), *_diff("+", code[split:])]
