"""Harbor tasks with several containers: what their compose file may do, and running them."""

import json
import re
import subprocess
from pathlib import Path

import pytest
from test_harbor import BASELINE, EXAMPLE, IMAGE, MUTANTS, REFERENCE, checks, make_task, needs_docker

from taskvet import compose
from taskvet.checks import Status
from taskvet.cli import main
from taskvet.task import TaskError


def _plain(lines):
    """Details without the [id] used to mark a warning as checked."""
    return [re.sub(r"  \[[0-9a-f]{8}\]$", "", line) for line in lines]


ROOT = compose._READER_ROOT


def check(folder: Path, main: dict | None = None, **top) -> tuple[dict, dict]:
    """Check a project as Compose would print it."""
    services = {"main": {"image": IMAGE, **(main or {})}, **top.pop("services", {})}
    return compose.check({"name": "x", "services": services, **top}, folder)


# What a compose file may do


@pytest.mark.parametrize(
    "main",
    [
        {"volumes": [{"type": "bind", "source": "/", "target": "/host"}]},
        {"volumes": [{"type": "bind", "source": f"{ROOT}/app", "target": "/app"}]},
        {"volumes": [{"type": "npipe", "source": "x", "target": "/x"}]},
        {"volumes": [{"type": "volume", "source": "undeclared", "target": "/x"}]},
        {"volumes_from": ["container:other"]},
        {"use_api_socket": True},
        {"privileged": True},
        {"devices": [{"source": "/dev/sda", "target": "/dev/sda"}]},
        {"device_cgroup_rules": ["a *:* rwm"]},
        {"gpus": [{"count": -1}]},
        {"cap_add": ["SYS_ADMIN"]},
        {"cap_add": ["cap_sys_module"]},
        {"cap_add": ["ALL"]},
        {"security_opt": ["seccomp:unconfined"]},
        {"network_mode": "host"},
        {"network_mode": "container:other"},
        {"pid": "host"},
        {"ipc": "host"},
        {"uts": "host"},
        {"userns_mode": "host"},
        {"cgroup": "host"},
        {"cgroup_parent": "/x"},
        {"runtime": "other"},
        {"sysctls": {"kernel.domainname": "x"}},
        {"provider": {"type": "a-program-on-the-host"}},
        {"secrets": [{"source": "s"}]},
        {"configs": [{"source": "c"}]},
        {"post_start": [{"command": ["x"], "privileged": True}]},
        {"an_option_added_next_year": True},
        {"deploy": {"resources": {"reservations": {"devices": [{"capabilities": ["gpu"]}]}}}},
        {"networks": {"default": {"driver_opts": {"x": "y"}}}},
        {"build": {"context": "/etc"}},
        {"build": {"context": f"{ROOT}/../solution"}},
        {"build": {"context": f"{ROOT}-other"}},
        {"build": {"context": "https://example.com/repo.git"}},
        {"build": {"context": f"{ROOT}/link"}},
        {"build": {"context": ROOT, "dockerfile": "../tests/Dockerfile"}},
        {"build": {"context": ROOT, "dockerfile": "/etc/passwd"}},
        {"build": {"context": ROOT, "additional_contexts": {"home": "/root"}}},
        {"build": {"context": ROOT, "secrets": [{"source": "s"}]}},
        {"build": {"context": ROOT, "ssh": ["default"]}},
        {"build": {"context": ROOT, "network": "host"}},
        {"build": {"context": ROOT, "privileged": True}},
        {"build": {"context": ROOT, "entitlements": ["security.insecure"]}},
    ],
    ids=lambda main: json.dumps(main)[1:60],
)
def test_options_that_reach_the_host_are_refused(tmp_path, main):
    (tmp_path / "Dockerfile").touch()
    (tmp_path / "link").symlink_to("/etc")
    with pytest.raises(TaskError, match="away from your machine"):
        check(tmp_path, main)


@pytest.mark.parametrize(
    "top",
    [
        {"volumes": {"v": {"driver_opts": {"type": "none", "o": "bind", "device": "/"}}}},
        {"volumes": {"v": {"driver": "other"}}},
        {"volumes": {"v": {"external": True}}},
        {"networks": {"n": {"external": True}}},
        {"networks": {"n": {"driver": "host"}}},
        {"networks": {"n": {"driver_opts": {"x": "y"}}}},
        {"secrets": {"s": {"file": "/etc/passwd"}}},
        {"configs": {"c": {"file": "/etc/passwd"}}},
        {"models": {"m": {"model": "x"}}},
        {"services": {"db": {"image": "x", "privileged": True}}},
    ],
    ids=json.dumps,
)
def test_the_rest_of_the_file_is_checked_too(tmp_path, top):
    with pytest.raises(TaskError, match="away from your machine"):
        check(tmp_path, **top)


