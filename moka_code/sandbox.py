"""
Host-side sandbox launcher and JSONL client.

The container is the boundary: moka does no path confinement or command
parsing.  This module only

- parses a backend selection (``podman`` / ``docker`` / ``bubblewrap`` / ``none``),
- builds the runtime command line, and
- owns the worker process and its JSONL protocol (lazy start, timeout,
  restart, graceful stop).

The tool *transport* built on top of this lives in ``harness/tools.py``
(``SandboxTransport``), so this module imports no ``ui/`` and holds no policy.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional, Sequence


DEFAULT_IMAGE = "python:3.12-slim"

#: Wall-clock limit on a worker request that states no command timeout
#: (read/write/edit), and the slack added to a bash command's own ``timeout``
#: (the worker kills the command itself; this only catches a hung worker).
DEFAULT_REQUEST_TIMEOUT = 120.0
_BASH_SLACK = 10.0
#: Longest line read from a worker or build pipe. asyncio's default (64 KiB)
#: is far below one reply (a whole file, an image in base64, on one JSONL
#: line); past it the reader stalls with the pipe paused. A cap, not a buffer.
_PIPE_LIMIT = 256 * 1024 * 1024

CONTAINER_RUNTIMES = ("podman", "docker")
HOST_RUNTIMES = ("bubblewrap",)
#: Conventional build-file name per container runtime.
CONTAINERFILE_NAMES = {"podman": "Containerfile", "docker": "Dockerfile"}


class SandboxError(Exception):
    """Base error for the sandbox launcher/client."""


class SandboxTimeoutError(SandboxError):
    """The worker did not answer within the wall-clock timeout."""


class SandboxProcessError(SandboxError):
    """The worker process could not be started, wrote bad output, or died."""


@dataclass(frozen=True)
class ContainerSpec:
    """Where (and how) tools run for a project's active sandbox.

    ``runtime="none"`` means in-process.  ``network``/``run_args``
    come from the sandbox's file; ``dockerfile`` is remembered
    for the image-preflight step (moka never builds implicitly).
    """

    runtime: str
    image: Optional[str] = None
    network: bool = False
    run_args: tuple[str, ...] = ()
    #: In place of moka's own flags (``default_base_args``), when set: what the
    #: tools see and how they are kept in, the user's whole. moka still adds
    #: what it needs to work (the worker, the workspace, the network switch).
    #: An argument ``$NAME`` is the host's variable (empty when unset).
    base_args: Optional[tuple[str, ...]] = None
    dockerfile: Optional[str] = None
    #: Environment note sent to the model with the sandbox notice (never the
    #: system prompt: the sandbox can change mid-conversation and would then
    #: invalidate the provider's prompt cache).
    instructions: str = ""
    #: The sandbox's name (its file's): a shared container is labelled with it.
    name: str = ""

    @property
    def enabled(self) -> bool:
        """True when execution should leave the host (a real container/bwrap)."""
        return self.runtime != "none"


#: Where the worker is inside a sandbox: named for what it is, as the user's
#: own files sit beside it (``base_args`` may bind more under /opt).
WORKER_INSIDE = "/opt/moka_worker.py"


def worker_path() -> Path:
    """Absolute path to the installed ``worker.py`` (mounted read-only)."""
    return Path(__file__).with_name("worker.py")


_CONTAINER_BASE = (
    "-w", "/workspace",
    "--read-only",
    "--tmpfs", "/tmp",
    "--cap-drop=all",
    "--security-opt", "no-new-privileges",
)


def default_base_args(runtime: str) -> list[str]:
    """moka's own flags for a ``runtime`` sandbox, before the user's: what the
    tools see and how they are kept in (``base_args`` replaces them). Host
    variables are written ``$NAME`` (``base_args`` expands them)."""
    if runtime in CONTAINER_RUNTIMES:
        return list(_CONTAINER_BASE)
    if runtime == "bubblewrap":
        argv = [
            "--die-with-parent",
            "--unshare-pid",
            "--unshare-ipc",
            "--unshare-uts",
            "--unshare-cgroup-try",
            # Start from nothing: the host environment (API keys, venv paths) must
            # not leak in. /tmp is a tmpfs, so it doubles as the scratch HOME.
            "--clearenv",
            "--setenv", "HOME", "/tmp",
            "--setenv", "TMPDIR", "/tmp",
            "--setenv", "PATH", _BUBBLEWRAP_PATH,
        ]
        for name in _BUBBLEWRAP_PASSTHROUGH_ENV:
            argv += ["--setenv", name, f"${name}"]
        for path in ("/usr", "/lib", "/lib64", "/bin", "/etc"):
            if Path(path).exists():
                argv += ["--ro-bind", path, path]
        argv += ["--tmpfs", "/tmp", "--proc", "/proc", "--dev", "/dev"]
        return argv
    return []


def _expanded(args: tuple[str, ...]) -> list[str]:
    """``base_args`` as run: ``$NAME`` is the host's variable, empty when unset."""
    return [os.environ.get(arg[1:], "") if re.fullmatch(r"\$[A-Za-z_][A-Za-z0-9_]*", arg) else arg for arg in args]


