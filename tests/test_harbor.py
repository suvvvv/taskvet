"""Harbor tasks: loading them, and running them in Docker (skipped where Docker isn't running)."""

import io
import re
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

from taskvet.checks import Status, vet
from taskvet.cli import load_task, main
from taskvet.docker import sanitize
from taskvet.harbor import HarborTask, _ctrf, _reward
from taskvet.task import TaskError


def _plain(lines):
    """Details without the [id] used to mark a warning as checked."""
    return [re.sub(r"  \[[0-9a-f]{8}\]$", "", line) for line in lines]


EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "harbor-weak-boundary-test"
IMAGE = "python:3.12-slim"

HIDDEN = "Hidden tests are not in the starting repo"
REFERENCE = "Reference solution passes"
BASELINE = "Tests fail without the solution"
MUTANTS = "Tests catch small bugs in the solution"


def docker_runs() -> bool:
    return bool(shutil.which("docker")) and subprocess.run(["docker", "info"], capture_output=True).returncode == 0


needs_docker = pytest.mark.skipif(not docker_runs(), reason="Docker isn't running")


def make_task(root: Path, solve: str, test: str, config: str = "", solution: dict | None = None, app: dict | None = None):
    """A task that grades in the agent's container: ``test`` is a shell condition that decides the reward."""
    files = {
        "task.toml": config,
        "environment/Dockerfile": f"FROM {IMAGE}\nWORKDIR /app\nCOPY . /app/\n",
        "solution/solve.sh": f"#!/bin/bash\nset -e\n{solve}\n",
        "tests/test.sh": f"#!/bin/bash\nif {test}; then r=1; else r=0; fi\necho $r > /logs/verifier/reward.txt\n",
        **{f"solution/{name}": text for name, text in (solution or {}).items()},
        **{f"environment/{name}": text for name, text in (app or {}).items()},
    }
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return root


def checks(root: Path, runs: int = 1, mutants: int = 20) -> dict:
    return {c.name: c for c in vet(load_task(str(root)), runs=runs, mutants=mutants).checks}


# Loading


def test_both_formats_are_recognised():
    assert isinstance(load_task(str(EXAMPLE)), HarborTask)
    assert not isinstance(load_task(str(EXAMPLE.parent / "good")), HarborTask)


def test_multi_step_tasks_without_shared_tests_are_still_harbor_tasks(tmp_path):
    (tmp_path / "steps").mkdir()
    (tmp_path / "task.toml").write_text('[[steps]]\nname = "one"')
    with pytest.raises(TaskError, match="multi-step"):
        load_task(str(tmp_path))


@pytest.mark.parametrize(
    "config, message",
    [
        ('[[steps]]\nname = "one"', "multi-step"),
        ('[environment]\nos = "windows"', "Windows"),
        ("[environment]\ngpus = 1", "GPU"),
        ('[verifier]\nenvironment_mode = "shared"\n[verifier.environment]\ncpus = 1', "conflicts"),
    ],
)
def test_unsupported_and_invalid_tasks_say_why(tmp_path, config, message):
    with pytest.raises(TaskError, match=message):
        load_task(str(make_task(tmp_path, "true", "true", config)))


def test_other_services_need_a_compose_file(tmp_path):
    make_task(tmp_path, "true", "true", 'artifacts = [{ source = "/data", service = "db" }]')
    with pytest.raises(TaskError, match="uses the service db"):
        load_task(str(tmp_path))


def test_a_task_only_reads_host_variables_the_user_names(tmp_path, monkeypatch):
    monkeypatch.setenv("MY_KEY", "secret")
    root = str(make_task(tmp_path, "true", "true", '[verifier.env]\nKEY = "${MY_KEY}"\nOTHER = "${NOPE:-fallback}"'))
    with pytest.raises(TaskError, match="--env MY_KEY"):
        load_task(root)
    assert load_task(root, ("MY_KEY",)).verify_env == {"KEY": "secret", "OTHER": "fallback"}


def test_older_fields_are_understood(tmp_path):
    task = load_task(str(make_task(tmp_path, "true", "true", '[environment]\nallow_internet = false\nmemory = "2G"')))
    assert not task.solve_online and not task.verify_online
    assert task.agent.options["memory_mb"] == 2048


