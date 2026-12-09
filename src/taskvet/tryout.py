"""Runs inside the task's environment, where taskvet isn't installed. Standard library only, Python 3.8 or later.

Reads plan.json next to this file: test files, and for each of their tests some versions
of its code, with one value changed. Runs every version in a process of its own and
prints what it showed, one JSON line each. See vary.py.

If there is pytest, it sets up each test, so fixtures work. Then the versions are run in
the place of the test.
"""

import asyncio
import inspect
import json
import os
import re
import select
import shutil
import signal
import sys
import tempfile
import time
import types
import warnings

CHANGES = {"os.remove", "os.rename", "os.rmdir", "os.mkdir", "os.link", "os.symlink", "os.truncate", "os.chmod", "os.chown"}
OUTSIDE = {"os.system", "os.exec", "os.posix_spawn", "os.fork", "os.forkpty", "os.kill", "subprocess.Popen", "socket.connect", "shutil.rmtree", "shutil.move"}
WRITING = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
MOST = 20000  # characters shown by one version


class Stopped(BaseException):
    """The test tried to change something outside its own temporary folder."""


class Raised:
    """Stands in for pytest.raises and assertRaises: shows which error there was, if any."""

    value = exception = type = None

    def __init__(self, show):
        self.show = show

    def __enter__(self):
        return self

    def __exit__(self, kind, error, trace):
        if kind is not None and not issubclass(kind, Exception):
            return False
        self.type, self.value, self.exception = kind, error, error
        self.show(types.SimpleNamespace(taskvet="raises " + kind.__name__ if kind else "raises nothing"))
        return True

    def match(self, pattern):
        return bool(re.search(pattern, str(self.value)))


def plain(value, depth=0):
    """The value as text. Like ==, it doesn't depend on the order in sets and dicts, or on where objects are in memory."""
    if isinstance(value, types.SimpleNamespace) and hasattr(value, "taskvet"):
        return value.taskvet
    if depth < 8:
        kind = type(value)
        if kind is float:
            return "%.9g" % value if value != int_or_none(value) else repr(value)
        if kind in (list, tuple):
            inside = ", ".join(plain(v, depth + 1) for v in value)
            return "[%s]" % inside if kind is list else "(%s%s)" % (inside, "," if len(value) == 1 else "")
        if kind in (set, frozenset):
            return "{%s}" % ", ".join(sorted(plain(v, depth + 1) for v in value)) if value else "set()"
        if isinstance(value, dict):
            return "{%s}" % ", ".join(sorted("%s: %s" % (plain(k, depth + 1), plain(v, depth + 1)) for k, v in value.items()))
    return re.sub(r"0x[0-9a-fA-F]{6,}", "0x", repr(value))


def int_or_none(value):
    try:
        return int(value)
    except (ValueError, OverflowError):
        return None


def guard(*folders):
    """Stop accidents with values nobody chose, such as deleting a folder. This is not a sandbox."""
    folders = tuple(os.path.realpath(folder) + os.sep for folder in folders if folder)

    def inside(path):
        try:
            path = os.path.realpath(os.fsdecode(path))
        except (TypeError, ValueError):
            return isinstance(path, int)  # a file that is already open
        return path == os.devnull or path.startswith(folders)

    def check(event, args):
        if event == "open":
            path, mode, flags = args
            changes = bool((flags or 0) & WRITING) or bool(set(str(mode or "")) & set("wax+"))
            allowed = not changes or inside(path)
        elif event in CHANGES:
            paths = args[:2] if event in ("os.rename", "os.link") else args[:1]
            allowed = all(inside(p) for p in paths) or (len(args) > 1 and isinstance(args[-1], int) and args[-1] >= 0)
        else:
            allowed = event not in OUTSIDE or (event == "shutil.rmtree" and inside(args[0]))
        if not allowed:
            raise Stopped(event)

    sys.addaudithook(check)


def run(names, test, code, folder, shared, fixtures):
    """("ok" or "error", what was shown). ``shared``: the folder where pytest's own temporary folders are."""
    shown = []

    def show(value):
        shown.append(plain(value))
        if sum(map(len, shown)) > MOST:
            raise Stopped("too much to show")

    owner = names[test["class"]] if test["class"] else None
    names = dict(names, _taskvet_show=show, _taskvet_raises=lambda *a, **k: Raised(show))
    tempfile.tempdir = folder
    os.environ["TMPDIR"] = folder
    guard(folder, shared)
    try:
        exec(code, names)
        function = names[test["name"]]
        if owner is None:
            result = function(**fixtures)
        else:
            setattr(owner, test["name"], function)
            if hasattr(owner, "setUpClass"):
                owner.setUpClass()
                case = owner(test["name"])
                case.setUp()
            else:
                case = owner()
                if hasattr(case, "setup_method"):
                    set_up = case.setup_method
                    set_up(*[function][: len(inspect.signature(set_up).parameters)])
            result = getattr(case, test["name"])(**fixtures)
        if inspect.iscoroutine(result):
            asyncio.run(result)
    except Exception as e:
        return "error", shown + ["raises " + type(e).__name__]
    return "ok", shown


