"""``taskvet compare``: answers that pass the tests but don't behave like the reference solution."""

import json
import os
import subprocess
from pathlib import Path

import pytest
from test_harbor import make_task, needs_docker

from taskvet import runner
from taskvet.answers import Answer, AnswerError, load_answers
from taskvet.cli import load_task, main
from taskvet.compare import compare, format_comparison, load_inputs
from taskvet.runner import Shown
from taskvet.task import TaskError

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "unfinished-fix"
DOUBLE = "def double(x):\n    return x * 2\n"


def write(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return root


@pytest.fixture
def small(tmp_path):
    """A task to write double(), whose only test is double(2) == 4."""

    def run(answers: dict[str, str], inputs: dict[str, str], solution: str = DOUBLE, repo: str = "", **options):
        write(
            tmp_path,
            {
                "task/task.toml": 'test_command = "python -m pytest -q tests"',
                "task/repo/app.py": repo,
                "task/solution/app.py": solution,
                "task/tests/test_app.py": "from app import double\n\ndef test():\n    assert double(2) == 4\n",
                **{f"answers/{name}": text for name, text in answers.items()},
                **{f"inputs/{name}": text for name, text in inputs.items()},
            },
        )
        found = load_answers(tmp_path / "answers"), load_inputs(tmp_path / "inputs")
        return compare(load_task(str(tmp_path / "task")), *found, **options)

    return run


def test_the_example(capsys):
    args = ["compare", str(EXAMPLE), "--answers", str(EXAMPLE / "answers"), "--try", str(EXAMPLE / "inputs")]
    assert main(args) == 1
    out = capsys.readouterr().out
    assert "2 of 2 answers passed the tests" in out
    assert "✓ SAME  add.py" in out
    assert "! DIFF  rename.py: 1 of 2 answers differs" in out
    assert """reference: prints "{1: 'Grace'}\"""" in out
    assert """only-add.patch: prints "{1: ' Grace '}\"""" in out
    assert "1 of 2 passing answers differs from the reference solution" in out

    assert main([*args, "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["different"] == ["only-add.patch"]
    assert [i["name"] for i in report["inputs"] if i["different"]] == ["rename.py"]


def test_answers_that_fail_the_tests_are_not_compared(small):
    result = small(
        {"square/app.py": "def double(x):\n    return x ** 2\n", "triple/app.py": "def double(x):\n    return x * 3\n"},
        {"three.py": "from app import double\nprint(double(3))"},
    )
    assert (result.passed, result.failed, result.different) == (["square"], ["triple"], ["square"])


def test_with_passed_the_tests_are_not_run(small):
    answers = {"triple/app.py": "def double(x):\n    return x * 3\n"}
    result = small(answers, {"three.py": "from app import double\nprint(double(3))"}, grade=False)
    assert result.different == ["triple"]
    assert "passed the tests" not in format_comparison(result)


def test_answers_that_do_the_same_wrong_thing_are_listed_together(small):
    square = "def double(x):\n    return x ** 2\n"
    result = small(
        {"a/app.py": square, "b/app.py": square, "c/app.py": "def double(x):\n    return 4\n"},
        {"three.py": "from app import double\nprint(double(3))"},
    )
    assert [names for _, names in result.inputs[0].different] == [["a", "b"], ["c"]]
    assert "check whether the reference is wrong" in format_comparison(result)


def test_one_odd_answer_says_nothing_about_the_reference(small):
    result = small({"a/app.py": "def double(x):\n    return x ** 2\n"}, {"i.py": "from app import double\nprint(double(3))"})
    assert "reference is wrong" not in format_comparison(result)


def test_something_the_answer_broke(small):
    hello = "def hello():\n    print('hello')\n"
    result = small({"a/app.py": DOUBLE}, {"hello.py": "import app\napp.hello()"}, solution=DOUBLE + hello, repo=hello)
    assert result.inputs[0].start_agrees
    text = format_comparison(result)
    assert "this worked before" in text
    assert "a: prints nothing, exits with code 1 (\"AttributeError: module 'app' has no attribute 'hello'\")" in text


def test_an_input_is_skipped_if_the_reference_changes_its_mind(small):
    result = small({"a/app.py": DOUBLE}, {"order.py": "print(set('abcdefgh'))", "time.py": "import os; print(os.urandom(9))"})
    assert all("every time" in item.skipped for item in result.inputs)
    assert result.different == []


def test_an_answer_that_is_only_sometimes_different(small):
    answer = DOUBLE + "\ndef names():\n    import os\n    return 'ab' if os.environ['PYTHONHASHSEED'] == '1' else 'ba'\n"
    result = small({"a/app.py": answer}, {"n.py": "import app\nprint(app.names())"}, DOUBLE + "\ndef names():\n    return 'ab'\n")
    assert (result.different, result.inputs[0].unsteady) == ([], ["a"])


def test_an_input_that_never_ends_does_not_stop_the_next_one(small, monkeypatch):
    monkeypatch.setattr(runner, "INPUT_SECONDS", 2)
    slow = "def double(x):\n    while x == 3: pass\n    return x * 2\n"
    result = small({"a/app.py": slow}, {"1.py": "from app import double\nprint(double(3))", "2.py": "print('next')"})
    assert result.inputs[0].names == ["a"] and result.inputs[0].different[0][0].timed_out
    assert "a: takes longer than 2s" in format_comparison(result)
    assert result.inputs[1].names == []


def test_shell_inputs_and_files_for_them_to_read(small):
    result = small(
        {"a/app.py": DOUBLE},
        {"cat.sh": 'cat "$(dirname "$0")/data.txt"; pwd; ls', "data.txt": "hello\n"},
    )
    assert [item.name for item in result.inputs] == ["cat.sh"]
    assert result.inputs[0].expected.output == "hello\nWORKSPACE\napp.py\n"
    assert result.different == []


def test_unusable_answers_are_listed_and_the_others_still_used(small):
    patch = "--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-no such line\n+x\n"
    result = small({"a/app.py": DOUBLE, "b.patch": patch, "c/sub/.keep": ""}, {"i.py": "print(1)"})
    assert result.passed == ["a"]
    assert list(result.unusable) == ["b.patch"] and "doesn't apply" in result.unusable["b.patch"]


def test_a_patch_is_applied_in_a_folder_inside_a_git_repo(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    patch = "diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-old\n+new\n"
    write(tmp_path, {"work/app.py": "old\n", "a.patch": patch})
    Answer(tmp_path / "a.patch").copy_to(tmp_path / "work")
    assert (tmp_path / "work/app.py").read_text() == "new\n"


def test_a_broken_reference_is_an_error(small):
    with pytest.raises(TaskError, match="doesn't pass the tests"):
        small({"a/app.py": DOUBLE}, {"i.py": "print(1)"}, solution="def double(x):\n    return 0\n")


def test_folders_without_answers_or_inputs(tmp_path):
    (tmp_path / "notes.txt").write_text("hello")
    with pytest.raises(TaskError, match="has no answers"):
        load_answers(tmp_path)
    with pytest.raises(TaskError, match="has no scripts"):
        load_inputs(tmp_path)
    with pytest.raises(TaskError, match="does not exist"):
        load_answers(tmp_path / "missing")
    assert main(["compare", str(EXAMPLE), "--answers", str(tmp_path), "--try", str(tmp_path)]) == 2


@pytest.mark.parametrize(
    "mine, theirs, text",
    [
        (Shown(0, "a\nb\n"), Shown(0, "a\nc\n"), "line 2: prints 'b'"),
        (Shown(0, "a\n"), Shown(0, "a\nb\n"), "line 2: prints nothing"),
        (Shown(0, "a"), Shown(0, "a\n"), "prints 'a'"),
        (Shown(0, "a\n"), Shown(0, "a"), "prints 'a\\n'"),
        (Shown(0, ""), Shown(1, ""), "exits with code 0"),
        (Shown(2, "", "long story\nbad value\n"), Shown(0, ""), "exits with code 2 ('bad value')"),
        (Shown(0, "\x1b[31mred\n"), Shown(0, "red\n"), "prints '\\x1b[31mred'"),
    ],
)
def test_differences_are_described_in_one_line(mine, theirs, text):
    assert mine.describe(theirs) == text


# Harbor

TASK = {
    "solve": "cp /solution/app.py /app/app.py",
    "test": "python3 -c 'from app import double; assert double(2) == 4'",
    "solution": {"app.py": DOUBLE},
}
THREE = {"three.py": "from app import double\nprint(double(3))", "where.sh": "pwd; echo problem >&2"}


def trial(root: Path, name: str, program: str, destination: str = "artifacts/app/app.py") -> None:
    saved = [{"source": "/app/app.py", "destination": destination, "type": "file", "status": "ok", "service": None}]
    write(root / name, {"artifacts/manifest.json": json.dumps(saved), "artifacts/app/app.py": program})


@needs_docker
@pytest.mark.parametrize("config", ["", 'artifacts = ["/app"]\n[verifier]\nenvironment_mode = "separate"'])
def test_harbor_answers(tmp_path, config):
    make_task(tmp_path / "task", config=config, **TASK)
    write(tmp_path / "inputs", THREE)
    square = "def double(x):\n    return x ** 2\n"
    write(tmp_path / "answers", {"files/app.py": square, "wrong/app.py": "def double(x):\n    return 0\n"})
    trial(tmp_path / "answers", "trial", square)
    trial(tmp_path / "answers", "right", DOUBLE)
    result = compare(
        load_task(str(tmp_path / "task")), load_answers(tmp_path / "answers"), load_inputs(tmp_path / "inputs")
    )
    assert (result.passed, result.failed, result.unusable) == (["files", "right", "trial"], ["wrong"], {})
    three, where = result.inputs
    assert [(shown.output, names) for shown, names in three.different] == [("9\n", ["files", "trial"])]
    assert (where.expected, where.different) == (Shown(0, "/app\n", "problem\n"), [])


def test_a_trial_can_only_use_its_own_files(tmp_path):
    (tmp_path / "secret").write_text("secret")
    trial(tmp_path, "trial", DOUBLE, destination="../secret")
    with pytest.raises(AnswerError, match="outside artifacts"):
        Answer(tmp_path / "trial").put_in(None, None)
    (tmp_path / "trial/artifacts/app/app.py").unlink()
    os.symlink(tmp_path / "secret", tmp_path / "trial/artifacts/app/app.py")
    trial_manifest = tmp_path / "trial/artifacts/manifest.json"
    trial_manifest.write_text(trial_manifest.read_text().replace("../secret", "artifacts/app/app.py"))
    with pytest.raises(AnswerError, match="outside artifacts"):
        Answer(tmp_path / "trial").put_in(None, None)


def test_a_trial_that_saved_nothing(tmp_path):
    write(tmp_path / "trial/artifacts", {"manifest.json": "[]"})
    with pytest.raises(AnswerError, match="saved none"):
        Answer(tmp_path / "trial").put_in(None, None)