def test_reward_files():
    assert _reward(None, b"1\n") == (1.0, None)
    assert _reward(b'{"reward": 1, "speed": 0.2}', b"0") == (1.0, None)
    assert _reward(b'{"score": 0.5}', None) == (0.5, None)  # a single metric needs no name
    for bad in (_reward(None, None), _reward(None, b""), _reward(b'{"reward": "yes"}', None), _reward(b"{}", None)):
        assert bad[0] is None and bad[1]


def test_reward_metric_picks_one_of_several():
    scores = b'{"utility": 1, "attack_success": 0, "safe_pass": 1}'
    # Without --metric taskvet doesn't guess: taking the lowest here would fail a correct solution,
    # since attack_success is better low
    unnamed = _reward(scores, None)
    assert unnamed[0] is None
    assert "utility=1, attack_success=0, safe_pass=1" in unnamed[1] and "--metric NAME" in unnamed[1]
    assert _reward(scores, None, "safe_pass") == (1.0, None)
    assert _reward(scores, None, "all") == (0.0, None)  # every metric counts: the lowest decides
    assert _reward(b'{"a": 1, "b": 2}', None, "all") == (1.0, None)
    assert _reward(b'{"reward": 1, "speed": 0.2}', None, "all") == (0.2, None)
    assert _reward(b'{"all": 1, "b": 0}', None, "all") == (1.0, None)  # a metric named all is that metric
    assert _reward(b'{"reward": 1, "note": "ok"}', None) == (1.0, None)
    assert "note" in _reward(b'{"a": 1, "note": "ok"}', None)[1]
    assert _reward(b'{"reward": 0, "safe_pass": 1}', None, "safe_pass") == (1.0, None)
    missing = _reward(scores, None, "score")
    assert missing[0] is None and "no metric 'score'" in missing[1] and "safe_pass" in missing[1]
    assert _reward(None, b"1", "safe_pass") == (1.0, None)  # reward.txt has a single value


def test_metric_is_passed_to_harbor_tasks_only(tmp_path):
    assert load_task(str(make_task(tmp_path / "h", "true", "true")), metric="safe_pass").metric == "safe_pass"
    own = tmp_path / "own"
    own.mkdir()
    (own / "task.toml").write_text('test_command = "true"\n')
    with pytest.raises(TaskError, match="--metric is only for Harbor tasks"):
        load_task(str(own), metric="safe_pass")


def test_missing_or_odd_ctrf_reports_give_no_results():
    assert _ctrf(None) == _ctrf(b"not json") == _ctrf(b"[]") == {}


def test_artifacts_lose_links_that_point_outside():
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        for name, link in (("out/ok.txt", None), ("out/skip.tmp", None), ("out/answer", "/tests/expected.txt")):
            info = tarfile.TarInfo(name)
            info.mode = 0o4755
            if link:
                info.type, info.linkname = tarfile.SYMTYPE, link
            tar.addfile(info)
    with tarfile.open(fileobj=io.BytesIO(sanitize(buffer.getvalue(), ["*.tmp"]))) as tar:
        assert tar.getnames() == ["out/ok.txt"]
        assert not tar.getmember("out/ok.txt").mode & 0o4000


# Running


@needs_docker
def test_example_with_a_separate_verifier():
    result = checks(EXAMPLE, runs=2)
    assert {name for name, c in result.items() if c.status is not Status.PASS} == {MUTANTS}
    assert result[REFERENCE].summary == "3 tests pass with the reference solution"
    survivors = _plain([d for d in result[MUTANTS].details if d.startswith("not caught")])
    assert survivors == [
        "not caught: /app/shop/shipping.py:5: `>=` -> `>`, `100` -> `101`",
    ]


@needs_docker
def test_code_changed_by_a_command_is_mutated_after_solving(tmp_path):
    make_task(
        tmp_path,
        # Same size and modification time as before, which `docker diff` doesn't notice
        "touch -r calc.py /tmp/time && sed -i 's/a - b/a + b/' calc.py && touch -r /tmp/time calc.py",
        'python -c "from calc import add; assert add(2, 3) == 5"',
        app={"calc.py": "LIMIT = 10\n\ndef add(a, b):\n    return a - b\n"},
    )
    result = checks(tmp_path)[MUTANTS]
    assert (result.status, result.summary) == (Status.PASS, "2 of 2 planted bugs caught")