def attempt(names, test, code, seconds, shared=None, fixtures={}):
    """Like run, in a process of its own that can be stopped."""
    with tempfile.TemporaryDirectory(prefix="taskvet-try-") as folder:
        receive, send = os.pipe()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # about threads, from fork
            child = os.fork()
        if child == 0:
            try:
                os.setsid()
                os.close(receive)
                quiet = os.open(os.devnull, os.O_RDWR)
                for stream in (0, 1, 2):
                    os.dup2(quiet, stream)
                try:
                    result = run(names, test, code, folder, shared, fixtures)
                except BaseException as e:
                    result = "stopped", [type(e).__name__]
                data = json.dumps(result).encode()
                while data:
                    data = data[os.write(send, data) :]
            finally:
                os._exit(0)
        os.close(send)
        data, end = b"", time.monotonic() + seconds
        while True:
            left = end - time.monotonic()
            if left <= 0 or not select.select([receive], [], [], left)[0]:
                data = b""
                break
            piece = os.read(receive, 65536)
            if not piece:
                break
            data += piece
        os.close(receive)
        for stop in (os.killpg, os.kill):
            try:
                stop(child, signal.SIGKILL)
            except OSError:
                pass
        os.waitpid(child, 0)
    return json.loads(data) if data else ["stopped", ["time"]]


class Tries:
    """Runs the versions of tests and writes down the results."""

    def __init__(self, plan, out):
        self.seconds, self.out = plan["seconds"], out
        self.waiting = {}
        for file in plan["files"]:
            for test in file["tests"]:
                place = (os.path.realpath(file["path"]), test["class"], test["name"])
                self.waiting.setdefault(place, []).append(test)

    def run(self, place, names, shared=None, fixtures={}):
        for test in self.waiting.pop(place, ()):
            if not set(test["fixtures"]) <= set(fixtures):
                continue
            given = {name: fixtures[name] for name in test["fixtures"]}
            with tempfile.TemporaryDirectory(prefix="taskvet-keep-") as keep:
                used = bool(shared and os.listdir(shared))
                if used:
                    shutil.copytree(shared, os.path.join(keep, "kept"), symlinks=True)
                for key, code in test["tries"]:
                    start = time.monotonic()
                    status, shown = attempt(names, test, code, self.seconds, shared, given)
                    row = {"key": key, "status": status, "shown": shown, "seconds": round(time.monotonic() - start, 3)}
                    self.out.write(json.dumps(row) + "\n")
                    if used:  # the next version must find the folder as this one did
                        shutil.rmtree(shared, ignore_errors=True)
                        shutil.copytree(os.path.join(keep, "kept"), shared, symlinks=True)
            self.out.flush()


class Plugin:
    """Lets pytest collect the tests and set them up, and then takes over."""

    def __init__(self, tries, shared):
        self.tries, self.shared = tries, shared

    @staticmethod
    def place(item):
        owner = getattr(item, "cls", None)
        name = getattr(item, "originalname", None) or item.name
        return os.path.realpath(str(getattr(item, "path", None) or item.fspath)), owner and owner.__name__, name

    def pytest_collection_modifyitems(self, items):
        first = {}
        for item in items:
            if self.place(item) in self.tries.waiting:
                first.setdefault(self.place(item), item)
        items[:] = first.values()

    def pytest_runtest_protocol(self, item, nextitem):
        if hasattr(getattr(item, "cls", None), "setUpClass"):  # unittest needs no fixtures
            self.tries.run(self.place(item), vars(item.module), self.shared)
            return True

    def pytest_pyfunc_call(self, pyfuncitem):
        self.tries.run(self.place(pyfuncitem), vars(pyfuncitem.module), self.shared, dict(pyfuncitem.funcargs))
        return True

    pytest_pyfunc_call.pytest_impl = pytest_runtest_protocol.pytest_impl = {"tryfirst": True}


def without_pytest(plan, tries):
    for number, file in enumerate(plan["files"]):
        name = "taskvet_tests_%d" % number
        module = types.ModuleType(name)
        module.__file__ = os.path.abspath(file["path"])
        sys.modules[name] = module
        try:
            exec(compile(file["text"], file["path"], "exec"), module.__dict__)
        except BaseException:
            continue
        for test in file["tests"]:
            tries.run((os.path.realpath(file["path"]), test["class"], test["name"]), module.__dict__)


def main():
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "plan.json"), encoding="utf-8") as f:
        plan = json.load(f)
    sys.path[0] = os.getcwd()  # not this folder
    sys.path.append(os.path.join(os.getcwd(), "src"))
    out = os.fdopen(os.dup(1), "w")
    os.dup2(os.open(os.devnull, os.O_WRONLY), 1)
    tries = Tries(plan, out)
    try:
        import pytest
    except ImportError:
        pytest = None
    if pytest:
        with tempfile.TemporaryDirectory(prefix="taskvet-pytest-") as folder:
            shared = os.path.join(os.path.realpath(folder), "shared")
            os.mkdir(shared)
            options = ["-q", "-s", "-p", "no:cacheprovider", "-o", "addopts=", "--continue-on-collection-errors"]
            files = [file["path"] for file in plan["files"] if file["tests"]]
            pytest.main([*options, "--basetemp", shared, *files], plugins=[Plugin(tries, shared)])
    without_pytest(plan, tries)  # what pytest couldn't load, or everything
    out.flush()


if __name__ == "__main__":
    main()
