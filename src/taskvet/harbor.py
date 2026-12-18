"""Tasks in the Harbor format, which Terminal-Bench uses. They run in Docker.

    my-task/
        task.toml
        instruction.md
        environment/   Dockerfile for the container the agent works in
        solution/      solve.sh, which turns that container into a solved one
        tests/         test.sh, which writes a reward to /logs/verifier/

Every run starts from a fresh container, as in a Harbor trial: run solve.sh (for
the reference), then test.sh, either in the same container or in a separate
verifier container that only gets the task's artifacts.

An environment with a docker-compose.yaml has more containers, such as a database.
They are started fresh for every run too. See compose.py.

BenchFlow's task.md format (SkillsBench) is the same thing laid out differently: see taskmd.py.

A multi-step task lists ``[[steps]]`` in task.toml and has a folder for each in steps/,
with its own instruction.md, solution/, tests/ and, optionally, workdir/. Harbor runs
the steps one after another in the same container. taskvet checks each step as a task
of its own (see ``HarborTask.steps``) that starts where the earlier steps' reference
solutions left off (see ``HarborRunner.start_step``).
"""

from __future__ import annotations

import json
import math
import os
import re
import time
import tomllib
import uuid
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath

from . import compose, docker, taskmd
from .answers import Answer
from .mutate import Mutant, Source, read_instructions
from .named import FIND_MISSING, named_paths
from .runner import FAILED, PASSED, SKIPPED, USE, Input, RunResult, Shown, Variant, mutant_limit
from .task import TaskError
from .vary import is_test_file

_TEMPLATE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-(.*))?\}")
# Where installing packages, or Python itself, puts Python files: hidden folders such as ~/.local and .venv,
# lib/python3.x and system folders. They aren't the solution's own code.
_INSTALLED = re.compile(
    r"/(site-packages|dist-packages|node_modules|lib/python3[^/]*|pkg/mod|vendor|\.[^/]+)/|^/(usr|lib|proc|sys|tmp)/"
)
_CODE = (".py", ".go")  # the languages whose solutions can have parts left out
_OWN_FOLDERS = ("/solution", "/tests", "/oracle", "/verifier", "/logs")
_INPUTS = "/taskvet-inputs"
ALL_METRICS = "all"  # --metric all: every metric in reward.json must be 1 or more


@dataclass(frozen=True)
class Artifact:
    source: str
    exclude: tuple[str, ...] = ()
    service: str = compose.MAIN


@dataclass(frozen=True)
class Hook:
    """A command that saves a service's state to a file before the artifacts are collected."""

    command: str
    service: str
    timeout: float
    user: str | None


@dataclass(frozen=True)
class HealthCheck:
    """A command that must succeed before the environment is used. The defaults are Harbor's."""

    command: str
    interval_sec: float = 5.0
    timeout_sec: float = 30.0
    start_period_sec: float = 0.0
    start_interval_sec: float = 5.0
    retries: int = 3


@dataclass(frozen=True)
class Box:
    """One environment: the agent's or a separate verifier's."""

    image: str | None  # a ready-made image, or None to build from ``context``
    context: Path
    build_timeout: float
    options: dict  # keyword arguments for docker.Container
    online: bool
    health: HealthCheck | None
    variables: dict[str, str]  # what a docker-compose.yaml can use as ${NAME}

    @property
    def composed(self) -> bool:
        return (self.context / compose.FILE).is_file()