def test_ordinary_options_are_kept_and_names_and_ports_dropped(tmp_path):
    (tmp_path / "db").mkdir()
    (tmp_path / "db" / "Dockerfile").touch()
    db = {
        "build": {"context": f"{ROOT}/db", "args": {"V": "a$$b"}},
        "command": ["postgres"],
        "container_name": "fixed",
        "ports": [{"target": 5432, "published": "5432"}],
        "privileged": False,
        "cap_add": ["SYS_PTRACE"],
        "deploy": {"resources": {"limits": {"cpus": 64, "memory": "1073741824"}}, "placement": {}},
        "volumes": [{"type": "volume", "source": "data", "target": "/data", "volume": {}}],
    }
    project, builds = check(tmp_path, services={"db": db}, volumes={"data": {"name": "fixed"}})
    service = project["services"]["db"]
    assert service["command"] == ["postgres"] and service["cap_add"] == ["SYS_PTRACE"] and service["volumes"]
    assert not service.keys() & {"container_name", "ports", "privileged", "build", "deploy"}
    assert "name" not in project["volumes"]["data"]
    assert builds["db"] == compose.Build(tmp_path / "db", tmp_path / "db" / "Dockerfile", None, (("V", "a$b"),))

    env = {"PRICE": "$5"}
    done = compose.finish(project, {"db": "built"}, host_cpus=4, env=env, cpus=2, memory_mb=512)["services"]
    assert (done["db"]["image"], done["db"]["cpus"], done["db"]["mem_limit"]) == ("built", 4, "1073741824")
    assert (done["main"]["cpus"], done["main"]["mem_limit"]) == (2, "512m")
    assert done["main"]["environment"] == {"PRICE": "$$5"}  # Compose turns $$ back into $


def test_a_service_can_use_an_image_another_one_builds(tmp_path):
    (tmp_path / "Dockerfile").touch()
    services = {"api": {"image": "app", "build": {"context": ROOT}}, "worker": {"image": "app"}}
    project, _ = check(tmp_path, services=services)
    done = compose.finish(project, {"api": "built"}, host_cpus=4)["services"]
    assert done["api"]["image"] == done["worker"]["image"] == "built"
    assert done["main"]["image"] == IMAGE


# Reading it


def read(folder: Path, text: str, variables: dict | None = None) -> dict:
    folder.mkdir(exist_ok=True)
    (folder / "docker-compose.yaml").write_text(text)
    return compose.read(folder, IMAGE, variables or {})


@needs_docker
def test_host_variables_need_to_be_named(tmp_path, monkeypatch):
    monkeypatch.setenv("MY_KEY", "secret")
    text = "services: {main: {environment: ['A=${MY_KEY}', MY_OTHER, 'C=${C:-default}']}}"
    with pytest.raises(TaskError, match="--env MY_KEY --env MY_OTHER"):
        read(tmp_path, text)
    project = read(tmp_path, text, {"MY_KEY": "given", "MY_OTHER": "too"})
    assert project["services"]["main"]["environment"] == {"A": "given", "MY_OTHER": "too", "C": "default"}


@needs_docker
@pytest.mark.parametrize(
    "text",
    [
        "services: {main: {env_file: %s/secret.env}}",
        "services: {main: {env_file: ../secret.env}}",
        "services: {main: {env_file: link.env}}",
        "include: [{path: ok.yaml, env_file: %s/secret.env}]",
        "include: [%s/other.yaml]",
        "services: {main: {extends: {file: %s/other.yaml, service: other}}}",
    ],
)
def test_files_outside_the_environment_cannot_be_read(tmp_path, text):
    (tmp_path / "secret.env").write_text("TOKEN=secret")
    (tmp_path / "other.yaml").write_text("services: {other: {image: x, environment: {TOKEN: secret}}}")
    folder = tmp_path / "environment"
    folder.mkdir()
    (folder / "link.env").symlink_to(tmp_path / "secret.env")
    (folder / "ok.yaml").write_text("services: {extra: {image: x, environment: {TOKEN: '${TOKEN}'}}}")
    with pytest.raises(TaskError, match="not valid") as error:
        read(folder, text.replace("%s", str(tmp_path)))
    assert "TOKEN=" not in str(error.value)


@needs_docker
def test_env_files_in_the_environment_work(tmp_path):
    (tmp_path / "app.env").write_text("COLOUR=blue")
    project = read(tmp_path, "services: {main: {env_file: app.env}}")
    assert project["services"]["main"]["environment"] == {"COLOUR": "blue"}


# Running


STORE = """
import http.server
class Store(http.server.BaseHTTPRequestHandler):
    total = 0
    def do_GET(self):
        self.reply()
    def do_POST(self):
        Store.total += int(self.rfile.read(int(self.headers["Content-Length"])))
        self.reply()
    def reply(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(str(Store.total).encode())
http.server.HTTPServer(("", 8000), Store).serve_forever()
"""
COMPOSE = f"""
services:
  main:
    depends_on: {{store: {{condition: service_healthy}}}}
    environment: ["STORE=${{STORE_HOST:-store}}"]
    entrypoint: ["sh", "-c", "python -c \\"import os, socket; socket.gethostbyname(os.environ['STORE'])\\" && sleep infinity"]
  store:
    build: ./store
    container_name: store
    ports: ["8000:8000"]
    healthcheck:
      test: ["CMD", "python", "-c", "import urllib.request as u; u.urlopen('http://localhost:8000')"]
      interval: 1s
      retries: 30
"""
CLIENT = """import sys
import urllib.request

total = sum(int(n) for n in sys.argv[1:] if int(n) > 2)
urllib.request.urlopen("http://{host}:8000", str(total).encode())
"""
GET = "python -c \"import urllib.request as u; print(u.urlopen('http://%s:8000').read().decode())\""