def _container_argv(spec: ContainerSpec, workspace: str, worker: str,
                    interpreter: str, command: Optional[list[str]] = None,
                    tty: bool = True) -> list[str]:
    argv = [
        spec.runtime, "run",
        # Pipe stdio; never -t for the worker (a TTY corrupts framing). An
        # interactive ``command`` (``/terminal``) does get a TTY, unless ``tty``
        # is off (one command, its output piped: ``moka shell -- CMD``).
        "-it" if command and tty else "-i",
        "--rm",
        *(_expanded(spec.base_args) if spec.base_args is not None else _CONTAINER_BASE),
    ]
    if not spec.network:
        argv.append("--network=none")
    argv += [
        *spec.run_args,
        "-v", f"{workspace}:/workspace:Z",
        "-v", f"{worker}:{WORKER_INSIDE}:ro",
        spec.image or DEFAULT_IMAGE,
        *(command or [interpreter, WORKER_INSIDE]),
    ]
    return argv


_STANDARD_PREFIXES = ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc")

#: Host variables worth keeping inside bwrap; everything else (API keys,
#: HOME/PATH/VIRTUAL_ENV pointing at unbound paths) is dropped.
_BUBBLEWRAP_PASSTHROUGH_ENV = ("TERM", "LANG", "LC_ALL")
_BUBBLEWRAP_PATH = "/usr/local/bin:/usr/bin:/bin"


def _bubblewrap_interpreter() -> str:
    """A Python that exists inside the bwrap namespace.

    worker.py is stdlib-only, so the system ``python3`` (under the bound
    ``/usr``) is preferred over ``sys.executable``, which for a venv/pixi run
    lives outside the bound directories.
    """
    for candidate in ("/usr/bin/python3", "/usr/local/bin/python3", "/bin/python3"):
        if Path(candidate).exists():
            return candidate
    return sys.executable


def _without_unset(argv: list[str]) -> list[str]:
    """moka's defaults as run: a host variable passed on only when it is set
    (``--setenv NAME $NAME`` dropped otherwise), the others expanded."""
    out: list[str] = []
    at = 0
    while at < len(argv):
        if argv[at] == "--setenv" and at + 2 < len(argv) and argv[at + 2].startswith("$"):
            name = argv[at + 2][1:]
            if name in os.environ:
                out += ["--setenv", argv[at + 1], os.environ[name]]
            at += 3
            continue
        out.append(argv[at])
        at += 1
    return out


def _bubblewrap_argv(spec: ContainerSpec, workspace: str, worker: str,
                     interpreter: str, command: Optional[list[str]] = None) -> list[str]:
    argv = ["bwrap"]
    if spec.base_args is not None:
        argv += _expanded(spec.base_args)
    else:
        # moka's own (default_base_args), with the host's variables only when set.
        argv += _without_unset(default_base_args("bubblewrap"))
    if not spec.network:
        argv.append("--unshare-net")

    # If the interpreter lives outside the bound system dirs (a venv/pixi
    # python), bind its prefixes too so it can actually start.
    if not interpreter.startswith(_STANDARD_PREFIXES):
        for prefix in dict.fromkeys((sys.prefix, sys.base_prefix)):
            if prefix and not prefix.startswith(_STANDARD_PREFIXES) and Path(prefix).exists():
                argv += ["--ro-bind", prefix, prefix]
        if Path(interpreter).exists():
            argv += ["--ro-bind", interpreter, interpreter]

    argv += [
        # bwrap starts with an empty root; create the mountpoint for the worker.
        "--dir", "/opt",
        "--ro-bind", worker, WORKER_INSIDE,
        "--bind", workspace, "/workspace",
        "--chdir", "/workspace",
        # Last, so the user can override anything above.
        *spec.run_args,
        "--", *(command or [interpreter, WORKER_INSIDE]),
    ]
    return argv