@dataclass(frozen=True)
class HarborTask:
    root: Path
    name: str
    timeout_seconds: float  # for test.sh
    solve_timeout: float | None
    agent: Box
    verifier: Box | None  # None: test.sh runs in the agent's container
    tests_in_image: bool
    artifacts: tuple[Artifact, ...]
    hooks: tuple[Hook, ...]
    solve_online: bool
    verify_online: bool
    solve_user: str | None
    verify_user: str | None
    solve_env: dict[str, str]
    verify_env: dict[str, str]
    notes: tuple[str, ...] = field(default=())
    metric: str | None = None  # the reward.json metric that decides a pass, if not the usual one
    solution_folder: str = "solution"  # oracle/ in BenchFlow's task.md format
    tests_folder: str = "tests"  # verifier/ in BenchFlow's task.md format
    instructions_file: str = "instruction.md"
    steps: tuple["HarborTask", ...] = ()  # a multi-step task's steps, in order, each checked as a task of its own
    step: str | None = None  # the name of the step this is, in one of those
    workdir: Path | None = None  # a step's workdir/, copied into the working directory when the step starts
    step_health: HealthCheck | None = None  # a step's own health check, after its setup
    shared_tests: Path | None = None  # the task's tests/, which go into /tests before a step's own tests

    @property
    def environment_dir(self) -> Path:
        return self.root / "environment"

    @property
    def solution_dir(self) -> Path:
        return self.root / self.solution_folder

    @property
    def tests_dir(self) -> Path:
        return self.root / self.tests_folder

    @property
    def test_folders(self) -> tuple[Path, ...]:
        """Where the tests come from, in the order they are copied into the container."""
        return (*([self.shared_tests] if self.shared_tests else []), self.tests_dir)

    def select(self, wanted: Sequence[str]) -> list["HarborTask"]:
        """The steps named in ``wanted`` (names or numbers from 1, alone or in comma lists), in order; all if none."""
        names = [step.step for step in self.steps]
        chosen = set()
        for word in (w.strip() for item in wanted for w in item.split(",")):
            if word in names:
                chosen.add(word)
            elif word.isdigit() and 1 <= int(word) <= len(names):
                chosen.add(names[int(word) - 1])
            elif word:
                raise TaskError(f"{self.root} has no step {word!r} (its steps: {', '.join(names)})")
        return [step for step in self.steps if step.step in chosen or not chosen]

    @property
    def solution_mount(self) -> str:
        """Where solve.sh's folder goes in the container."""
        return "/oracle" if self.solution_folder == "oracle" else "/solution"

    @property
    def tests_mount(self) -> str:
        """Where test.sh's folder goes in the container."""
        return "/verifier" if self.tests_folder == "verifier" else "/tests"

    @classmethod
    def load(cls, root: Path, allowed_env: tuple[str, ...] = (), metric: str | None = None) -> "HarborTask":
        solution_folder, tests_folder, instructions_file = "solution", "tests", "instruction.md"
        if taskmd.is_task_md(root):
            config_path = root / taskmd.FILE
            config = taskmd.config(root)
            instructions_file = taskmd.FILE
            solution_folder = "oracle" if (root / "oracle").is_dir() else "solution"
            tests_folder = "verifier" if (root / "verifier").is_dir() else "tests"
        else:
            config_path = root / "task.toml"
            try:
                config = tomllib.loads(config_path.read_text())
            except tomllib.TOMLDecodeError as e:
                raise TaskError(f"{config_path}: {e}") from e

        def unsupported(what: str) -> TaskError:
            return TaskError(f"{root}: {what} not supported yet")

        agent, verifier = config.get("agent", {}), config.get("verifier", {})
        environment = config.get("environment", {})
        own_environment = verifier.get("environment")
        steps = config.get("steps") or []
        if steps and taskmd.is_task_md(root):
            raise unsupported("multi-step tasks in task.md are")
        step_environments = [(s.get("verifier") or {}).get("environment") for s in steps if isinstance(s, dict)]
        for settings in (environment, own_environment, *step_environments):
            settings = settings or {}
            if str(settings.get("os", "linux")).lower() != "linux":
                raise unsupported("Windows tasks are")
            if settings.get("gpus") or settings.get("tpu"):
                raise unsupported("GPU and TPU tasks are")
        if not steps:
            for script in (f"{solution_folder}/solve.sh", f"{tests_folder}/test.sh"):
                if not (root / script).is_file():
                    raise TaskError(f"{root} has no {script}")

        def resolve(values: dict) -> dict[str, str]:
            return {key: _resolve(root, str(value), allowed_env) for key, value in values.items()}

        notes = []

        def online(*modes: str | None) -> bool:
            mode = next(m for m in modes if m is not None)
            if mode == "allowlist" and "the network allowlist" not in " ".join(notes):
                notes.append("the network allowlist is not enforced: containers get full network access")
            return mode != "no-network"

        def box(settings: dict, image: str | None, context: Path) -> Box:
            composed = (context / compose.FILE).is_file()
            if image is None and not composed and not (context / "Dockerfile").is_file():
                raise TaskError(f"{root}: no docker_image, and no Dockerfile in {context.relative_to(root).as_posix()}/")
            options = {
                "env": resolve(settings.get("env", {})),
                "workdir": settings.get("workdir"),
                "cpus": settings.get("cpus"),
                "memory_mb": settings.get("memory_mb") or _megabytes(settings.get("memory")),
            }
            try:
                health = HealthCheck(**settings["healthcheck"]) if settings.get("healthcheck") else None
            except TypeError:
                raise TaskError(f"{config_path}: the environment's healthcheck is not valid") from None
            named = {name: os.environ[name] for name in allowed_env if name in os.environ}
            return Box(
                image=image,
                context=context,
                build_timeout=settings.get("build_timeout_sec", 600),
                options=options,
                online=online(_network(settings)),
                health=health,
                variables={**named, **options["env"]},
            )

        agent_image = environment.get("docker_image")
        agent_box = box(environment, agent_image, root / "environment")
        base = "public" if agent_box.online else "no-network"

        mode = verifier.get("environment_mode") or ("shared" if own_environment is None else "separate")
        if mode == "shared" and own_environment is not None:
            raise TaskError(f'{config_path}: environment_mode = "shared" conflicts with [verifier.environment]')

        def verification(step_verifier: dict, step_tests: Path | None) -> tuple[Box | None, bool]:
            """The verifier's environment (None: the agent's) and whether the tests come in its image. A step's own
            settings come first, then the task's, as in Harbor."""
            step_environment = step_verifier.get("environment")
            step_mode = step_verifier.get("environment_mode") or ("separate" if step_environment is not None else None)
            if step_mode == "shared" and step_environment is not None:
                raise TaskError(f'{config_path}: environment_mode = "shared" conflicts with [steps.verifier.environment]')
            if (step_mode or mode) == "shared":
                return None, False
            settings = next(e for e in (step_environment, own_environment, environment) if e is not None)
            candidates = [(step_environment, step_tests)] if step_tests else []
            for own, folder in (*candidates, (own_environment, root / tests_folder)):
                image = (own or {}).get("docker_image")
                if image or any((folder / f).is_file() for f in ("Dockerfile", compose.FILE)):
                    return box(settings, image, folder), True
            return box(settings, agent_image, root / "environment"), False

        def artifacts_of(items: list) -> list[Artifact]:
            found = []
            for item in items:
                item = {"source": item} if isinstance(item, str) else item
                service = item.get("service") or compose.MAIN
                found.append(Artifact(item["source"].rstrip("/"), tuple(item.get("exclude", ())), service))
            return found

        def hooks_of(items: list) -> list[Hook]:
            return [
                Hook(h["command"], h.get("service") or compose.MAIN, float(h.get("timeout_sec", 60)), _text(h.get("user")))
                for h in items
            ]

        def checked(artifacts: list[Artifact], hooks: list[Hook]) -> tuple[tuple[Artifact, ...], tuple[Hook, ...]]:
            for item in (*artifacts, *hooks):
                if item.service != compose.MAIN and not agent_box.composed:
                    raise TaskError(f"{config_path} uses the service {item.service}, but there is no {compose.FILE}")
            return tuple(artifacts), tuple(hooks)

        verifier_box, tests_in_image = verification({}, None)
        artifacts, hooks = checked(
            [Artifact("/logs/artifacts"), *artifacts_of(config.get("artifacts", []))], hooks_of(verifier.get("collect", []))
        )
        verify_base = base if verifier_box is None else ("public" if verifier_box.online else "no-network")
        task = cls(
            root=root,
            name=config.get("task", {}).get("name") or root.name,
            timeout_seconds=float(verifier.get("timeout_sec", 600)),
            solve_timeout=config.get("solution", {}).get("timeout_sec") or agent.get("timeout_sec"),
            agent=agent_box,
            verifier=None if steps else verifier_box,
            tests_in_image=tests_in_image,
            artifacts=artifacts,
            hooks=hooks,
            solve_online=online(agent.get("network_mode"), base),
            verify_online=online(verifier.get("network_mode"), verify_base),
            solve_user=_text(agent.get("user")),
            verify_user=_text(verifier.get("user")),
            solve_env={"DEBIAN_FRONTEND": "noninteractive", **resolve(config.get("solution", {}).get("env", {}))},
            verify_env=resolve(verifier.get("env", {})),
            metric=metric,
            solution_folder=solution_folder,
            tests_folder=tests_folder,
            instructions_file=instructions_file,
        )
        if not steps:
            return replace(task, notes=tuple(notes))

        def step_task(settings: dict) -> HarborTask:
            if not isinstance(settings, dict) or not isinstance(settings.get("name"), str):
                raise TaskError(f"{config_path}: each [[steps]] needs a name")
            name = settings["name"]
            folder = root / "steps" / name
            if name in (".", "..") or "/" in name or "\\" in name or not (folder / "instruction.md").is_file():
                raise TaskError(f"{root}: step {name!r} needs steps/{name}/instruction.md")
            here = f"steps/{name}"
            own_solution = (folder / "solution").is_dir()
            solution = f"{here}/solution" if own_solution else "solution"
            if not (root / solution / "solve.sh").is_file():
                raise TaskError(f"{root} has no {here}/solution/solve.sh" + ("" if own_solution else " or solution/solve.sh"))
            own_tests = (folder / "tests").is_dir()
            tests = f"{here}/tests" if own_tests else "tests"
            if not (folder / "tests" / "test.sh").is_file() and not (root / "tests" / "test.sh").is_file():
                raise TaskError(f"{root} has no {here}/tests/test.sh or tests/test.sh")
            step_agent, step_verifier = settings.get("agent") or {}, settings.get("verifier") or {}
            own_box, own_in_image = verification(step_verifier, folder / "tests")
            step_artifacts, step_hooks = checked(
                [*artifacts, *artifacts_of(settings.get("artifacts", []))],
                [*hooks, *hooks_of(step_verifier.get("collect", []))],
            )
            step_verify_base = base if own_box is None else ("public" if own_box.online else "no-network")
            try:
                health = HealthCheck(**settings["healthcheck"]) if settings.get("healthcheck") else None
            except TypeError:
                raise TaskError(f"{config_path}: the healthcheck of step {name} is not valid") from None
            return replace(
                task,
                name=f"{task.name}, step {name}",
                # Harbor gives a step's verifier 600 seconds unless the step says otherwise: [verifier]'s own
                # timeout_sec doesn't carry over (StepConfig's verifier has its own default)
                timeout_seconds=float(step_verifier.get("timeout_sec", 600)),
                solve_timeout=step_agent.get("timeout_sec") or task.solve_timeout,
                verifier=own_box,
                tests_in_image=own_in_image,
                artifacts=step_artifacts,
                hooks=step_hooks,
                solve_online=online(step_agent.get("network_mode"), agent.get("network_mode"), base),
                verify_online=online(step_verifier.get("network_mode"), verifier.get("network_mode"), step_verify_base),
                solve_user=_text(step_agent.get("user", agent.get("user"))),
                verify_user=_text(step_verifier.get("user", verifier.get("user"))),
                verify_env={**task.verify_env, **resolve(step_verifier.get("env", {}))},
                solution_folder=solution,
                tests_folder=tests,
                instructions_file=f"{here}/instruction.md",
                step=name,
                workdir=folder / "workdir" if (folder / "workdir").is_dir() else None,
                step_health=health,
                shared_tests=root / "tests" if own_tests and (root / "tests").is_dir() else None,
            )

        step_tasks = tuple(step_task(settings) for settings in steps)
        names = [step.step for step in step_tasks]
        if len(set(names)) < len(names):
            raise TaskError(f"{config_path}: two steps have the same name")
        if agent_box.composed:
            notes.append("the environment has several containers, so each run of a step sets up the steps before it again")
        return replace(task, steps=step_tasks, notes=tuple(notes))