@needs_docker
@pytest.mark.parametrize(
    "solve, solution",
    [
        ("python /solution/make.py", {"make.py": "open('/app/out.txt', 'w').write(str(6 * 7))\n"}),
        ("cat > make.py << 'EOF'\nopen('/app/out.txt', 'w').write(str(6 * 7))\nEOF\npython make.py", {}),
    ],
    ids=["script-in-solution", "heredoc"],
)
def test_bugs_reach_output_that_solve_sh_makes(tmp_path, solve, solution):
    make_task(tmp_path, solve, '[ "$(cat out.txt)" = 42 ]', solution=solution)
    result = checks(tmp_path)[MUTANTS]
    assert "not caught" not in " ".join(result.details)
    assert result.status is Status.PASS


@needs_docker
def test_installed_packages_are_not_the_solution(tmp_path):
    make_task(
        tmp_path,
        "mkdir -p /root/.local/share/lib venv/lib/python3.12/site-packages\n"
        "printf 'x %s 1' = | tee /root/.local/share/lib/a.py venv/lib/python3.12/site-packages/b.py\n"
        "echo 'y = 2' > own.py",
        'python -c "from own import y; assert y == 2"',
    )
    assert checks(tmp_path)[MUTANTS].summary == "1 of 1 planted bugs caught"


@needs_docker
def test_code_that_only_passes_word_for_word_is_left_out(tmp_path):
    make_task(
        tmp_path,
        "cp /solution/a.py /app/a.py",
        "cmp -s a.py /solution/a.py && grep -q '# kept' a.py",
        solution={"a.py": "x = 1  # kept\n"},
    )
    result = checks(tmp_path)[MUTANTS]
    assert result.status is Status.SKIP
    assert "only reformatted" in result.details[0]


@needs_docker
def test_failing_solution_and_tests_that_pass_anyway(tmp_path):
    result = checks(make_task(tmp_path, "exit 3", "true"))
    assert result[REFERENCE].summary == "solve.sh exited with code 3"
    assert result[BASELINE].status is Status.FAIL


@needs_docker
def test_missing_reward_is_reported(tmp_path):
    make_task(tmp_path, "true", "true")
    (tmp_path / "tests" / "test.sh").write_text("#!/bin/bash\nexit 0\n")
    result = checks(tmp_path)
    assert (result[REFERENCE].status, result[REFERENCE].summary) == (Status.FAIL, "test.sh wrote no reward")
    assert result[BASELINE].status is Status.WARN


@needs_docker
def test_tests_copied_into_the_environment_are_caught(tmp_path):
    make_task(tmp_path, "true", "true", app={"check.sh": "placeholder"})
    shutil.copy(tmp_path / "tests" / "test.sh", tmp_path / "environment" / "check.sh")
    assert checks(tmp_path)[HIDDEN].status is Status.FAIL


@needs_docker
def test_each_phase_gets_the_network_it_asks_for(tmp_path):
    # An interface other than loopback means the container is connected
    make_task(
        tmp_path,
        "ls /sys/class/net | grep -q eth && touch /app/solved-online",
        "[ -e solved-online ] && ! ls /sys/class/net | grep -q eth",
        '[verifier]\nnetwork_mode = "no-network"',
    )
    assert checks(tmp_path)[REFERENCE].status is Status.PASS


@needs_docker
def test_nothing_is_left_behind_and_one_bad_task_does_not_stop_the_rest(tmp_path, capsys):
    def on_docker():  # containers and images that belong to taskvet
        listings = (["images", "-q", "taskvet-*"], ["ps", "-aq", "--filter", "label=taskvet"])
        # Sorted: Docker lists images made in the same second in no fixed order
        return [sorted(subprocess.run(["docker", *args], capture_output=True, text=True).stdout.split()) for args in listings]

    before = on_docker()
    good = make_task(tmp_path / "good", "touch done", "[ -e done ]")
    bad = make_task(tmp_path / "bad", "true", "true", '[[steps]]\nname = "one"')
    assert main(["check", str(bad), str(good), "--runs", "1"]) == 2
    captured = capsys.readouterr()
    assert "multi-step" in captured.err and "All checks passed" in captured.out
    assert on_docker() == before