def build_argv(
    spec: ContainerSpec,
    workspace: str | Path,
    worker: str | Path | None = None,
    *,
    interpreter: str | None = None,
    command: Optional[list[str]] = None,
    tty: bool = True,
) -> list[str]:
    """Build the runtime command line for ``spec``.

    ``none`` runs the worker directly on the host (no isolation); container
    runtimes mirror the image-injection model (the host's ``worker.py`` is
    mounted read-only).  The launcher only has to produce a stdio pipe.
    ``command`` replaces the worker with an interactive program (same mounts,
    network and limits), for ``/terminal``; with ``tty`` off, a container
    gives it no TTY (its output piped).
    """
    workspace = str(Path(workspace).resolve())
    worker = str(Path(worker).resolve()) if worker is not None else str(worker_path())

    if spec.runtime == "none":
        return list(command) if command else [interpreter or sys.executable, worker]

    if spec.runtime in CONTAINER_RUNTIMES:
        # ``python3`` is present on python:* images and on any base with the
        # distro python3 package; ``python`` is not guaranteed outside python:*.
        return _container_argv(
            spec, workspace, worker, interpreter or "python3", command, tty,
        )

    if spec.runtime == "bubblewrap":
        return _bubblewrap_argv(
            spec, workspace, worker, interpreter or _bubblewrap_interpreter(), command,
        )

    raise ValueError(f"Unknown container runtime: {spec.runtime!r}")


#: A container's interactive shell: bash when the image has it, else ``sh``.
CONTAINER_SHELL = ["/bin/sh", "-c", "command -v bash >/dev/null 2>&1 && exec bash || exec sh"]


def shell_argv(spec: ContainerSpec, workspace: str | Path) -> list[str]:
    """An interactive shell inside ``spec``'s sandbox, where the tools run.

    bash when the sandbox has it, else ``sh`` (minimal images).
    """
    if spec.runtime == "bubblewrap":
        shell = ["/bin/bash"] if Path("/bin/bash").exists() else ["/bin/sh"]
    else:
        shell = CONTAINER_SHELL
    return build_argv(spec, workspace, command=shell)


#: A shared container stops itself once nothing has used it for this long
#: (seconds; it checks as often).
SHARED_IDLE = 600
#: Touched while something runs in a shared container; its idle loop removes it.
_USED_MARK = "/tmp/.moka-used"
#: How often a program running in a shared container says so (seconds).
_HEARTBEAT = 60


def shared_container(spec: ContainerSpec, workspace: str | Path, *,
                     worker: str | Path | None = None) -> tuple[str, list[str]]:
    """``(name, start)`` of the container a sandbox's chats and terminals
    share in a project (podman, docker): ``start`` starts it, detached, with
    the sandbox's mounts, network, ports and limits; each worker and shell
    then runs in it (``exec_argv``). The name follows what it runs (the
    sandbox's flags, the project, the image as built, the worker's code): a
    sandbox file changed or its image rebuilt, a new container (the old one
    idles out once its chats are done with it). It stops itself (and is removed) once nothing has run
    in it for ``SHARED_IDLE`` seconds; nothing has to stop it.
    """
    import hashlib

    idle = (f"touch {_USED_MARK}; while sleep {SHARED_IDLE}; do "
            f"[ -e {_USED_MARK} ] || exit 0; rm -f {_USED_MARK}; done")
    worker = Path(worker).resolve() if worker is not None else worker_path()
    start = build_argv(spec, workspace, worker, command=["sh", "-c", idle], tty=False)
    digest = hashlib.sha256("\0".join(start).encode())
    try:
        digest.update(worker.read_bytes())       # moka updated: a new container
    except OSError:
        pass
    digest.update(_image_id(spec).encode())
    name = "moka-" + digest.hexdigest()[:16]
    # ``run -i`` → ``run -d --name``, labelled to be found (``shared_containers``).
    start[2:3] = ["-d", "--name", name, "--label", f"{LABEL_WORKSPACE}={Path(workspace).resolve()}",
                  "--label", f"{LABEL_SANDBOX}={spec.name}"]
    return name, start


#: The labels of a shared container: its project's folder, its sandbox's name.
LABEL_WORKSPACE = "moka.workspace"
LABEL_SANDBOX = "moka.sandbox"


def shared_containers(runtime: str, workspace: str | Path, sandbox: Optional[str] = None) -> list[dict]:
    """The shared containers of a project (of one sandbox, if named), the
    outdated ones too (a sandbox file changed, an image rebuilt): each
    ``{"name", "sandbox", "running", "started", "ports"}``, ``ports`` as
    ``"127.0.0.1:8100->8100/tcp"``. Empty when the runtime cannot say."""
    filters = ["--filter", f"label={LABEL_WORKSPACE}={Path(workspace).resolve()}"]
    if sandbox is not None:
        filters += ["--filter", f"label={LABEL_SANDBOX}={sandbox}"]
    try:
        listed = subprocess.run([runtime, "ps", "-a", "-q", *filters], stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=15)
        ids = listed.stdout.split() if listed.returncode == 0 else []
        if not ids:
            return []
        inspected = subprocess.run([runtime, "container", "inspect", *ids], stdin=subprocess.DEVNULL,
                                   capture_output=True, text=True, timeout=15)
        found = json.loads(inspected.stdout) if inspected.returncode == 0 else []
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return []
    out = []
    for one in found:
        labels = (one.get("Config") or {}).get("Labels") or {}
        ports = []
        for inside, bound in ((one.get("NetworkSettings") or {}).get("Ports") or {}).items():
            for host in bound or []:
                ports.append(f"{host.get('HostIp') or '0.0.0.0'}:{host.get('HostPort')}->{inside}")
        state = one.get("State") or {}
        out.append({"name": str(one.get("Name", "")).lstrip("/"), "sandbox": labels.get(LABEL_SANDBOX, ""),
                    "running": bool(state.get("Running")), "started": state.get("StartedAt", ""),
                    "ports": ports})
    return out