def _text(value) -> str | None:
    return None if value is None else str(value)


def _network(settings: dict) -> str:
    if "network_mode" in settings:
        return settings["network_mode"]
    return "no-network" if settings.get("allow_internet") is False else "public"  # the older field


def _megabytes(size: str | None) -> int | None:
    """The older ``memory = "2G"`` form."""
    if not size:
        return None
    units = {"G": 1024, "M": 1, "K": 1 / 1024}
    try:
        return int(float(size[:-1]) * units[size[-1].upper()])
    except (KeyError, ValueError):
        raise TaskError(f"invalid memory size {size!r}") from None


def _resolve(root: Path, value: str, allowed: tuple[str, ...]) -> str:
    """Fill in ``${NAME}``. A task can only read the host variables the user named with --env."""
    match = _TEMPLATE.fullmatch(value)
    if not match:
        return value
    name, default = match.groups()
    if name in allowed and name in os.environ:
        return os.environ[name]
    if default is not None:
        return default
    raise TaskError(f"{root} needs the environment variable {name}: set it and pass --env {name}")


class StepFailed(Exception):
    """A step can't start, because an earlier step's reference solution or this step's setup didn't work."""

    def __init__(self, step: str, summary: str, output: str = ""):
        super().__init__(summary)
        self.step, self.summary = step, summary
        self.details = ["  " + line for line in output.strip().splitlines()[-15:]]


