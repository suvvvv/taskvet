"""Just enough Go for leaving out parts of a solution: is it still Go, and did the logic change?

No Go toolchain is needed. If ``gofmt`` is installed it decides what parses;
otherwise brackets, strings and comments must at least be closed.
"""

from __future__ import annotations

import re
import shutil
import subprocess

_TOKEN = re.compile(
    r"""
    (?P<line_comment>//[^\n]*)
  | (?P<block_comment>/\*.*?\*/)
  | (?P<raw>`[^`]*`)
  | (?P<string>"(?:[^"\\\n]|\\.)*")
  | (?P<rune>'(?:[^'\\\n]|\\.)*')
  | (?P<space>\s+)
  | (?P<word>[A-Za-z_0-9.]+)
  | (?P<other>.)
    """,
    re.VERBOSE | re.DOTALL,
)
_PAIRS = {")": "(", "]": "[", "}": "{"}


def _tokens(source: str) -> list[str] | None:
    """The tokens of the code, without comments and spacing, or None if a string or comment isn't closed."""
    tokens, position = [], 0
    while position < len(source):
        match = _TOKEN.match(source, position)
        kind, text = match.lastgroup, match.group()
        if kind == "other" and text in "\"'`" or kind == "other" and source.startswith("/*", position):
            return None
        if kind == "space" and "\n" in text:
            tokens.append(";")  # Go ends statements at line ends; keep them, or `a\nb` would equal `ab`
        elif kind not in ("line_comment", "block_comment", "space"):
            tokens.append(text)
        position = match.end()
    return tokens


def _balanced(tokens: list[str]) -> bool:
    stack = []
    for token in tokens:
        if token in "([{":
            stack.append(token)
        elif token in _PAIRS:
            if not stack or stack.pop() != _PAIRS[token]:
                return False
    return not stack


def valid(source: str) -> bool:
    """Whether the file is still Go, as far as can be told without compiling it."""
    gofmt = shutil.which("gofmt")
    if gofmt:
        try:
            return subprocess.run([gofmt, "-e"], input=source.encode(), capture_output=True, timeout=30).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            pass
    tokens = _tokens(source)
    return tokens is not None and _balanced(tokens) and "package" in tokens


# Calls whose text is a message for people: errors, logs, panics and writes to stderr
_MESSAGES = re.compile(r"^(fmt\.Errorf|errors\.New|panic|log\.\w+|\w+\.(Debug|Info|Warn|Warning|Error)f?)$")
_STDERR_WRITES = re.compile(r"^fmt\.Fprint(f|ln)?$")


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _blank_messages(tokens: list[str], instructions: str | None) -> list[str]:
    """The text of messages that the instructions don't mention, replaced by "". Without instructions, none is."""
    if instructions is None:
        return tokens
    mentioned = _one_line(instructions)
    out, stack = [], []  # stack: for each open "(", whether it is a message call
    for n, token in enumerate(tokens):
        if token == "(":
            name = tokens[n - 1] if n else ""
            stderr = _STDERR_WRITES.match(name) and tokens[n + 1 : n + 2] == ["os.Stderr"]
            stack.append(bool(_MESSAGES.match(name) or stderr))
        elif token == ")" and stack:
            stack.pop()
        elif stack and stack[-1] and token[:1] in "\"`" and _one_line(token[1:-1]) not in mentioned:
            token = '""'
        out.append(token)
    return out


def essence(source: str, instructions: str | None = None) -> str:
    """The code with what tests shouldn't have to notice taken out: comments, spacing, imports, and the text
    of error and log messages that the instructions don't mention."""
    tokens = _blank_messages(_tokens(source) or [], instructions)
    kept, i = [], 0
    while i < len(tokens):
        if tokens[i] == "import":
            i += 1
            if i < len(tokens) and tokens[i] == "(":
                while i < len(tokens) and tokens[i] != ")":
                    i += 1
            else:
                while i < len(tokens) and tokens[i] != ";":
                    i += 1
            i += 1
            continue
        kept.append(tokens[i])
        i += 1
    # Blank lines and comment lines leave runs of ";"; one is enough
    return " ".join(t for n, t in enumerate(kept) if t != ";" or (n and kept[n - 1] != ";"))
