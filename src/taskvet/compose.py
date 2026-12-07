"""Environments with several containers, described by a docker-compose.yaml.

A compose file can do much more than start containers: mount any host folder, hand
over the Docker socket, read host files and variables, or run programs on the host.
So the file is never given to Docker Compose on the host as it is:

1. Compose reads it inside a throwaway container that has no network, and only a copy
   of the task's environment folder. ``include``, ``extends``, ``env_file`` and
   ``${NAME}`` can't reach anything else.
2. ``check`` rebuilds the result from the options known to be harmless, and refuses
   the rest.
3. Only that rebuilt version is started, as a new project for every run.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from . import docker
from .task import TaskError

FILE = "docker-compose.yaml"
MAIN = "main"  # the service the agent works in

_READER_IMAGE = "docker:29-cli"
_READER_ROOT = "/taskvet/environment"
_READER_FILE_LIMIT = 1_000_000  # bytes; larger files can't be part of the configuration
_UNSET = re.compile(r'The \\*"([^"\\]+)\\*" variable is not set')

# Options that only affect the container itself
_SERVICE_OPTIONS = {
    "cap_drop", "command", "depends_on", "dns", "dns_opt", "dns_search", "domainname", "entrypoint", "environment",
    "expose", "extra_hosts", "healthcheck", "hostname", "image", "init", "mem_limit", "mem_reservation",
    "memswap_limit", "pids_limit", "platform", "read_only", "restart", "shm_size", "stdin_open", "stop_grace_period",
    "stop_signal", "tmpfs", "tty", "ulimits", "user", "working_dir",
}  # fmt: skip
# Handled below, or safe to leave out: published ports and fixed names would only make runs collide
_SERVICE_HANDLED = {"build", "cap_add", "cpus", "deploy", "network_mode", "networks", "scale", "volumes"}
_SERVICE_IGNORED = {"attach", "container_name", "env_file", "labels", "logging", "ports", "profiles", "pull_policy"}
_BUILD_OPTIONS = {"args", "context", "dockerfile", "target"}
_BUILD_IGNORED = {"cache_from", "cache_to", "labels", "no_cache", "pull", "shm_size", "tags"}
# Docker's default capabilities, and a few that don't reach outside the container
_CAPABILITIES = {
    "AUDIT_WRITE", "CHOWN", "DAC_OVERRIDE", "FOWNER", "FSETID", "IPC_LOCK", "KILL", "MKNOD", "NET_BIND_SERVICE",
    "NET_RAW", "SETFCAP", "SETGID", "SETPCAP", "SETUID", "SYS_CHROOT", "SYS_NICE", "SYS_PTRACE",
}  # fmt: skip
_NETWORK_HOLDER = "taskvet-network"


@dataclass(frozen=True)
class Build:
    """How to build one service's image. All paths are inside the task's environment folder."""

    context: Path
    dockerfile: Path
    target: str | None = None
    args: tuple[tuple[str, str], ...] = ()


def read(folder: Path, image: str | None, variables: dict[str, str]) -> dict:
    """The compose file in ``folder`` as Compose understands it, merged over Harbor's defaults for ``main``."""
    main = {"image": _escape(image)} if image else {"build": {"context": _READER_ROOT}}
    base = {"services": {MAIN: {**main, "command": ["sh", "-c", "sleep infinity"]}}}
    variables = {**variables, "CONTEXT_DIR": _READER_ROOT, "MAIN_IMAGE_NAME": "taskvet-main"}  # as Harbor sets them
    with docker.Container(_READER_IMAGE, network=False) as reader:
        reader.put(docker.tar_folder(folder, max_size=_READER_FILE_LIMIT), _READER_ROOT)
        reader.write("/taskvet/base.json", json.dumps(base))

        def config(*options: str) -> tuple[dict, str]:
            result = reader.exec(
                "sh", "-c", 'exec "$@" > /taskvet/project.json', "sh",
                "env", "-i", "PATH=/usr/local/bin:/usr/bin:/bin", *(f"{k}={v}" for k, v in variables.items()),
                "docker", "compose", "--project-name", "taskvet", "--project-directory", _READER_ROOT,
                "--file", "/taskvet/base.json", "--file", f"{_READER_ROOT}/{FILE}",
                "config", "--format", "json", *options,
                timeout=60,
            )  # fmt: skip
            if result.exit_code != 0:
                raise TaskError(f"{folder / FILE} is not valid:\n{result.output.strip()[-1500:]}")
            return json.loads(reader.read("/taskvet/project.json") or b"{}"), result.output

        project, warnings = config()
        # Compose adds the default network to services without one. Undo that: asking for it is different, see below
        as_written, _ = config("--no-normalize", "--no-consistency")
        for name, service in project["services"].items():
            if not as_written["services"][name].get("networks"):
                service.pop("networks", None)

    missing = set(_UNSET.findall(warnings))
    for service in project.get("services", {}).values():
        values = [service.get("environment") or {}, (service.get("build") or {}).get("args") or {}]
        missing |= {name for group in values for name, value in group.items() if value is None}
    if missing:
        names = sorted(missing)
        raise TaskError(
            f"{folder / FILE} needs the environment variable{'s' if len(names) > 1 else ''} {', '.join(names)}: "
            f"set and pass {' '.join(f'--env {name}' for name in names)}"
        )
    if image:  # a ready-made image is used as it is
        project["services"][MAIN].pop("build", None)
    return project