class HarborRunner:
    """Runs a Harbor task. Builds its images on entry and removes them on exit.

    For a multi-step task, one runner for the whole task makes the state each step starts from
    (``start_step``), and a runner for each step, made with ``parent`` and ``start``, runs that step.
    """

    def __init__(
        self,
        task: HarborTask,
        parent: "HarborRunner | None" = None,
        start: str | None = None,
        earlier: Sequence[HarborTask] = (),
    ):
        """``start``: the image a step starts from. Without one, each run of a step sets up the ``earlier`` steps
        and then this one itself."""
        self.task = task
        self._images: dict[compose.Build, str] = parent._images if parent else {}  # shared with the parent
        self._projects: dict[int, dict] = parent._projects if parent else {}  # checked compose files, by the id of their Box
        self._built: list[compose.Build] = []  # the images this runner built, and removes
        self._start_image = start
        self.earlier = tuple(earlier)
        self._done: list[HarborTask] = []  # the steps start_step has set up
        self._last: str | None = None  # the image the last of them starts from
        self._committed: list[str] = []  # the ids of the images start_step made
        self._replay = task.agent.composed  # whether each run has to set up the earlier steps itself
        self.step_notes: dict[str, list[str]] = {}
        self._solve_seconds = 0.0
        self._sources: list[Source] = []
        self._test_files: dict[str, str] = {}
        self._missing: list[str] | None = None
        self._solution_only: list[str] | None = None
        self._running: list[docker.Container] = []
        self._stopped = False

    def __enter__(self) -> "HarborRunner":
        self._cpus = docker.cpu_count()
        needed = max(box.options["cpus"] or 1 for box in (self.task.agent, self.task.verifier) if box)
        self.capacity = min(4, max(1, int(self._cpus / needed)))  # runs at the same time
        try:
            for box in filter(None, (self.task.agent, self.task.verifier)):
                if box.composed and id(box) not in self._projects:
                    self._projects[id(box)] = self._prepare(box)
                elif box.image is None and not box.composed:
                    self._build(_dockerfile(box), box.build_timeout)
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *exc) -> None:
        # Newest first: an image that another one was made from would only lose its name
        for image in reversed(self._committed):
            docker.remove_image(image)
        self._committed, self._last = [], None
        for build in self._built:
            docker.remove_image(self._images.pop(build))
        self._built = []

    def _build(self, build: compose.Build, timeout: float) -> str:
        if build not in self._images:
            tag = f"taskvet-{uuid.uuid4().hex[:12]}"
            docker.build(build.context, tag, timeout, dockerfile=build.dockerfile, target=build.target, args=build.args)
            self._images[build] = tag
            self._built.append(build)
        return self._images[build]

    def _prepare(self, box: Box) -> dict:
        """Check the box's compose file and build its images."""
        project, builds = compose.check(compose.read(box.context, box.image, box.variables), box.context)
        if box is self.task.agent:
            for item in (*self.task.artifacts, *self.task.hooks):
                if item.service not in project["services"]:
                    raise TaskError(f"{self.task.root}: task.toml uses {item.service}, which is not in {compose.FILE}")
        images = {service: self._build(build, box.build_timeout) for service, build in builds.items()}
        return compose.finish(project, images, host_cpus=self._cpus, **box.options)

    def _start(self, box: Box, *phases: bool, image: str | None = None) -> docker.Container:
        """Start an environment, from ``image`` if given. ``phases``: whether it should be online in each phase
        that follows."""
        if box.composed:
            container = compose.Project(
                self._projects[id(box)],
                online=box.online,
                switch=not all((box.online, *phases)),
                timeout=box.build_timeout,
            )
        else:
            options = dict(box.options)
            if options["cpus"]:
                options["cpus"] = min(options["cpus"], self._cpus)
            image = image or box.image or self._images[_dockerfile(box)]
            container = docker.Container(image, network=any(phases), **options)
        self._running.append(container)
        try:
            if self._stopped:
                raise docker.DockerError("stopped")
            if box.health:
                _wait_until_healthy(container, box.health)
            container.must_exec("mkdir", "-p", "/logs/agent", "/logs/verifier", "/logs/artifacts")
            container.must_exec("chmod", "777", "/logs/agent", "/logs/verifier", "/logs/artifacts")
        except BaseException:
            container.__exit__()
            raise
        return container

    def _start_agent(self) -> docker.Container:
        """The agent's container, as the task (or step) starts."""
        task = self.task
        if not task.step or self._start_image:
            return self._start(task.agent, *_phases(task), image=self._start_image)
        steps = (*self.earlier, task)
        container = self._start(task.agent, *(p for step in steps for p in (step.agent.online, *_phases(step))))
        try:
            for step in self.earlier:
                self._setup_step(container, step)
                self._finish_step(container, step)
            self._setup_step(container, task)
        except StepFailed as e:
            container.__exit__()
            raise TaskError(f"{task.name}: setting up the steps before it again failed: {e.summary}") from None
        except BaseException:
            container.__exit__()
            raise
        return container

    def start_step(self, step: HarborTask) -> str | None:
        """Make the image ``step`` starts from, and return its tag. Steps must come in order.

        In Harbor, the steps of a task run one after another in the same container. Each starts with its setup:
        its workdir/ files are copied into the working directory and its workdir/setup.sh runs. So a step starts
        from the task's environment after, for each earlier step in order, that setup, its reference solution
        and, if its tests run in the agent's container, its tests; and then its own setup.

        None means there is no such image, and each run of the step has to set up the earlier steps itself: the
        environment has several containers, or an earlier step left a process running, which an image can't keep.
        Raises StepFailed if an earlier step's reference solution or this step's setup doesn't work.
        """
        earlier = self._done if self._replay else self._done[-1:]
        phases = [step.agent.online, *(p for done in earlier for p in (done.agent.online, *_phases(done)))]
        with self._start(self.task.agent, *phases, image=self._last) as container:
            running = _processes(container)
            for done in earlier:
                if self._replay:
                    self._setup_step(container, done)
                self._finish_step(container, done)
            self._setup_step(container, step)
            self._done.append(step)
            if not self._replay:
                left = _processes(container) - running
                if left:
                    self._replay = True
                    shown = next(iter(left))
                    shown = shown if len(shown) <= 60 else shown[:57] + "..."
                    self.step_notes.setdefault(step.step, []).append(
                        f"`{shown}` is still running after the steps before this one. An image can't keep it running, "
                        "so each run of this step and later ones sets up the steps before it again"
                    )
            self._last = None
            if self._replay:
                return None
            tag = f"taskvet-{uuid.uuid4().hex[:12]}"
            self._committed.append(container.commit(tag))
            self._last = tag
            return tag

    def steps_before(self, step: HarborTask) -> list[HarborTask]:
        """The steps start_step set up before this one."""
        return self._done[: next(i for i, done in enumerate(self._done) if done is step)]

    def _setup_step(self, container: docker.Container, step: HarborTask) -> None:
        """Harbor's start of a step: a fresh /logs/agent, the step's workdir/ files copied into the working
        directory, then its workdir/setup.sh (run with bash, as the agent's user) and its health check."""
        container.must_exec("sh", "-c", "rm -rf /logs/agent && mkdir -p /logs/agent && chmod 777 /logs/agent")
        if step.workdir:
            where = container.exec("pwd", timeout=60).output.strip() or "/"
            container.put(docker.tar_folder(step.workdir), where)
            if (step.workdir / "setup.sh").is_file():
                container.set_network(step.agent.online)
                limit = step.agent.build_timeout
                done = container.exec("bash", f"{where.rstrip('/')}/setup.sh", user=step.solve_user, timeout=limit)
                if done.exit_code != 0:
                    how = f"took longer than {limit:g}s" if done.timed_out else f"exited with code {done.exit_code}"
                    raise StepFailed(step.step, f"workdir/setup.sh of step {step.step} {how}", done.output)
        if step.step_health:
            try:
                _wait_until_healthy(container, step.step_health)
            except docker.DockerError as e:
                raise StepFailed(step.step, f"the health check of step {step.step} failed", str(e)) from None

    def _finish_step(self, container: docker.Container, step: HarborTask) -> None:
        """The rest of a step with the reference solution as the agent: solve.sh, then the step's tests if they run
        in the agent's container. Harbor then empties /tests and /logs/verifier before the next step."""
        seed = _seed(0)
        container.set_network(step.solve_online)
        solved = self._solve(container, seed, step=step)
        if solved.exit_code != 0:
            how = f"took longer than {step.solve_timeout:g}s" if solved.timed_out else f"exited with code {solved.exit_code}"
            raise StepFailed(step.step, f"solve.sh of step {step.step} {how}", solved.output)
        # An agent's container has no reference solution in it
        container.must_exec("rm", "-rf", step.solution_mount)
        if step.verifier is None:
            result = self._verify(container, Variant.REFERENCE, 0, seed, math.inf, step=step)
            reset = 'rm -rf "$1" /logs/verifier && mkdir -p "$1" /logs/verifier && chmod 777 /logs/verifier'
            container.must_exec("sh", "-c", reset, "sh", step.tests_mount)
            if not result.passed:
                graded = result.error or ("its tests time out" if result.timed_out else f"reward {result.reward:g}")
                raise StepFailed(
                    step.step, f"the reference solution of step {step.step} doesn't pass its tests ({graded})", result.output
                )

    def run(self, variant: Variant, run_index: int) -> RunResult:
        return self._trial(variant, run_index)

    def run_mutant(self, mutant: Mutant, reference: RunResult) -> RunResult:
        return self._trial(
            Variant.REFERENCE,
            0,
            mutant,
            solve_limit=mutant_limit(self._solve_seconds),
            verify_limit=mutant_limit(reference.duration),
        )

    def run_answer(self, answer: Answer) -> RunResult:
        return self._trial(Variant.BASELINE, 0, answer=answer)

    def run_without(self, paths: list[str], reference: RunResult) -> RunResult:
        """The reference solution, with these files deleted after solve.sh."""
        return self._trial(Variant.REFERENCE, 0, verify_limit=mutant_limit(reference.duration), remove=paths)

    @contextmanager
    def workplace(
        self,
        variant: Variant,
        answer: Answer | None,
        inputs: list[Input],
        run_index: int,
        with_tests: bool = False,
        mutant: Mutant | None = None,
    ) -> Iterator[Callable[[Input], Shown]]:
        """A fresh agent's container, solved (with ``mutant`` planted, if given) or with an answer in it,
        to use inputs on."""
        task, seed = self.task, _seed(run_index)
        with self._start_agent() as agent:
            agent.set_network(task.solve_online)
            if variant is Variant.REFERENCE:
                solved = self._solve(agent, seed, mutant)
                if solved.exit_code != 0:
                    raise TaskError(f"{task.name}: solve.sh failed:\n{solved.output.strip()[-1000:]}")
                if mutant and not mutant.file.origin:
                    agent.write(mutant.path, mutant.source)
            if answer:
                answer.put_in(agent, task.solve_user)
            if with_tests:
                agent.put(docker.tar_texts(self._test_files), "/")
            agent.put(docker.tar_folder(inputs[0].path.parent), _INPUTS)
            agent.must_exec("chmod", "-R", "a+rX", _INPUTS)

            def use(item: Input) -> Shown:
                if item.program is None:
                    agent.must_exec("chmod", "a+x", f"{_INPUTS}/{item.name}")
                command = item.command(f"{_INPUTS}/{item.name}")
                done = agent.exec(
                    "sh", "-c", USE, "sh", *command, user=task.solve_user, env=seed, timeout=item.seconds, split=True
                )
                return Shown(None, "") if done.timed_out else Shown(done.exit_code, done.output, done.errors)

            yield use

    def stop(self) -> None:
        """End the runs in progress in other threads, by removing their containers."""
        self._stopped = True
        for container in list(self._running):
            if not container.removed:
                container.__exit__()

    def _trial(
        self,
        variant: Variant,
        run_index: int,
        mutant: Mutant | None = None,
        solve_limit: float = math.inf,
        verify_limit: float = math.inf,
        answer: Answer | None = None,
        remove: list[str] | None = None,
    ) -> RunResult:
        task, seed = self.task, _seed(run_index)
        shared = task.verifier is None
        with self._start_agent() as agent:
            if variant is Variant.REFERENCE:
                agent.set_network(task.solve_online)
                limit = min(task.solve_timeout or math.inf, solve_limit)
                solved = self._solve(agent, seed, mutant, limit)
                if solved.exit_code != 0:
                    how = f"took longer than {limit:g}s" if solved.timed_out else f"exited with code {solved.exit_code}"
                    return RunResult(
                        variant, run_index, solved.exit_code, 0.0, False, solved.output, error=f"solve.sh {how}"
                    )
                if mutant and not mutant.file.origin:
                    agent.write(mutant.path, mutant.source)
                if mutant is None and not remove and not self._solve_seconds:
                    self._solve_seconds = solved.duration
                    with self._start_agent() as untouched:
                        self._sources = self._find_sources(agent, untouched)
                        self._missing = self._find_missing(agent, untouched)
                        self._solution_only = self._find_solution_only(agent, untouched)
                if remove:
                    agent.must_exec("rm", "-rf", "--", *remove)
            if answer:
                answer.put_in(agent, task.solve_user)
            look = variant is Variant.REFERENCE and mutant is None and not self._test_files
            if shared:
                before = agent.changed_files() if look else set()
                result = self._verify(agent, variant, run_index, seed, verify_limit)
                if look:
                    self._test_files = self._find_tests(agent, before)
                return result
            with self._start(task.verifier, task.verify_online) as verifier:
                self._hand_over(agent, verifier)
                result = self._verify(verifier, variant, run_index, seed, verify_limit)
                if look:
                    self._test_files = self._find_tests(verifier, set())
                return result

    def _solve(
        self,
        agent: docker.Container,
        seed: dict[str, str],
        mutant: Mutant | None = None,
        limit: float | None = None,
        step: HarborTask | None = None,
    ) -> docker.ExecResult:
        """Run solve.sh (of an earlier ``step``, if given), with the planted bug if that belongs in one of the
        files in solution/."""
        task = step or self.task
        replace = {mutant.file.origin: self._planted(mutant)} if mutant and mutant.file.origin else {}
        agent.put(docker.tar_folder(task.solution_dir, replace), task.solution_mount)
        agent.must_exec("chmod", "+x", f"{task.solution_mount}/solve.sh")
        limit = limit or task.solve_timeout
        return agent.exec(
            "bash", "-c", f"{task.solution_mount}/solve.sh",
            user=task.solve_user,
            env={**seed, **task.solve_env},
            timeout=None if limit == math.inf else limit,
        )

    def _hand_over(self, agent: docker.Container, verifier: docker.Container) -> None:
        """Copy the artifacts to the verifier, in Harbor's order.

        The agent's container comes first. It is stopped before the other services are
        asked for theirs, so nothing the agent left running can interfere.
        """
        items = (*self.task.hooks, *self.task.artifacts)
        others = list(dict.fromkeys(item.service for item in items if item.service != compose.MAIN))
        containers = {compose.MAIN: agent, **{name: agent.service(name) for name in others}}
        copied = set()
        for services in ([compose.MAIN], others):
            if services is others and others:
                agent.stop_main()
            for hook in self.task.hooks:
                if hook.service in services:  # if it fails, the artifact is missing and the tests notice
                    shell = "bash" if hook.service == compose.MAIN else "sh"
                    containers[hook.service].exec(shell, "-c", hook.command, user=hook.user, timeout=hook.timeout)
            for artifact in self.task.artifacts:
                if artifact.service in services and artifact.source not in copied:
                    data = containers[artifact.service].get(artifact.source)
                    if data is not None:
                        copied.add(artifact.source)
                        parent = str(PurePosixPath(artifact.source).parent)
                        verifier.put(docker.sanitize(data, list(artifact.exclude)), parent)

    def _verify(
        self,
        container: docker.Container,
        variant: Variant,
        run_index: int,
        seed: dict[str, str],
        limit: float,
        step: HarborTask | None = None,
    ) -> RunResult:
        task = step or self.task
        container.set_network(task.verify_online)
        container.must_exec("rm", "-f", "/logs/verifier/reward.txt", "/logs/verifier/reward.json")
        if not task.tests_in_image:
            for folder in task.test_folders:  # a step's own tests replace the task's files of the same name
                container.put(docker.tar_folder(folder), task.tests_mount)
        container.must_exec("chmod", "+x", f"{task.tests_mount}/test.sh")
        done = container.exec(
            "bash", "-c", f"{task.tests_mount}/test.sh",
            user=task.verify_user,
            env={**seed, **task.verify_env},
            timeout=min(task.timeout_seconds, limit),
        )
        result = RunResult(variant, run_index, done.exit_code, done.duration, done.timed_out, done.output)
        if done.timed_out:
            result.reward = 0.0
            return result
        result.reward, result.error = _reward(
            container.read("/logs/verifier/reward.json"), container.read("/logs/verifier/reward.txt"), task.metric
        )
        result.tests = _ctrf(container.read("/logs/verifier/ctrf.json"))
        return result

    def _find_missing(self, agent: docker.Container, untouched: docker.Container) -> list[str]:
        """The files the instruction names that are neither in the starting container nor made by solve.sh."""
        paths = named_paths(read_instructions(self.task.root, self.task.instructions_file))
        if not paths:
            return []
        before = untouched.exec("sh", "-c", FIND_MISSING, "sh", *paths, timeout=120)
        if before.timed_out or not before.output.split():
            return []
        after = agent.exec("sh", "-c", FIND_MISSING, "sh", *before.output.split(), timeout=120)
        return [] if after.timed_out else [path for path in paths if path in after.output.split()]

    def _find_solution_only(self, agent: docker.Container, untouched: docker.Container) -> list[str]:
        """Files solve.sh copied word for word from solution/ that the agent doesn't start with, the tests don't
        bring, and the instruction never mentions, such as test data that came with the fix.

        A file in a folder the instruction names, below the working directory, counts as mentioned: that is where
        the agent was told to make things (an app it must build, for example)."""
        def contents(folder: Path) -> dict[str, set[bytes]]:
            found: dict[str, set[bytes]] = {}
            for path in folder.rglob("*"):
                if path.is_file():
                    found.setdefault(path.name, set()).add(path.read_bytes())
            return found

        task = self.task
        solution, tests = contents(task.solution_dir), {}
        for folder in task.test_folders:
            for name, found in contents(folder).items():
                tests.setdefault(name, set()).update(found)
        instructions = read_instructions(task.root, task.instructions_file) or ""
        workdir = PurePosixPath(untouched.exec("pwd", timeout=60).output.strip() or "/")

        def mentioned(path: PurePosixPath) -> bool:
            if path.name in instructions:
                return True
            for folder in path.parents:
                if folder == workdir or not folder.is_relative_to(workdir) or len(folder.parts) <= 2:
                    break  # the working directory, or a top-level folder such as /app, says too little
                relative = folder.relative_to(workdir).as_posix()
                if str(folder) in instructions or re.search(rf"(?<![\w/.-]){re.escape(relative)}(?![\w-])", instructions):
                    return True
            return False

        found = []
        for path in sorted(agent.changed_files()):
            name = PurePosixPath(path).name
            if (
                name not in solution
                or mentioned(PurePosixPath(path))
                or path.endswith(_CODE)
                or any(PurePosixPath(path).is_relative_to(own) for own in _OWN_FOLDERS)
                or _INSTALLED.search(path)
            ):
                continue
            data = agent.read(path)
            if data is None or data not in solution[name] or data in tests.get(name, set()):
                continue
            if untouched.read(path) is None:
                found.append(path)
        return found

    def solution_only_files(self) -> list[str] | None:
        """Known after the first reference run; None if it didn't get that far."""
        return self._solution_only

    def named_files(self) -> tuple[list[str], list[str]] | None:
        """The files the instruction names, and those of them the agent can't find. Known after the first reference
        run; None if it didn't get that far."""
        if self._missing is None:
            return None
        return named_paths(read_instructions(self.task.root, self.task.instructions_file)), self._missing

    def _find_sources(self, agent: docker.Container, untouched: docker.Container) -> list[Source]:
        """The Python and Go code the solution is made of, and how to plant a bug in it.

        First choice: Python and Go files solve.sh added or changed. If such a file comes
        word for word from solution/, bugs are planted there, before solve.sh runs, so
        anything solve.sh makes with the code is affected too. Otherwise (a patch, for
        example) they are planted after solve.sh.

        If there are none, solve.sh probably runs a script to make the answer: use
        the scripts in solution/.
        """
        texts = {}
        for path in sorted(self.task.solution_dir.rglob("*")):
            if path.is_file():
                try:
                    texts[path.relative_to(self.task.solution_dir).as_posix()] = path.read_text()
                except UnicodeDecodeError:
                    pass

        sources = []
        changed = agent.changed_files()
        for pattern in ("*.py", "*.go"):
            changed |= {path for path, _ in agent.checksums(pattern) - untouched.checksums(pattern)}
        for path in sorted(p for p in changed if p.endswith(_CODE)):
            if any(PurePosixPath(path).is_relative_to(own) for own in _OWN_FOLDERS):
                continue
            if path.endswith("_test.go") or is_test_file(PurePosixPath(path)):
                continue  # tests the solution brings along are not part of the answer
            after = _decode(agent.read(path))
            if not after or not after.strip():
                continue
            origin = next((rel for rel, text in texts.items() if text.count(after.strip()) == 1), None)
            if origin is None and (_INSTALLED.search(path) or not self._graded(path)):
                continue
            before = _decode(untouched.read(path))
            if before != after:
                sources.append(Source(path, before, after, origin))
        if not sources:
            sources = [Source(f"{self.task.solution_folder}/{rel}", None, text, rel) for rel, text in texts.items() if rel.endswith(".py")]
        return sources

    def _find_tests(self, container: docker.Container, before: set[str]) -> dict[str, str]:
        """The Python files that test.sh brought with it, where it put them, such as tests it copied into the repo."""
        solution = {source.path for source in self._sources}
        found = {}
        for path in sorted(container.changed_files()):
            own = any(PurePosixPath(path).is_relative_to(folder) for folder in _OWN_FOLDERS)
            if path.endswith(".py") and not own and path not in solution and not _INSTALLED.search(path):
                text = _decode(container.read(path))
                if text and (path not in before or is_test_file(PurePosixPath(path))):
                    found[path] = text
        if not any(is_test_file(PurePosixPath(path)) for path in found):  # they are run where test.sh is
            for folder in self.task.test_folders:
                for path in sorted(folder.rglob("*.py")):
                    found[f"{self.task.tests_mount}/" + path.relative_to(folder).as_posix()] = path.read_text(errors="replace")
        return found

    def test_files(self) -> dict[str, str]:
        """The text of the Python files among the tests, by their path. Known after the first reference run."""
        return self._test_files

    def _graded(self, path: str) -> bool:
        """Whether the verifier sees this file of the agent's container."""
        if self.task.verifier is None or any(hook.service == compose.MAIN for hook in self.task.hooks):
            return True  # a hook can make an artifact out of any file
        return any(PurePosixPath(path).is_relative_to(a.source) for a in self.task.artifacts)

    def _planted(self, mutant: Mutant) -> str:
        text = (self.task.solution_dir / mutant.file.origin).read_text()
        return text.replace(mutant.file.after.strip(), mutant.source.strip())

    def sources(self) -> list[Source]:
        """Known after the first reference run."""
        return self._sources