def make_store_task(root: Path, test: str, config: str = "", host: str = "store") -> Path:
    """The solution adds up numbers and sends the total to another service, which only keeps it in memory.

    Like many apps, the main container doesn't start if it can't find the other service.
    """
    if host != "store":
        config += f'\n[environment.env]\nSTORE_HOST = "{host}"\n'
    return make_task(
        root,
        "python /solution/client.py 1 2 3 4",
        test,
        config,
        solution={"client.py": CLIENT.format(host=host)},
        app={
            "docker-compose.yaml": COMPOSE,
            "store/Dockerfile": f"FROM {IMAGE}\nCOPY store.py /\nCMD python /store.py\n",
            "store/store.py": STORE,
        },
    )


def on_docker() -> list[list[str]]:
    listings = (
        ["images", "-q", "taskvet-*"],
        ["ps", "-aq", "--filter", "label=taskvet"],
        ["network", "ls", "-q", "--filter", "label=taskvet"],
        ["volume", "ls", "-q", "--filter", "label=taskvet"],
    )
    # Sorted: Docker lists images made in the same second in no fixed order
    return [sorted(subprocess.run(["docker", *args], capture_output=True, text=True).stdout.split()) for args in listings]


@needs_docker
def test_every_run_gets_fresh_services_and_nothing_is_left(tmp_path):
    before = on_docker()
    # If a run could see the total of the one before, the second one would fail
    result = checks(make_store_task(tmp_path, f'[ "$({GET % "store"})" = 7 ]'), runs=2)
    assert result[REFERENCE].status is result[BASELINE].status is Status.PASS
    # The survivor skips the first number, 1, which doesn't count anyway
    assert result[MUTANTS].summary == "2 of 3 planted bugs caught"
    assert on_docker() == before


@needs_docker
def test_a_separate_verifier_gets_another_services_state(tmp_path):
    config = """
artifacts = [{ source = "/tmp/total", service = "store" }, "/tmp/main-running"]
[verifier]
environment_mode = "separate"
[[verifier.collect]]
command = "exit 1"
[[verifier.collect]]
service = "store"
command = "%s > /tmp/total; python -c \\"import socket; socket.gethostbyname('main')\\" || echo stopped >> /tmp/total"
"""
    config %= (GET % "localhost").replace('"', '\\"')
    make_store_task(tmp_path, r"""[ "$(cat /tmp/total)" = "$(printf '7\nstopped')" ]""", config)
    (tmp_path / "tests" / "Dockerfile").write_text(f"FROM {IMAGE}\nCOPY . /tests/\n")
    result = checks(tmp_path, mutants=3)
    assert result[REFERENCE].status is result[BASELINE].status is Status.PASS, result[REFERENCE]


@needs_docker
def test_offline_services_still_reach_each_other(tmp_path):
    offline = "! python -c \"import urllib.request as u; u.urlopen('http://1.1.1.1', timeout=3)\" 2> /dev/null"
    test = f'[ "$({GET % "localhost"})" = 7 ] && {offline}'
    make_store_task(tmp_path, test, '[verifier]\nnetwork_mode = "no-network"', host="localhost")
    assert checks(tmp_path, mutants=0)[REFERENCE].status is Status.PASS


@needs_docker
def test_services_that_do_not_start_and_refused_files_are_explained(tmp_path, capsys):
    before = on_docker()
    broken = make_store_task(tmp_path / "broken", "true")
    (broken / "environment" / "store" / "store.py").write_text("raise SystemExit('no database')")
    refused = make_store_task(tmp_path / "refused", "true")
    path = refused / "environment" / "docker-compose.yaml"
    path.write_text(COMPOSE + "    volumes: ['/:/host']\n")
    unknown = make_store_task(tmp_path / "unknown", "true", 'artifacts = [{ source = "/x", service = "nope" }]')
    assert main(["check", str(broken), str(refused), str(unknown), "--runs", "1"]) == 2
    errors = capsys.readouterr().err
    assert "didn't start" in errors and "no database" in errors
    assert "the bind mount of / in service store is not supported" in errors
    assert "task.toml uses nope" in errors
    assert on_docker() == before


@needs_docker
def test_example_with_a_database():
    result = checks(EXAMPLE.parent / "harbor-postgres")
    assert result[REFERENCE].status is result[BASELINE].status is Status.PASS
    assert "not caught: /app/bank/transfers.py:4: `>` -> `>=`" in _plain(result[MUTANTS].details)