@needs_docker
def test_health_check_waits_for_the_environment(tmp_path):
    config = "[environment.healthcheck]\ncommand = '%s'\ninterval_sec = 0.1\nretries = 2"
    # Fails the first time
    make_task(tmp_path / "good", "touch done", "[ -e done ]", config % "[ -e up ] || { touch up; exit 1; }")
    assert checks(tmp_path / "good")[REFERENCE].status is Status.PASS
    make_task(tmp_path / "bad", "true", "true", config % "echo not yet; exit 1")
    with pytest.raises(TaskError, match="health check failed(.|\n)*not yet"):
        checks(tmp_path / "bad")


def test_a_test_named_test_command_does_not_make_it_a_taskvet_task(tmp_path):
    from taskvet.cli import load_task

    root = tmp_path / "task"
    shutil.copytree(EXAMPLE, root)
    config = root / "task.toml"
    config.write_text(config.read_text() + '\n[metadata]\nfail_to_pass = ["tests/test_testing.py::test_command_returns_value"]\n')
    assert isinstance(load_task(str(root)), HarborTask)


SOLUTION_ONLY = "Tests need only what the agent can make"
_FIXED_ADD = {"calc.py": "def add(a, b):\n    return a + b\n", "expected.txt": "5\n"}
_CHECK_ADD = "[ \"$(python -c 'from calc import add; print(add(2, 3))')\" = \"$(cat _fixture/expected.txt)\" ]"


@needs_docker
def test_tests_that_need_files_only_the_solution_has(tmp_path):
    make_task(
        tmp_path,
        "cp /solution/calc.py /app/ && mkdir -p _fixture && cp /solution/expected.txt _fixture/",
        _CHECK_ADD,
        solution=_FIXED_ADD,
        app={"calc.py": "def add(a, b):\n    return a - b\n"},
    )
    result = checks(tmp_path, mutants=0)[SOLUTION_ONLY]
    assert (result.status, result.summary) == (Status.WARN, "the tests fail without 1 file(s) that only the solution has")
    assert result.details[0] == "only in the solution: /app/_fixture/expected.txt"


@needs_docker
@pytest.mark.parametrize(
    "test_prefix, instruction, summary",
    [
        ("", "Fix `add`. The expected output is in expected.txt.", "the solution brings no files the agent couldn't know about"),
        ("mkdir -p _fixture && cp /tests/expected.txt _fixture/ && ", "", "the solution brings no files the agent couldn't know about"),
    ],
    ids=["named-in-the-instruction", "brought-by-the-tests"],
)
def test_files_the_agent_is_told_about_or_the_tests_bring_are_fine(tmp_path, test_prefix, instruction, summary):
    make_task(
        tmp_path,
        "cp /solution/calc.py /app/ && mkdir -p _fixture && cp /solution/expected.txt _fixture/",
        test_prefix + _CHECK_ADD,
        solution=_FIXED_ADD,
        app={"calc.py": "def add(a, b):\n    return a - b\n"},
    )
    (tmp_path / "tests" / "expected.txt").write_text("5\n")
    if instruction:
        (tmp_path / "instruction.md").write_text(instruction + "\n")
    result = checks(tmp_path, mutants=0)[SOLUTION_ONLY]
    assert (result.status, result.summary) == (Status.PASS, summary)


@needs_docker
def test_files_in_a_folder_the_instruction_names_are_the_answer(tmp_path):
    make_task(
        tmp_path,
        "mkdir -p /app/site && cp /solution/index.html /app/site/",
        "grep -q hello /app/site/index.html",
        solution={"index.html": "<p>hello</p>\n"},
    )
    (tmp_path / "instruction.md").write_text("Build the page in `/app/site/`.\n")
    result = checks(tmp_path, mutants=0)[SOLUTION_ONLY]
    assert (result.status, result.summary) == (Status.PASS, "the solution brings no files the agent couldn't know about")


@needs_docker
def test_files_only_the_solution_has_that_the_tests_dont_need(tmp_path):
    make_task(
        tmp_path,
        "cp /solution/calc.py /solution/notes.txt /app/",
        "python -c 'from calc import add; assert add(2, 3) == 5'",
        solution={"calc.py": "def add(a, b):\n    return a + b\n", "notes.txt": "why the fix works\n"},
        app={"calc.py": "def add(a, b):\n    return a - b\n"},
    )
    result = checks(tmp_path, mutants=0)[SOLUTION_ONLY]
    assert (result.status, result.summary) == (Status.PASS, "the tests pass without the 1 file(s) only the solution has")