def _phases(task: HarborTask) -> tuple[bool, ...]:
    """Whether the agent's container should be online while solving and, if the tests run in it, while testing."""
    return (task.solve_online, *([task.verify_online] if task.verifier is None else []))


# The command line of each process, except the shell that lists them
_PROCESSES = 'for p in /proc/[0-9]*; do [ "${p#/proc/}" = "$$" ] || { cat "$p/cmdline" 2>/dev/null; echo; }; done'


def _processes(container: docker.Container) -> Counter:
    listed = container.exec("sh", "-c", _PROCESSES, user="root", timeout=60).output
    return Counter(line.replace("\0", " ").strip() for line in listed.split("\n") if line.strip("\0 "))


def _seed(run_index: int) -> dict[str, str]:
    return {"PYTHONHASHSEED": str(run_index), "PYTHONDONTWRITEBYTECODE": "1"}


def _dockerfile(box: Box) -> compose.Build:
    return compose.Build(box.context, box.context / "Dockerfile")


def _wait_until_healthy(container: docker.Container, check: HealthCheck) -> None:
    start, failures = time.monotonic(), 0
    while True:
        starting = time.monotonic() - start < check.start_period_sec
        result = container.exec("bash", "-c", check.command, timeout=check.timeout_sec)
        if result.exit_code == 0:
            return
        failures += not starting
        if failures >= check.retries:
            raise docker.DockerError(f"the environment's health check failed: {check.command}\n{result.output.strip()}")
        time.sleep(check.start_interval_sec if starting else check.interval_sec)