def check(project: dict, folder: Path) -> tuple[dict, dict[str, Build]]:
    """A copy with only harmless options, and how to build the services that need it. Refuses anything else."""

    def refuse(what: str) -> TaskError:
        return TaskError(f"{folder / FILE}: {what} not supported, because taskvet keeps tasks away from your machine")

    def only(settings: dict | None, allowed: set[str], where: str) -> dict:
        """The allowed settings. Others may be there only if they are off or empty."""
        settings = settings or {}
        for key, value in settings.items():
            if key not in allowed and value and not key.startswith("x-"):
                raise refuse(f"`{key}` in {where} is")
        return {key: value for key, value in settings.items() if key in allowed}

    def inside(path: str, where: str) -> Path:
        path = posixpath.normpath(path)
        if PurePosixPath(path).is_relative_to(_READER_ROOT):
            found = folder / PurePosixPath(path).relative_to(_READER_ROOT)
            if found.resolve().is_relative_to(folder.resolve()):  # it could be a link
                return found
        raise refuse(f"a build in {where} that uses files outside {folder.name}/ is")

    only(project, {"name", "networks", "services", "volumes"}, "the file")
    networks = {}
    for name, settings in (project.get("networks") or {}).items():
        where = f"network {name}"
        settings = only(settings, {"driver", "enable_ipv6", "internal", "ipam", "labels", "name"}, where)
        if settings.get("driver") not in (None, "", "bridge"):
            raise refuse(f"the driver of {where} is")
        ipam = only(settings.get("ipam"), {"config"}, where)
        networks[name] = {k: settings[k] for k in ("enable_ipv6", "internal") if settings.get(k)}
        networks[name] |= {"labels": {"taskvet": ""}, **({"ipam": ipam} if ipam.get("config") else {})}

    volumes = {}
    for name, settings in (project.get("volumes") or {}).items():
        # driver_opts can turn a volume into a host folder
        settings = only(settings, {"driver", "labels", "name"}, f"volume {name}")
        if settings.get("driver") not in (None, "", "local"):
            raise refuse(f"the driver of volume {name} is")
        volumes[name] = {"labels": {"taskvet": ""}}

    services, builds = {}, {}
    for name, settings in project["services"].items():
        where = f"service {name}"
        settings = only(settings, _SERVICE_OPTIONS | _SERVICE_HANDLED | _SERVICE_IGNORED, where)
        service = {k: v for k, v in settings.items() if k in _SERVICE_OPTIONS and v is not None}
        service["labels"] = {"taskvet": ""}

        if capabilities := settings.get("cap_add"):
            for capability in capabilities:
                if capability.upper().removeprefix("CAP_") not in _CAPABILITIES:
                    raise refuse(f"the capability {capability} in {where} is")
            service["cap_add"] = capabilities

        mounts = []
        for mount in settings.get("volumes") or []:
            kind = mount.get("type")
            if kind not in ("volume", "tmpfs"):
                source = str(mount.get("source", "")).removeprefix(f"{_READER_ROOT}/")
                raise refuse(f"the {kind} mount of {source} in {where} is")
            if kind == "volume" and mount.get("source") and mount["source"] not in volumes:
                raise refuse(f"the volume {mount['source']} in {where} is")
            mounts.append(only(mount, {"read_only", "source", "target", "type", kind}, where))
        if mounts:
            service["volumes"] = mounts

        mode = settings.get("network_mode")
        if mode and mode not in ("none", "bridge") and not mode.startswith("service:"):
            raise refuse(f"network_mode: {mode} in {where} is")
        if mode:
            service["network_mode"] = mode
        elif settings.get("networks"):
            allowed = {"aliases", "gw_priority", "ipv4_address", "ipv6_address", "priority"}
            service["networks"] = {
                network: only(options, allowed, where) or None for network, options in settings["networks"].items()
            }

        # Limits can be given in two places; reservations only matter to a cluster
        deploy = only(settings.get("deploy"), {"replicas", "resources", "restart_policy"}, where)
        if any(count not in (None, 1) for count in (deploy.get("replicas"), settings.get("scale"))):
            raise TaskError(f"{folder / FILE}: more than one container for {where} is not supported yet")
        resources = only(deploy.get("resources"), {"limits", "reservations"}, where)
        only(resources.get("reservations"), {"cpus", "memory"}, where)
        limits = only(resources.get("limits"), {"cpus", "memory", "pids"}, where)
        for option, limit in (("cpus", "cpus"), ("mem_limit", "memory"), ("pids_limit", "pids")):
            if value := settings.get(option) or limits.get(limit):
                service[option] = value

        if settings.get("build"):
            build = only(settings["build"], _BUILD_OPTIONS | _BUILD_IGNORED, f"the build of {where}")
            dockerfile = posixpath.join(build["context"], build.get("dockerfile") or "Dockerfile")
            builds[name] = Build(
                context=inside(build["context"], where),
                dockerfile=inside(dockerfile, where),
                target=build.get("target"),
                args=tuple((k, _unescape(v)) for k, v in sorted((build.get("args") or {}).items())),
            )
            if not builds[name].dockerfile.is_file():
                raise TaskError(f"{folder / FILE}: {where} has no {builds[name].dockerfile.relative_to(folder)}")
        elif not service.get("image"):
            raise TaskError(f"{folder / FILE}: {where} has neither an image nor a build")
        services[name] = service
    return {"services": services, "networks": networks, "volumes": volumes}, builds