def stop_shared(runtime: str, names: Sequence[str]) -> None:
    """Stop shared containers (each removes itself): what runs in them ends,
    the workers' requests fail; the next one starts a container again."""
    if not names:
        return
    try:
        subprocess.run([runtime, "stop", "-t", "3", *names], stdin=subprocess.DEVNULL,
                       capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        pass


def in_sandbox(spec: ContainerSpec, workspace: str | Path, command: Optional[Sequence[str]] = None) -> list[str]:
    """``command`` (none: an interactive shell, with a TTY) where ``spec``'s
    tools run: in podman and docker, the shared container, started first
    (``SandboxProcessError`` when it cannot be); else a sandbox of its own."""
    if spec.runtime not in CONTAINER_RUNTIMES:
        return build_argv(spec, workspace, command=list(command), tty=False) if command else shell_argv(spec, workspace)
    name, start = shared_container(spec, workspace)
    start_shared(spec.runtime, name, start)
    return exec_argv(spec, name, list(command) if command else CONTAINER_SHELL, tty=not command)


def _image_id(spec: ContainerSpec) -> str:
    """The id of ``spec``'s image as the runtime has it ("" when it cannot say)."""
    try:
        done = subprocess.run([spec.runtime, "image", "inspect", "-f", "{{.Id}}", spec.image or DEFAULT_IMAGE],
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return done.stdout.strip() if done.returncode == 0 else ""


def exec_argv(spec: ContainerSpec, name: str, command: Sequence[str], *, tty: bool = False) -> list[str]:
    """``command`` run in the shared container ``name``, in /workspace; while
    it runs, it keeps the container from idling out."""
    alive = (f'p=$$; (while kill -0 "$p" 2>/dev/null; do touch {_USED_MARK}; sleep {_HEARTBEAT}; done) '
             '</dev/null >/dev/null 2>&1 & exec "$@"')
    return [spec.runtime, "exec", "-it" if tty else "-i", "-w", "/workspace", name,
            "sh", "-c", alive, "sh", *command]


def container_running(runtime: str, name: str) -> bool:
    """Whether the container ``name`` runs (podman, docker)."""
    try:
        done = subprocess.run([runtime, "container", "inspect", "-f", "{{.State.Running}}", name],
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return done.returncode == 0 and done.stdout.strip() == "true"


def start_shared(runtime: str, name: str, start: Sequence[str]) -> None:
    """Start the shared container ``name`` unless it runs; another moka may
    start it meanwhile, or one idling out still hold its name a moment
    (tried again). ``SandboxProcessError`` with the runtime's words when it
    cannot."""
    import time

    error = ""
    for attempt in range(3):
        if container_running(runtime, name):
            return
        try:
            done = subprocess.run(list(start), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.PIPE, text=True, timeout=120)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SandboxProcessError(f"the sandbox's container did not start: {exc}") from None
        if done.returncode == 0 or container_running(runtime, name):
            return
        error = done.stderr.strip()
        time.sleep(0.5 * (attempt + 1))
    raise SandboxProcessError(f"the sandbox's container did not start: {error or 'no reason given'}")


def runtime_available(spec: ContainerSpec) -> bool:
    """True if the runtime binary needed by ``spec`` is on PATH."""
    if spec.runtime == "none":
        return True
    binary = "bwrap" if spec.runtime == "bubblewrap" else spec.runtime
    return shutil.which(binary) is not None


def image_present(spec: ContainerSpec) -> bool:
    """True if ``spec``'s image already exists locally (or none is needed)."""
    if spec.runtime not in CONTAINER_RUNTIMES or not spec.image:
        return True
    try:
        proc = subprocess.run(
            [spec.runtime, "image", "inspect", spec.image],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def _timestamp(text) -> Optional[float]:
    """A runtime's RFC 3339 time (nanoseconds, ``Z``) in epoch seconds; ``None``
    when it does not read."""
    if not isinstance(text, str):
        return None
    # fromisoformat takes at most microseconds.
    text = re.sub(r"(\.\d{6})\d+", r"\1", text.strip().replace("Z", "+00:00"))
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def _inspect_images(runtime: str, refs: Sequence[str]) -> list[dict]:
    """``runtime image inspect`` of ``refs``, each ``{"id", "created", "size",
    "labels"}`` (``created`` in epoch seconds, ``size`` in bytes); those the
    runtime does not have are left out."""
    if not refs:
        return []
    try:
        proc = subprocess.run([runtime, "image", "inspect", *refs], stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=15)
        found = json.loads(proc.stdout) if proc.stdout.strip() else []
    except (OSError, subprocess.SubprocessError, ValueError):
        return []
    out = []
    for one in found if isinstance(found, list) else []:
        if not isinstance(one, dict):
            continue
        size = one.get("Size")
        labels = one.get("Labels") or (one.get("Config") or {}).get("Labels") or {}
        out.append({"id": str(one.get("Id", "")), "created": _timestamp(one.get("Created")),
                    "size": size if isinstance(size, int) else None,
                    "labels": labels if isinstance(labels, dict) else {}})
    return out


def image_info(spec: ContainerSpec) -> Optional[dict]:
    """``spec``'s image as the runtime has it: ``{"id", "created", "size"}``
    (``created`` in epoch seconds, ``size`` in bytes); ``None`` when it has no
    image (bubblewrap) or the runtime does not have it (not built, not pulled,
    runtime missing)."""
    if spec.runtime not in CONTAINER_RUNTIMES or not spec.image:
        return None
    found = _inspect_images(spec.runtime, [spec.image])
    if not found:
        return None
    return {key: found[0][key] for key in ("id", "created", "size")}


def image_created(spec: ContainerSpec) -> Optional[float]:
    """When ``spec``'s image was built (epoch seconds); ``None`` when it has no
    image to build or the runtime cannot say (not built yet, runtime missing)."""
    if not spec.dockerfile:
        return None
    info = image_info(spec)
    return info["created"] if info else None


def build_stale(spec: ContainerSpec, created: Optional[float] = None) -> Optional[bool]:
    """Whether ``spec``'s build file changed since its image was built (its
    ``created``, else asked): a build applies it. ``None`` when there is
    nothing to compare (no build file, no image yet)."""
    if spec.runtime not in CONTAINER_RUNTIMES or not spec.image or not spec.dockerfile:
        return None
    if created is None:
        created = image_created(spec)
    if created is None:
        return None
    try:
        return Path(spec.dockerfile).stat().st_mtime > created
    except OSError:
        return None


def build_command(spec: ContainerSpec, workspace: str | Path) -> Optional[list[str]]:
    """The explicit image-build command, or None when there is nothing to build.

    moka never builds implicitly; this just puts the command in one place so it
    can be shown to the user and run by ``/sandbox build``.
    """
    if spec.runtime not in CONTAINER_RUNTIMES or not spec.image or not spec.dockerfile:
        return None
    dockerfile = Path(spec.dockerfile)
    if not dockerfile.is_absolute():
        dockerfile = Path(workspace).resolve() / dockerfile
    # The context is the Containerfile's folder, not the workspace: the workspace
    # is mounted at run time, and a shared image must not depend on the project.
    # Labelled with the sandbox: its old images (untagged by a rebuild) are found by it (``old_images``).
    label = ["--label", f"{LABEL_SANDBOX}={spec.name}"] if spec.name else []
    return [spec.runtime, "build", "-t", spec.image, *label, "-f", str(dockerfile),
            str(dockerfile.parent)]


def old_images(runtime: str, sandbox: Optional[str] = None) -> list[dict]:
    """The images a rebuild left behind (untagged, labelled by ``build_command``)
    of ``sandbox``, else of every sandbox: each ``{"id", "sandbox", "created",
    "size"}``. Layers are shared: the sizes do not simply add up. Empty when the
    runtime cannot say."""
    label = f"label={LABEL_SANDBOX}" + (f"={sandbox}" if sandbox is not None else "")
    try:
        listed = subprocess.run([runtime, "images", "-q", "--no-trunc", "--filter", "dangling=true",
                                 "--filter", label], stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return []
    ids = list(dict.fromkeys(listed.stdout.split())) if listed.returncode == 0 else []
    return [{"id": one["id"], "sandbox": str(one["labels"].get(LABEL_SANDBOX, "")),
             "created": one["created"], "size": one["size"]}
            for one in _inspect_images(runtime, ids)]


def remove_images(runtime: str, ids: Sequence[str]) -> list[str]:
    """Removes the images ``ids`` (one a container still uses stays): those removed."""
    removed = []
    for one in ids:
        try:
            done = subprocess.run([runtime, "rmi", one], stdin=subprocess.DEVNULL,
                                  capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.SubprocessError):
            continue
        if done.returncode == 0:
            removed.append(one)
    return removed


async def run_build(
    command: Sequence[str],
    *,
    cwd: str | Path | None = None,
    on_output: Optional[Callable[[str], None]] = None,
) -> int:
    """Run an image build, streaming merged output; return its exit code."""
    proc = await asyncio.create_subprocess_exec(
        *command,
        cwd=str(cwd) if cwd is not None else None,
        stdin=asyncio.subprocess.DEVNULL,  # never moka's own input
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        limit=_PIPE_LIMIT,
    )
    assert proc.stdout is not None
    while True:
        line = await proc.stdout.readline()
        if not line:
            break
        if on_output is not None:
            on_output(line.decode("utf-8", errors="replace").rstrip("\n"))
    return await proc.wait()


def containerfile_name(runtime: str) -> str:
    """Conventional build-file name for ``runtime`` (Containerfile/Dockerfile)."""
    return CONTAINERFILE_NAMES.get(runtime, "Containerfile")


def containerfile_starter(name: str) -> str:
    """The build file ``/sandbox create`` writes next to a container sandbox
    (real directives, deps left as hints).

    The image must provide ``python3``: moka runs its stdlib-only ``worker.py``
    with it. The default base ships it; the other bases need the install line.
    """
    return f"""\
# Builds the image of sandbox {name}: /sandbox build {name} (moka never builds by itself).
# Edit it with /sandbox edit {name} image.
FROM {DEFAULT_IMAGE}
# Other bases: they lack python3 (moka runs its worker with it), so also
# uncomment the install below.
# FROM debian:stable-slim
# FROM ubuntu
# RUN apt-get update && apt-get install -y --no-install-recommends python3 \\
#     && rm -rf /var/lib/apt/lists/*

# Install the project's toolchain here, for example:
# RUN apt-get update && apt-get install -y --no-install-recommends git make
# RUN pip install --no-cache-dir -r requirements.txt

WORKDIR /workspace
"""


class SandboxProcess:
    """Owns one worker process and its JSONL request/response client.

    The process starts lazily on the first request and is reused for the
    session.  Because the worker is stateless, a dead process is simply
    respawned by the next request (no recovery protocol).
    """

    def __init__(
        self,
        command: Sequence[str],
        *,
        cwd: str | None = None,
        timeout: float = DEFAULT_REQUEST_TIMEOUT,
        on_stderr: Optional[Callable[[str], None]] = None,
        prepare: Optional[Callable[[], Optional[list[str]]]] = None,
    ):
        self.command = list(command)
        self.cwd = cwd
        #: Run (in a thread) before each start: the shared container started;
        #: the command to run in it (its name follows the image as built now).
        self.prepare = prepare
        self.timeout = timeout
        self.on_stderr = on_stderr
        self._proc: Optional[asyncio.subprocess.Process] = None
        self._stderr_task: Optional[asyncio.Task] = None
        # The running worker's reader (``_read_frames``) and its requests
        # waiting for a reply: id -> (future, on_output, background).
        self._reader_task: Optional[asyncio.Task] = None
        self._pending: dict[int, tuple] = {}
        self._start_lock: Optional[asyncio.Lock] = None
        self._next_id = 1
        self.start_count = 0
        self.last_stderr: list[str] = []

    @classmethod
    def from_spec(
        cls,
        spec: ContainerSpec,
        workspace: str | Path,
        *,
        worker: str | Path | None = None,
        interpreter: str | None = None,
        timeout: float | None = None,
        on_stderr: Optional[Callable[[str], None]] = None,
    ) -> "SandboxProcess":
        limit = timeout if timeout is not None else DEFAULT_REQUEST_TIMEOUT
        if spec.runtime in CONTAINER_RUNTIMES:
            # In the container the sandbox's chats and terminals share in this
            # project, started when none runs (``shared_container``).
            run = [interpreter or "python3", WORKER_INSIDE]

            def prepare() -> list[str]:
                name, start = shared_container(spec, workspace, worker=worker)
                start_shared(spec.runtime, name, start)
                return exec_argv(spec, name, run)

            name, _ = shared_container(spec, workspace, worker=worker)
            return cls(exec_argv(spec, name, run), timeout=limit, on_stderr=on_stderr, prepare=prepare)
        command = build_argv(spec, workspace, worker, interpreter=interpreter)
        # A direct/bwrap run needs the cwd.
        return cls(command, cwd=str(Path(workspace)), timeout=limit, on_stderr=on_stderr)

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    async def start(self) -> None:
        """Start the worker if it is not already running (once, when requests
        come together)."""
        if self._start_lock is None:
            self._start_lock = asyncio.Lock()
        async with self._start_lock:
            if not self.running:
                await self._spawn()

    async def _spawn(self) -> None:
        if self.prepare is not None:
            command = await asyncio.to_thread(self.prepare)
            if command:
                self.command = command
        self._proc = await asyncio.create_subprocess_exec(
            *self.command,
            cwd=self.cwd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=_PIPE_LIMIT,
        )
        self.start_count += 1
        self._stderr_task = asyncio.create_task(self._drain_stderr())
        self._pending = {}
        self._reader_task = asyncio.create_task(self._read_frames(self._proc, self._pending))

    async def _drain_stderr(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        while True:
            line = await proc.stderr.readline()
            if not line:
                break
            text = line.decode("utf-8", errors="replace").rstrip()
            self.last_stderr.append(text)
            if self.on_stderr is not None:
                self.on_stderr(text)

    async def request(
        self,
        tool: str,
        args: dict,
        on_output: Optional[Callable[[str, str], None]] = None,
    ) -> str:
        """Send one request and return its result (or raise ``SandboxError``).

        ``on_output(stream, chunk)`` receives interim frames (bash streaming).
        """
        await self.start()
        proc = self._proc
        pending = self._pending
        assert proc is not None and proc.stdin is not None and proc.stdout is not None

        request_id = self._next_id
        self._next_id += 1
        payload = json.dumps({"id": request_id, "tool": tool, "args": args}) + "\n"
        reply = asyncio.get_running_loop().create_future()
        pending[request_id] = (reply, on_output, bool(args.get("background")))

        try:
            proc.stdin.write(payload.encode("utf-8"))
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError) as e:
            pending.pop(request_id, None)
            await self.stop()
            raise SandboxProcessError(f"worker is not accepting requests: {e}")

        # A bash command carries its own limit (the model's or the role's, enforced
        # by the worker); the request limit only catches a worker that hangs.
        limit: Optional[float] = self.timeout
        if tool == "bash" and isinstance(args.get("timeout"), (int, float)):
            # 0 or less: no limit on the command, so none on the request either.
            limit = args["timeout"] + _BASH_SLACK if args["timeout"] > 0 else None
        try:
            return await asyncio.wait_for(reply, timeout=limit)
        except asyncio.TimeoutError:
            pending.pop(request_id, None)
            self._send_cancel(proc, request_id)
            if not pending:         # nothing else runs there: start afresh
                await self.stop()
            raise SandboxTimeoutError(f"worker timed out after {limit:g}s")
        except asyncio.CancelledError:
            # Stopped or killed by the user: the worker drops it too.
            pending.pop(request_id, None)
            self._send_cancel(proc, request_id)
            raise

    @staticmethod
    def _send_cancel(proc, request_id: int) -> None:
        try:
            if proc.returncode is None and proc.stdin is not None and not proc.stdin.is_closing():
                proc.stdin.write((json.dumps({"op": "cancel", "id": request_id}) + "\n").encode())
        except Exception:  # pragma: no cover - best effort
            pass

    def cancel_foreground(self) -> bool:
        """Kill the running non-background requests' commands (their replies
        still come, with the output so far); background ones go on."""
        proc = self._proc
        ids = [rid for rid, (_, _, background) in self._pending.items() if not background]
        if proc is None or not ids:
            return False
        for request_id in ids:
            self._send_cancel(proc, request_id)
        return True

    async def _drain_stderr_briefly(self, timeout: float = 0.3) -> None:
        """Give the stderr reader a moment to finish after the process exits."""
        task = self._stderr_task
        if task is None:
            return
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            pass

    async def _read_frames(self, proc, pending: dict) -> None:
        """Route one worker's frames to its waiting requests, by id (requests
        run concurrently). When the worker ends or misbehaves, every request
        still waiting fails with why."""
        error: Optional[SandboxError] = None
        try:
            while error is None:
                line = await proc.stdout.readline()
                if not line:
                    # Surface the runtime's own error instead of a bare EOF.
                    await self._drain_stderr_briefly()
                    detail = " | ".join(self.last_stderr[-3:]) or "no stderr"
                    error = SandboxProcessError(
                        f"worker exited before responding (exit={proc.returncode}): {detail}")
                    break
                text = line.decode("utf-8", errors="replace").rstrip("\r\n")
                if not text:
                    continue
                try:
                    frame = json.loads(text)
                except json.JSONDecodeError:
                    error = SandboxProcessError(f"unexpected output from worker: {text!r}")
                    break
                entry = pending.get(frame.get("id"))
                if entry is None:
                    continue    # a reply nobody waits for (cancelled, timed out)
                reply, on_output, _ = entry
                if "stream" in frame:
                    if on_output is not None:
                        on_output(frame.get("stream", ""), frame.get("data", ""))
                    continue
                pending.pop(frame.get("id"), None)
                if reply.done():
                    continue
                if frame.get("ok"):
                    reply.set_result(frame.get("result", ""))
                else:
                    reply.set_exception(SandboxError(frame.get("error", "unknown worker error")))
        except ValueError:      # a reply line over the pipe limit
            error = SandboxProcessError(
                f"worker reply over {_PIPE_LIMIT >> 20} MB (read less at a time)")
        except asyncio.CancelledError:
            error = SandboxProcessError("worker stopped")
        except Exception as e:  # pragma: no cover - defensive
            error = SandboxProcessError(str(e))
        for reply, _, _ in pending.values():
            if not reply.done():
                reply.set_exception(error)
        pending.clear()
        if self._proc is proc and proc.returncode is None:
            # The stream is unusable: the next request starts a fresh worker.
            self.kill()

    def kill(self) -> bool:
        """Synchronously kill the worker (used by the stop button).

        Because the worker is stateless, killing it is enough: the next
        request respawns a fresh one.  Returns True if a live process was
        killed.
        """
        proc = self._proc
        if proc is None or proc.returncode is not None:
            return False
        try:
            proc.kill()
        except ProcessLookupError:
            return False
        self._proc = None
        try:
            asyncio.get_event_loop().create_task(proc.wait())
        except RuntimeError:  # pragma: no cover - no running loop
            pass
        return True

    async def stop(self) -> None:
        """Gracefully stop the worker (shutdown op, then kill on timeout)."""
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        reader, self._reader_task = self._reader_task, None
        if reader is not None:
            # Its waiting requests fail; the leftover output is discarded below.
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)

        if proc.returncode is None:
            try:
                if proc.stdin is not None and not proc.stdin.is_closing():
                    proc.stdin.write(b'{"op": "shutdown"}\n')
                    await proc.stdin.drain()
                    proc.stdin.close()
            except Exception:
                pass
            # ``wait`` also waits for the pipes to close: a paused reader with
            # unread output (a reply cut off mid-line) would hold it for ever,
            # so the leftover output is drained, and every wait is bounded.
            drain = asyncio.create_task(_discard(proc.stdout))
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except asyncio.TimeoutError:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5)
                except asyncio.TimeoutError:
                    pass
            drain.cancel()

        if self._stderr_task is not None:
            self._stderr_task.cancel()
            self._stderr_task = None


async def _discard(stream: Optional[asyncio.StreamReader]) -> None:
    """Read ``stream`` to its end, dropping what it holds."""
    if stream is None:
        return
    try:
        while await stream.read(1 << 16):
            pass
    except Exception:
        pass


class SandboxTransport:
    """A :class:`~moka_code.harness.tools.ToolTransport` over a worker process.

    Structural (duck-typed) rather than subclassed, so ``sandbox.py`` does not
    import the tool layer.  Tool-level failures are returned as result strings
    to match in-process behaviour; transport failures (timeout, dead worker)
    propagate so the harness reports an error.
    """

    is_sandbox = True

    def __init__(self, process: SandboxProcess):
        self.process = process
        # The spec this transport runs; ``/terminal`` opens a shell in it.
        self.spec: Optional[ContainerSpec] = None

    @classmethod
    def from_spec(
        cls,
        spec: ContainerSpec,
        workspace: str | Path,
        *,
        worker: str | Path | None = None,
        interpreter: str | None = None,
        timeout: float | None = None,
        on_stderr: Optional[Callable[[str], None]] = None,
    ) -> "SandboxTransport":
        process = SandboxProcess.from_spec(
            spec,
            workspace,
            worker=worker,
            interpreter=interpreter,
            timeout=timeout,
            on_stderr=on_stderr,
        )
        transport = cls(process)
        transport.spec = spec
        return transport

    async def execute(self, name: str, args: dict, on_output=None) -> str:
        try:
            return await self.process.request(name, args, on_output=on_output)
        except (SandboxTimeoutError, SandboxProcessError):
            raise
        except SandboxError as e:
            return str(e)

    def cancel_active(self, name: str) -> bool:
        """Kill the turn's running command; background ones and the worker
        they run in go on."""
        if name != "bash":
            return False
        return self.process.cancel_foreground()

    def close(self) -> None:
        """Synchronously tear down the worker (used when swapping sandboxes)."""
        self.process.kill()

    async def stop(self) -> None:
        await self.process.stop()


__all__ = [
    "DEFAULT_IMAGE",
    "DEFAULT_REQUEST_TIMEOUT",
    "CONTAINER_RUNTIMES",
    "HOST_RUNTIMES",
    "CONTAINERFILE_NAMES",
    "SandboxError",
    "SandboxTimeoutError",
    "SandboxProcessError",
    "ContainerSpec",
    "worker_path",
    "build_argv",
    "runtime_available",
    "image_present",
    "image_info",
    "image_created",
    "build_stale",
    "build_command",
    "old_images",
    "remove_images",
    "run_build",
    "containerfile_name",
    "containerfile_starter",
    "SandboxProcess",
    "SandboxTransport",
    "shared_container",
    "shared_containers",
    "stop_shared",
    "in_sandbox",
    "CONTAINER_SHELL",
    "exec_argv",
    "start_shared",
    "container_running",
    "SHARED_IDLE",
]