def _decode(data: bytes | None) -> str | None:
    if data is None:
        return None
    try:
        return data.decode()
    except UnicodeDecodeError:
        return None


def _reward(
    json_file: bytes | None, text_file: bytes | None, metric: str | None = None
) -> tuple[float | None, str | None]:
    """The reward and, if there isn't a valid one, what's wrong.

    With several metrics, ``metric`` counts if it's given, then ``reward`` if there is one. Otherwise taskvet
    can't know which metric decides a pass (some, like an attack's success rate, are better low), so it asks
    for ``--metric`` rather than guess. ``--metric all`` makes every metric count: the lowest decides.
    """
    try:
        if json_file is not None:
            values = json.loads(json_file)
            if isinstance(values, dict) and metric is not None and (metric != ALL_METRICS or metric in values):
                if metric not in values:
                    return None, f"reward.json has no metric {metric!r} (it has: {', '.join(map(str, values)) or 'none'})"
                values = [values[metric]]
            elif isinstance(values, dict) and "reward" in values and metric is None:
                values = [values["reward"]]
            elif isinstance(values, dict) and len(values) > 1 and metric is None:
                found = ", ".join(f"{name}={value:g}" if _is_number(value) else str(name) for name, value in values.items())
                return None, (
                    f"reward.json has several metrics and no 'reward' ({found}): choose the one that decides a pass "
                    f"with --metric NAME, or --metric {ALL_METRICS} if every one must be 1"
                )
            elif isinstance(values, dict):
                values = list(values.values())
            else:
                values = [values]
        elif text_file is not None:
            values = [float(text_file)]
        else:
            return None, "test.sh wrote no reward"
        if values and all(_is_number(v) for v in values):
            return float(min(values)), None
    except ValueError:
        pass
    return None, "test.sh wrote an invalid reward"


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and math.isfinite(value)


def _ctrf(data: bytes | None) -> dict[str, str]:
    """Per-test results from a CTRF report, which Harbor's test template writes."""
    try:
        tests = json.loads(data or b"{}")["results"]["tests"]
        outcomes = {"passed": PASSED, "failed": FAILED}
        return {test["name"]: outcomes.get(test["status"], SKIPPED) for test in tests}
    except (ValueError, KeyError, TypeError):
        return {}
