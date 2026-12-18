"""Runs inside the task's environment, where taskvet isn't installed. Standard library only, Python 3.8 or later.

Reads tests.json next to this file: test files that taskvet wrote, each with the test file it was made from.
Puts each one next to that file, so that it finds the same helpers, runs pytest on it, and prints one JSON line
with the outcome of each of its tests. See suggest.py.

Where pytest isn't installed, as when the tests run in a container of their own, each test function is called
plainly, with stand-ins for pytest.raises and pytest.approx (the only parts of pytest that taskvet's tests use).
"""

import asyncio
import importlib.util
import inspect
import json
import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
import xml.etree.ElementTree as ET


def outcomes(report):
    """Each test's outcome, by the name of its function."""
    found = {}
    for case in ET.parse(report).getroot().iter("testcase"):
        if case.find("failure") is not None or case.find("error") is not None:
            found[case.get("name")] = "failed"
        elif case.find("skipped") is not None:
            found[case.get("name")] = "skipped"
        else:
            found[case.get("name")] = "passed"
    return found


def run(here, item, seconds):
    source = os.path.join(here, item["name"])
    folder = os.path.dirname(os.path.abspath(item["next_to"]))
    target = os.path.join(folder, item["name"])
    env = dict(os.environ)
    try:
        shutil.copyfile(source, target)
    except OSError:  # no place there: run it from here, with what's next to the tests importable
        target = source
        env["PYTHONPATH"] = os.pathsep.join(filter(None, [folder, env.get("PYTHONPATH")]))
    with_pytest = importlib.util.find_spec("pytest") is not None
    with tempfile.TemporaryDirectory(prefix="taskvet-") as tmp:
        report = os.path.join(tmp, "report")
        options = ["-q", "-p", "no:cacheprovider", "-o", "addopts=", "--junitxml", report]
        command = ["-m", "pytest", *options, target] if with_pytest else [os.path.abspath(__file__), "--plain", target, report]
        try:
            done = subprocess.run(
                [sys.executable, *command],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=seconds,
            )
            output = done.stdout.decode(errors="replace")
        except subprocess.TimeoutExpired:
            output = "took longer than %d seconds" % seconds
        found = {}
        if os.path.exists(report) and with_pytest:
            found = outcomes(report)
        elif os.path.exists(report):
            with open(report, encoding="utf-8") as f:
                found = json.load(f)
    if target != source:
        os.remove(target)
    return {"name": item["name"], "tests": found, "output": output[-3000:]}


class Raises:
    """Stands in for pytest.raises."""

    def __init__(self, kind, match=None):
        self.kind, self.value, self.type = kind, None, None

    def __enter__(self):
        return self

    def __exit__(self, kind, error, trace):
        if kind is None:
            raise AssertionError("DID NOT RAISE %s" % self.kind)
        if not issubclass(kind, self.kind):
            return False
        self.type, self.value = kind, error
        return True


class Approx:
    """Stands in for pytest.approx, for a number or a list, tuple or dict of numbers."""

    __hash__ = None

    def __init__(self, expected, rel=1e-6, absolute=1e-12):
        self.expected, self.rel, self.absolute = expected, rel, absolute

    def close(self, actual, expected):
        if all(isinstance(n, (int, float)) and not isinstance(n, bool) for n in (actual, expected)):
            return actual == expected or abs(actual - expected) <= max(self.rel * abs(expected), self.absolute)
        return actual == expected

    def __eq__(self, actual):
        expected = self.expected
        if isinstance(expected, dict):
            same = isinstance(actual, dict) and set(actual) == set(expected)
            return same and all(self.close(actual[key], value) for key, value in expected.items())
        if isinstance(expected, (list, tuple)):
            same = isinstance(actual, (list, tuple)) and len(actual) == len(expected)
            return same and all(self.close(a, e) for a, e in zip(actual, expected))
        return self.close(actual, expected)

    def __repr__(self):
        return "approx(%r)" % (self.expected,)


def call(function):
    result = function()
    if inspect.iscoroutine(result):
        asyncio.run(result)


def method(owner, name):
    """Calls a test in a class, set up as pytest would."""
    if issubclass(owner, unittest.TestCase):
        owner.setUpClass()
        case = owner(name)
        case.setUp()
        try:
            call(getattr(case, name))
        finally:
            case.tearDown()
            owner.tearDownClass()
        return
    case = owner()
    if hasattr(case, "setup_method"):
        case.setup_method(*[getattr(case, name)][: len(inspect.signature(case.setup_method).parameters)])
    call(getattr(case, name))


def plain(target, report):
    """Calls each test in the file, without pytest, and writes their outcomes to ``report``."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(target)))
    stand_in = types.ModuleType("pytest")
    stand_in.raises, stand_in.approx = Raises, Approx
    sys.modules["pytest"] = stand_in
    module = types.ModuleType("taskvet_suggested")
    module.__file__ = target
    with open(target, encoding="utf-8") as f:
        exec(compile(f.read(), target, "exec"), module.__dict__)
    tests = []
    for name, value in list(vars(module).items()):
        if inspect.isfunction(value) and name.startswith("test") and not inspect.signature(value).parameters:
            tests.append((name, lambda value=value: call(value)))
        elif inspect.isclass(value) and value.__module__ == module.__name__:
            for inner in vars(value):
                if inner.startswith("test") and inspect.isfunction(getattr(value, inner)):
                    tests.append((inner, lambda owner=value, inner=inner: method(owner, inner)))
    found = {}
    for name, test in tests:
        try:
            test()
            found[name] = "passed"
        except Exception as e:
            print("%s: %s: %s" % (name, type(e).__name__, e))
            found[name] = "failed"
    with open(report, "w", encoding="utf-8") as f:
        json.dump(found, f)


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    with open(os.path.join(here, "tests.json"), encoding="utf-8") as f:
        plan = json.load(f)
    for item in plan["files"]:
        print(json.dumps(run(here, item, plan["seconds"])), flush=True)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--plain"]:
        plain(*sys.argv[2:4])
    else:
        main()