def finish(
    project: dict,
    images: dict[str, str],
    *,
    host_cpus: int,
    env: dict[str, str] | None = None,
    workdir: str | None = None,
    cpus: float | None = None,
    memory_mb: int | None = None,
) -> dict:
    """Use the built ``images`` (by service) and add the settings task.toml has for ``main``."""
    services = {name: dict(service) for name, service in project["services"].items()}
    by_name = {services[name]["image"]: tag for name, tag in images.items() if services[name].get("image")}
    for name, service in services.items():
        tag = images.get(name) or by_name.get(service["image"])  # a service can use an image another one builds
        if tag:
            service |= {"image": tag, "pull_policy": "never"}

    main = services[MAIN]
    main.setdefault("init", True)
    main["environment"] = {**main.get("environment", {}), **{k: _escape(v) for k, v in (env or {}).items()}}
    if workdir:
        main["working_dir"] = _escape(workdir)
    if cpus:
        main.setdefault("cpus", cpus)
    if memory_mb:
        main.setdefault("mem_limit", f"{memory_mb}m")
    for service in services.values():
        if "cpus" in service:
            service["cpus"] = min(float(service["cpus"]), host_cpus)
    return {**project, "services": services}


def with_network_switch(project: dict) -> dict:
    """Put the services in one network namespace that can be cut off from the internet, as Harbor does.

    They reach each other on localhost. Services whose author chose a network keep it.
    """
    services = {name: dict(service) for name, service in project["services"].items()}
    joined = {name for name, service in services.items() if not service.keys() & {"network_mode", "networks"}}
    while True:  # and the services that share the network of one of these
        more = {n for n, s in services.items() if s.get("network_mode", "").removeprefix("service:") in joined} - joined
        if not more:
            break
        joined |= more
    for name in joined:
        service = services[name]
        for option in ("expose", "hostname", "domainname"):  # these belong to the shared network now
            service.pop(option, None)
        service["network_mode"] = f"service:{_NETWORK_HOLDER}"
        started = {_NETWORK_HOLDER: {"condition": "service_started", "required": True}}
        service["depends_on"] = {**service.get("depends_on", {}), **started}
    main = services[MAIN]
    services[_NETWORK_HOLDER] = {
        "image": main["image"],
        "entrypoint": ["sh", "-c", "sleep infinity"],
        "init": True,
        "labels": {"taskvet": ""},
        "networks": {_NETWORK_HOLDER: None},
        **({"pull_policy": main["pull_policy"]} if "pull_policy" in main else {}),
    }
    offline = {"internal": True, "labels": {"taskvet": ""}}
    return {**project, "services": services, "networks": {**project["networks"], _NETWORK_HOLDER: offline}}


class Project(docker.Container):
    """A running compose project, used as the container of its ``main`` service."""

    def __init__(self, project: dict, *, online: bool, switch: bool, timeout: float):
        """``switch``: whether the network has to be turned on or off later. If not, it is on."""
        self.name = f"taskvet-{uuid.uuid4().hex[:12]}"
        self._config = json.dumps(with_network_switch(project) if switch else project).encode()
        self._holder = None
        self.online = not switch
        try:
            if switch and online:
                # Before the other services start, because they may need the internet to do so
                self._compose("up", "--detach", "--no-build", _NETWORK_HOLDER)
                self._find_holder()
                self.set_network(True)
            try:
                self._compose("up", "--detach", "--wait", "--no-build", "--no-recreate", timeout=timeout)
            except docker.DockerError as e:
                logs = self._compose("logs", "--no-color", "--tail", "15").decode(errors="replace").strip()
                raise docker.DockerError(f"the task's services didn't start. {e}\n{logs}".strip()) from None
            if switch:
                self._find_holder()
            self.id = self._id(MAIN)
        except BaseException:
            self.__exit__()
            raise

    def __exit__(self, *exc) -> None:
        self.removed = True
        try:
            self._compose("down", "--volumes", "--remove-orphans", "--timeout", "0")
        except docker.DockerError:
            pass  # as when removing a single container: nothing more to do about it

    def _compose(self, *args: str, timeout: float | None = None) -> bytes:
        # The file has no variables left to fill in. Still, leave Compose none that it could use.
        keep = ("PATH", "HOME", "XDG_RUNTIME_DIR", "SSH_AUTH_SOCK")
        env = {k: v for k, v in os.environ.items() if k in keep or k.startswith("DOCKER_")}
        command = ("compose", "--progress", "quiet", "--project-name", self.name, "--env-file", os.devnull, "--file", "-", *args)
        return docker.run(*command, stdin=self._config, timeout=timeout, env=env)

    def _id(self, service: str) -> str:
        return self._compose("ps", "--all", "--quiet", service).decode().strip()

    def _find_holder(self) -> None:
        self._holder = self._id(_NETWORK_HOLDER)

    def set_network(self, online: bool) -> None:
        if self._holder and online != self.online:
            docker.run("network", "connect" if online else "disconnect", "bridge", self._holder)
            self.online = online

    def service(self, name: str) -> docker.Container:
        """Another service's container. It ends with the project."""
        return docker.Container.running(self._id(name))

    def stop_main(self) -> None:
        subprocess.run(["docker", "stop", self.id], capture_output=True)


def _escape(text: str) -> str:
    return text.replace("$", "$$")


def _unescape(text) -> str:
    return str(text).replace("$$", "$")
