"""moka without the TUI: ``moka list`` and ``moka prompt`` (plans/headless.md).

stdout carries only the chosen output; notices, warnings and errors go to
stderr. Exit codes: 0 ok, 1 the run failed (or nothing could be listed),
2 a setup error (an unknown name from any source: nothing was sent). A name
is never replaced by another: no one is there to see a warning, and a
fallback role may allow more than the one asked for.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import re
import signal
import sys
from typing import Optional

#: What the model is told when a tool set to ``ask`` comes up.
NO_APPROVER = "nobody can approve tool calls, moka runs headless (moka prompt)"


class SetupError(Exception):
    """Wrong or missing input, found before any request (exit 2)."""


class RunError(Exception):
    """Something failed at run time, e.g. a server is down (exit 1)."""


def _say(text: str) -> None:
    print(f"moka: {text}", file=sys.stderr, flush=True)


def _prepare(workspace: str) -> None:
    from moka_code import settings, startup

    for note in startup.prepare(workspace):
        _say(note)
    for error in settings.config.load_errors:
        _say(f"config: {error}")


# -- choices ---------------------------------------------------------------

def _model_ids(server: str) -> list[str]:
    from moka_code import settings

    return [m.get("id") for m in settings.config.models_by_server.get(server, [])]


def _failure(server: str) -> Optional[str]:
    """Why ``server`` could not be listed after a refresh (None: it answered)."""
    from moka_code import settings

    if server in settings.config.server_errors:
        return settings.config.server_errors[server]
    if server not in settings.config.models_by_server:
        return "no answer"
    return None


async def resolve_model(server: Optional[str], model: Optional[str]) -> tuple[str, str]:
    """The server and model to use: the flags, else the last ones used.

    ``model`` alone: the last server if it lists it, else the first reachable
    server that does (named on stderr). ``server`` alone: its last model."""
    from moka_code import settings
    from moka_code.harness.endpoint import refresh_catalog

    servers = settings.config.servers
    if server is None and model is not None:
        last = settings.config.active_server
        order = ([last] if last in servers else []) + [n for n in servers if n != last]
        if not order:
            raise SetupError("no server in servers.toml")
        await refresh_catalog(order)
        for name in order:
            if model in _model_ids(name):
                if name != last:
                    _say(f'model "{model}" is on server "{name}"')
                return name, model
        down = [n for n in order if _failure(n)]
        for name in down:
            _say(f'server "{name}": {_failure(name)}')
        if len(down) == len(order):
            raise RunError("no server could be reached")
        raise SetupError(f'unknown model "{model}" (from --model): no reachable server '
                         "lists it; see moka list models")

    source = "--server"
    if server is None:
        server, source = settings.config.active_server, "state.toml"
        if server is None:
            raise SetupError("no server chosen yet; pass --server NAME --model ID")
    if server not in servers:
        raise SetupError(f'unknown server "{server}" (from {source}); pass --server NAME')
    await refresh_catalog([server])
    if _failure(server):
        raise RunError(f'server "{server}": {_failure(server)}')
    model_source = "--model"
    if model is None:
        model, model_source = settings.config.get_model_for_server(server), "state.toml"
        if model is None:
            raise SetupError(f'no model chosen yet on server "{server}"; pass --model ID')
    if model not in _model_ids(server):
        raise SetupError(f'unknown model "{model}" on server "{server}" (from {model_source}); '
                         "pass --model ID")
    return server, model


def resolve_effort(server: str, model: str, effort: Optional[str]) -> Optional[str]:
    """``effort``, else the one saved for this server's model; checked against
    the levels the model states (None: the model's default)."""
    from moka_code import settings
    from moka_code.harness.endpoint import catalog_entry

    source = "--effort"
    if effort is None:
        effort, source = settings.config.get_effort(server, model), "state.toml"
        if effort is None:
            return None
    levels = catalog_entry(server, model).get("efforts") or []
    if effort not in levels:
        known = (f"levels: {', '.join(levels)}" if levels
                 else "the model states no effort levels")
        raise SetupError(f'unknown effort "{effort}" for {model} (from {source}); {known}')
    return effort


def resolve_role(name: Optional[str], loaded: Optional[str], load_path: Optional[str]):
    """``--role``, else the ``--load`` file's role, else the last role used,
    else ``agent``."""
    from moka_code import settings
    from moka_code.harness import roles

    if name is not None:
        source = "--role"
    elif loaded:
        name, source = loaded, load_path
    elif settings.config.last_role:
        name, source = settings.config.last_role, "state.toml"
    else:
        name, source = "agent", "the default"
    try:
        return roles.load_role(name)
    except KeyError:
        raise SetupError(f'unknown role "{name}" (from {source}); pass --role NAME') from None
    except (OSError, ValueError) as exc:
        raise SetupError(f'role "{name}" does not load: {exc}') from None


def resolve_sandbox(name: Optional[str], no_sandbox: bool, workspace: str, role):
    """``(name, entry)`` of the sandbox to run tools in: ``--sandbox``, else
    the project's active one; ``(None, None)``: on the host."""
    from moka_code import projects

    errors: list[str] = []
    project = projects.load_project(workspace, errors)
    source = "--sandbox"
    if no_sandbox:
        name = None
    elif name is None:
        # The file's choice, even one ``load_project`` dropped as undefined.
        name, source = projects._read_meta(workspace, []).get("active"), "project.toml"
    entry = project.sandboxes.get(name) if name else None
    if name and entry is None:
        why = next((e for e in errors if f"'{name}'" in e), None)
        raise SetupError(f'unknown sandbox "{name}" (from {source})'
                         + (f": {why}" if why else "") + "; pass --sandbox NAME or --no-sandbox")
    if entry is None and role.require_sandbox:
        raise SetupError(f'role "{role.name}" requires a sandbox; pass --sandbox NAME')
    return name, entry


# -- moka list ---------------------------------------------------------------

def run_list(args) -> int:
    workspace = os.getcwd()
    try:
        _prepare(workspace)
        return asyncio.run(_list(args, workspace))
    except KeyboardInterrupt:
        return 130
    except SetupError as exc:
        _say(str(exc))
        return 2
    except RunError as exc:
        _say(str(exc))
        return 1


async def _list(args, workspace: str) -> int:
    from moka_code import projects, settings
    from moka_code.harness import roles
    from moka_code.harness.endpoint import catalog_entry, refresh_catalog

    what = args.what
    if args.server is not None and what not in ("models", "efforts"):
        raise SetupError("--server applies to list models and list efforts")
    if args.model is not None and what != "efforts":
        raise SetupError("--model applies to list efforts")
    rows: list[dict] = []
    found = True

    if what == "servers":
        names = list(settings.config.servers)
        if args.json:
            await refresh_catalog(names)
        for name in names:
            row = {"name": name, "type": settings.config.servers[name].get("type"),
                   "default": name == settings.config.active_server}
            if args.json:
                row["error"] = _failure(name)
                row["reachable"] = row["error"] is None
            rows.append(row)
        found = bool(names)
        if not names:
            _say("no server in servers.toml")

    elif what == "models":
        if args.server is not None and args.server not in settings.config.servers:
            raise SetupError(f'unknown server "{args.server}" (from --server)')
        names = [args.server] if args.server else list(settings.config.servers)
        await refresh_catalog(names)
        answered = 0
        for name in names:
            if _failure(name):
                _say(f'server "{name}": {_failure(name)}')
                continue
            answered += 1
            if not _model_ids(name):
                _say(f'server "{name}" lists no models')
            chosen = settings.config.get_model_for_server(name)
            for model in settings.config.models_by_server.get(name, []):
                rows.append({"name": model.get("id"), "server": name,
                             "context_window": model.get("context_window"),
                             "images": model.get("images"),
                             "efforts": model.get("efforts") or [],
                             "default": (name == settings.config.active_server
                                         and model.get("id") == chosen)})
        found = answered > 0

    elif what == "efforts":
        server, model = await resolve_model(args.server, args.model)
        saved = settings.config.get_effort(server, model)
        for level in catalog_entry(server, model).get("efforts") or []:
            rows.append({"name": level, "default": level == saved})

    elif what == "roles":
        names = roles.list_roles()
        default = settings.config.last_role if settings.config.last_role in names else "agent"
        for name in names:
            try:
                role = roles.load_role(name)
            except (KeyError, OSError, ValueError) as exc:
                _say(f'role "{name}" does not load: {exc}')
                continue
            rows.append({"name": name, "description": role.description,
                         "scope": roles.role_scope(name),
                         "tools": dict(role.tools), "mcps": dict(role.mcps),
                         "require_sandbox": role.require_sandbox,
                         "default": name == default})
        found = bool(rows)
        if not rows:
            _say("no role file loads")

    else:   # sandboxes
        from moka_code.sandbox import build_stale, image_info

        errors: list[str] = []
        project = projects.load_project(workspace, errors)
        for error in errors:
            _say(error)
        for name, entry in sorted(project.sandboxes.items()):
            row = {"name": name, "scope": entry.scope, "type": entry.type,
                   "description": entry.description, "image": entry.image,
                   "default": name == project.active}
            if args.json:
                # One look at the image: there or not, its size, when it was built, and
                # whether its build file changed since (a build applies it).
                spec = entry.to_spec()
                info = image_info(spec) if entry.image else None
                row["image_present"] = info is not None if entry.image else None
                row["image_size"] = info["size"] if info else None
                row["image_created"] = info["created"] if info else None
                row["build_stale"] = build_stale(spec, info["created"]) if info else None
            rows.append(row)

    if args.json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
    else:
        for row in rows:
            print(row["name"])
    return 0 if found else 1


# -- moka check --------------------------------------------------------------

_FILE_PREFIX = re.compile(r"^((?:[\w.-]+/)*[\w.-]+\.toml): ")
_SANDBOX_PREFIX = re.compile(r"^(global|local) sandbox '([^']+)': ")
_SECTION = re.compile(r"^\[([^\]]+)\]")


def config_problems(workspace: str) -> list[dict]:
    """Every config problem as ``{"file", "section", "message"}``: ``file``
    relative to the config folder (absolute outside it), None when no file
    is to blame; ``section`` the table it is about (``servers.<name>``, its
    ``[...]`` that starts the message), None when none."""
    from moka_code import projects, settings
    from moka_code.harness import roles
    from moka_code.harness.endpoint import env_ref

    root = settings.get_config_dir()

    def relative(path) -> str:
        try:
            return path.relative_to(root).as_posix()
        except ValueError:
            return str(path)

    meta = projects.project_file(workspace)
    meta_prefix = f"{meta.parent.name}/{meta.name}: "

    def problem(error: str) -> dict:
        if error.startswith(meta_prefix):
            return {"file": relative(meta), "message": error[len(meta_prefix):]}
        if match := _SANDBOX_PREFIX.match(error):
            path = projects.scope_dir(match[1], workspace) / f"{match[2]}.toml"
            return {"file": relative(path), "message": error[match.end():]}
        if match := _FILE_PREFIX.match(error):
            return {"file": match[1], "message": error[match.end():]}
        return {"file": None, "message": error}

    errors = (settings.config.load_errors + roles.validate_roles()
              + projects.validate_sandboxes(workspace))
    problems = [problem(error) for error in errors]
    for name, table in settings.config.servers.items():
        key_env = env_ref(table.get("api_key"))
        if key_env and not os.getenv(key_env):
            problems.append({"file": settings.CONFIG_FILES["servers"],
                             "message": f"[servers.{name}].api_key: ${key_env} is not set"})
    for found in problems:
        section = _SECTION.match(found["message"])
        found["section"] = section[1] if section else None
    return problems


def run_check(args) -> int:
    from moka_code import startup

    workspace = os.getcwd()
    try:
        notes = startup.prepare(workspace)
        problems = config_problems(workspace)
    except KeyboardInterrupt:
        return 130
    except OSError as exc:
        _say(str(exc))
        return 2
    if args.json:
        print(json.dumps({"ok": not problems, "notes": notes, "problems": problems}))
    else:
        for note in notes:
            _say(note)
        for p in problems:
            print(f"{p['file']}: {p['message']}" if p["file"] else p["message"])
    return 1 if problems else 0


def run_replay(args) -> int:
    """``moka replay FILE``: the conversation file's events, one JSON object
    a line, as ``moka serve`` sends them live (``replay.history_events``),
    then its context estimate. Nothing is loaded or written: no config, no
    image cache. Exit 2: not a conversation file; 3: no such file."""
    from moka_code.harness import events, replay, sessions

    try:
        _, history = sessions.read(args.file)
    except FileNotFoundError:
        _say(f"{args.file}: no such file")
        return 3
    except (OSError, ValueError) as exc:
        _say(f"{args.file}: {exc}")
        return 2
    for event in replay.history_events(history):
        sys.stdout.write(json.dumps(events.to_json(event), ensure_ascii=False, default=str) + "\n")
    sys.stdout.flush()
    return 0


def schema() -> dict:
    """What moka's config takes, and its defaults, for a program that edits
    it (``moka schema``): the server types, the built-in tools in order, a
    role's defaults, ``context.toml``'s keys with their defaults, the
    sandbox types, a sandbox name's pattern and its default image, the
    image types a message takes."""
    from moka_code import projects, sandbox, settings
    from moka_code.harness import images, roles, tools
    from moka_code.harness.providers import REGISTRY

    role = roles.Role(name="", description="", prompt="")
    return {
        "servers": [{"type": cls.type, "label": getattr(cls, "label", cls.type),
                     "fixed_url": getattr(cls, "fixed_url", None),
                     "default_url": getattr(cls, "default_url", None)}
                    for cls in REGISTRY.values()],
        "tools": tools.registered_tool_names(),
        "role": {"preserve_thinking": role.preserve_thinking, "tool_timeout": role.tool_timeout,
                 "instruction_files": list(role.instruction_files)},
        "context": {key: default for key, (_, _, default) in settings._CONTEXT_SPEC.items()},
        "sandbox": {"types": list(projects.SANDBOX_TYPES), "name": projects._NAME_RE.pattern,
                    "image": sandbox.DEFAULT_IMAGE},
        "images": list(images.MIME_TYPES),
    }


def run_schema(args) -> int:
    print(json.dumps(schema(), indent=2 if args.pretty else None))
    return 0


def run_project(args) -> int:
    """``moka project``: this project's key and folder in moka's config, made
    with ``--create`` (``project.toml`` holding its path; an existing one is
    left as it is), and its active sandbox, set by ``--sandbox NAME`` or
    cleared by ``--no-sandbox`` (the folder made if needed)."""
    from moka_code import projects

    workspace = os.getcwd()
    folder = projects.project_dir(workspace)
    try:
        if args.sandbox is not None:
            errors: list[str] = []
            if args.sandbox not in projects.load_project(workspace, errors).sandboxes:
                why = next((e for e in errors if f"'{args.sandbox}'" in e), None)
                raise SetupError(f'unknown sandbox "{args.sandbox}"' + (f": {why}" if why else ""))
            projects.set_active(workspace, args.sandbox)
        elif args.no_sandbox:
            projects.set_active(workspace, None)
        elif args.create:
            projects.ensure_project(workspace)
    except (OSError, SetupError) as exc:
        _say(str(exc))
        return 2
    active = projects._read_meta(workspace, []).get("active")
    info = {"key": projects.project_key(workspace), "folder": str(folder),
            "path": str(Path(workspace).resolve()), "exists": folder.is_dir(),
            "sandbox": active if isinstance(active, str) else None}
    if args.json:
        print(json.dumps(info))
    else:
        print(info["folder"])
    return 0


def run_sandbox(args) -> int:
    """``moka sandbox status|start|stop|restart [NAME]``: this project's shared
    containers (``sandbox.shared_container``), seen and driven."""
    from moka_code import projects
    from moka_code.harness.harness import _sandbox_problem
    from moka_code.sandbox import (CONTAINER_RUNTIMES, SandboxProcessError, shared_container,
                                   shared_containers, start_shared, stop_shared)

    workspace = os.getcwd()
    try:
        _prepare(workspace)
        errors: list[str] = []
        project = projects.load_project(workspace, errors)
        if args.name is not None and args.name not in project.sandboxes:
            why = next((e for e in errors if f"'{args.name}'" in e), None)
            raise SetupError(f'unknown sandbox "{args.name}"' + (f": {why}" if why else ""))
        if args.action not in ("status", "prune") and args.name is None:
            raise SetupError(f"moka sandbox {args.action}: name the sandbox")
        if args.dry_run and args.action != "prune":
            raise SetupError("--dry-run applies to moka sandbox prune")
    except SetupError as exc:
        _say(str(exc))
        return 2

    if args.action == "prune":
        return _prune_images(args, project)

    if args.action == "status":
        names = [args.name] if args.name is not None else sorted(project.sandboxes)
        found = []
        for name in names:
            spec = project.sandboxes[name].to_spec()
            entry = {"name": name, "type": spec.runtime, "current": None, "containers": []}
            if spec.runtime in CONTAINER_RUNTIMES:
                current = shared_container(spec, workspace)[0]
                entry["current"] = current
                entry["containers"] = [{**one, "current": one["name"] == current}
                                       for one in shared_containers(spec.runtime, workspace, name)]
                for one in entry["containers"]:
                    one.pop("sandbox", None)
            found.append(entry)
        if args.json:
            print(json.dumps({"sandboxes": found}))
        else:
            for entry in found:
                running = [one for one in entry["containers"] if one["running"]]
                state = ", ".join(f"{one['name']}{'' if one['current'] else ' (outdated)'}"
                                  f"{' ' + ' '.join(one['ports']) if one['ports'] else ''}"
                                  for one in running) or "stopped"
                print(f"{entry['name']} ({entry['type']}): {state}")
        return 0

    spec = project.sandboxes[args.name].to_spec()
    if spec.runtime not in CONTAINER_RUNTIMES:
        return 0                        # a process each: nothing to start or stop
    if args.action in ("stop", "restart"):
        stop_shared(spec.runtime, [one["name"] for one in shared_containers(spec.runtime, workspace, args.name)])
    if args.action in ("start", "restart"):
        problem = _sandbox_problem(spec, args.name)
        if problem:
            _say(f"sandbox {args.name}: {problem}")
            return 2
        try:
            start_shared(spec.runtime, *shared_container(spec, workspace))
        except SandboxProcessError as exc:
            _say(f"sandbox {args.name}: {exc}")
            return 1
    return 0


def _prune_images(args, project) -> int:
    """``moka sandbox prune [NAME] [--dry-run]``: the images rebuilds left
    behind (untagged, labelled with their sandbox), of NAME or of every
    sandbox, removed (listed only, with ``--dry-run``). One a container still
    uses stays."""
    import shutil

    from moka_code.sandbox import CONTAINER_RUNTIMES, old_images, remove_images

    if args.name is not None:
        runtime = project.sandboxes[args.name].type
        runtimes = [runtime] if runtime in CONTAINER_RUNTIMES else []
    else:
        runtimes = [one for one in CONTAINER_RUNTIMES if shutil.which(one)]
    images, removed = [], []
    for runtime in runtimes:
        found = [{**one, "runtime": runtime} for one in old_images(runtime, args.name)]
        images += found
        if not args.dry_run:
            removed += remove_images(runtime, [one["id"] for one in found])
    if args.json:
        print(json.dumps({"images": images, "removed": removed}))
    else:
        for one in images:
            state = "" if args.dry_run else (" removed" if one["id"] in removed else " kept (in use)")
            print(f"{one['sandbox'] or '?'} {one['id'][:19]}{state}")
    return 0


def run_shell(args) -> int:
    """``moka shell``: this process becomes a shell in the sandbox (``--sandbox``,
    else the project's active one), as ``/terminal`` opens one. Marked with
    ``MOKA_TERMINAL``, so a moka started in it does not nest.

    With a command (``moka shell -- CMD...``), that command instead, without
    a TTY: its output piped, its exit code moka's. In podman and docker,
    both run in the container the sandbox's chats share in the project
    (``sandbox.shared_container``), started when none runs (``--no-start``:
    exit 3 instead). ``--keep`` is the same (what it asked for is the
    default)."""
    from moka_code import projects
    from moka_code.harness.harness import _sandbox_problem
    from moka_code.sandbox import (CONTAINER_RUNTIMES, SandboxProcessError, container_running,
                                   in_sandbox, shared_container)

    workspace = os.getcwd()
    command = list(args.run or [])
    if command[:1] == ["--"]:
        command = command[1:]
    try:
        _prepare(workspace)
        errors: list[str] = []
        project = projects.load_project(workspace, errors)
        name = args.sandbox or projects._read_meta(workspace, []).get("active")
        if not name:
            raise SetupError("no sandbox: pass --sandbox NAME")
        entry = project.sandboxes.get(name)
        if entry is None:
            why = next((e for e in errors if f"'{name}'" in e), None)
            raise SetupError(f'unknown sandbox "{name}"' + (f": {why}" if why else ""))
        spec = entry.to_spec()
        shared = shared_container(spec, workspace) if spec.runtime in CONTAINER_RUNTIMES else None
        running = shared is not None and container_running(spec.runtime, shared[0])
        if shared is not None and not running and getattr(args, "no_start", False):
            _say(f"sandbox {name} is stopped")
            return 3
        if not running:
            problem = _sandbox_problem(spec, name)
            if problem:
                raise SetupError(f"sandbox {name}: {problem}")
    except SetupError as exc:
        _say(str(exc))
        return 2
    try:
        argv = in_sandbox(spec, workspace, command or None)
    except SandboxProcessError as exc:
        _say(f"sandbox {name}: {exc}")
        return 1
    env = {**os.environ, "MOKA_TERMINAL": str(os.getpid())}
    try:
        os.execvpe(argv[0], argv, env)
    except OSError as exc:
        _say(f"{argv[0]}: {exc.strerror}")
        return 127


# -- the conversation: setup, saving, closing ------------------------------------

def _read_conversation(path: str):
    """``(role, history, title)`` of a conversation file; SetupError if it
    cannot be read."""
    from moka_code.harness import images, sessions

    try:
        role, history = sessions.read(path)
    except FileNotFoundError:
        raise SetupError(f"--load {path}: no such file") from None
    except (OSError, ValueError) as exc:     # JSONDecodeError is a ValueError
        raise SetupError(f"--load {path}: {exc}") from None
    return role, images.restore(history), sessions.read_title(path)


class Conversation:
    """The harness of ``moka prompt`` / ``moka serve``, built from the flags,
    and where it is saved (``--save``)."""

    def __init__(self, harness, ready, save: Optional[str], title: Optional[str]):
        self.harness = harness
        self.ready = ready          # the ``events.Ready`` sent first
        self.save_path = save
        self.title = title
        # Saved at each step, not only when a turn ends (``Harness.on_change``).
        harness.on_change = self.save

    @classmethod
    async def open(cls, args, workspace: str, hidden_tools: frozenset) -> "Conversation":
        """Resolve every choice (SetupError / RunError) and build the harness."""
        from moka_code import __version__
        from moka_code.harness import events
        from moka_code.harness.endpoint import get_endpoint
        from moka_code.harness.harness import build_harness

        loaded_role, history, title = (_read_conversation(args.load) if args.load
                                       else (None, None, None))
        role = resolve_role(args.role, loaded_role, args.load)
        sandbox, entry = resolve_sandbox(args.sandbox, args.no_sandbox, workspace, role)
        server, model = await resolve_model(args.server, args.model)
        effort = resolve_effort(server, model, args.effort)

        endpoint = get_endpoint(server, model)
        endpoint.effort = effort
        harness = build_harness(workspace, entry.to_spec() if entry else None, sandbox,
                                history=history, role=role, endpoint=endpoint,
                                hidden_tools=hidden_tools)
        if harness.sandbox_problem:
            await _close(harness)
            raise SetupError(f"sandbox {sandbox}: {harness.sandbox_problem}")
        # MCP tools join the tool map once their servers are connected.
        await harness.ensure_mcp()
        ready = events.Ready(protocol=PROTOCOL, moka=__version__, server=server, model=model,
                             effort=effort, role=role.name, sandbox=sandbox,
                             tools=sorted(harness.tools_map), history=list(harness.history))
        return cls(harness, ready, args.save, title)

    def save(self) -> bool:
        """Write the conversation to ``--save`` (images embedded); without it
        nothing is kept. False when it could not be written."""
        from moka_code.harness import images, sessions

        if not self.save_path:
            return True
        harness = self.harness
        try:
            sessions.write(self.save_path, harness.role.name, images.embed(harness.saved_history()),
                           harness.endpoint.selected_model, self.title)
            return True
        except (OSError, ValueError) as exc:
            _say(f"could not save the conversation: {exc}")
            return False

    async def close(self) -> None:
        await _close(self.harness)


async def _close(harness) -> None:
    from moka_code import mcp

    harness.kill_background()
    close = getattr(harness.transport, "close", None)
    if callable(close):
        close()
    if harness.endpoint is not None:
        await harness.endpoint.aclose()
    await mcp.close_all()


#: Version of ``moka serve``'s protocol (``events.Ready.protocol``).
PROTOCOL = 1

#: SIGINT / SIGTERM and the exit code each gives.
_SIGNALS = ((signal.SIGINT, 130), (signal.SIGTERM, 143))


async def _until_signal(work) -> Optional[int]:
    """Run ``work`` (a coroutine) until it ends or SIGINT / SIGTERM cancels
    it; the signal's exit code, else None."""
    loop = asyncio.get_running_loop()
    task = asyncio.ensure_future(work)
    got: list[int] = []

    def stop(code: int) -> None:
        if not got:
            got.append(code)
            task.cancel()

    for sig, code in _SIGNALS:
        loop.add_signal_handler(sig, stop, code)
    try:
        await task
    except asyncio.CancelledError:
        if not got:
            raise
    finally:
        for sig, _code in _SIGNALS:
            loop.remove_signal_handler(sig)
    return got[0] if got else None


# -- the driver: one conversation's turns ------------------------------------------

class Driver:
    """Runs one conversation's turns, one at a time (plans/serve.md): a queued
    prompt, or the note of an ended background command. Every event goes to
    ``emit``, then ``TurnEnded``; ``on_turn_end`` runs after each turn.

    ``answers_itself`` (``moka prompt``): no one can answer, so a tool set to
    ``ask`` is denied with ``NO_APPROVER`` and questions are dismissed.
    Otherwise they wait for ``approve`` / ``deny`` / ``harness.answer_questions``.
    """

    def __init__(self, harness, emit, *, answers_itself: bool, on_turn_end=None):
        self.harness = harness
        self.emit = emit
        self.answers_itself = answers_itself
        self.on_turn_end = on_turn_end
        self.queue: list = []                       # prompts for the next turns: (text, images)
        self.outcomes: list[str] = []               # of the turns run so far
        self._turn: Optional[asyncio.Task] = None
        self._steers: dict = {}                     # key -> (text, images) not joined yet
        self._waiting: Optional[str] = None         # the call waiting for approval
        self._resume = False                        # a ``resume`` asked for
        self._compact = False                       # a ``compact`` asked for
        self._wake = asyncio.Event()
        harness.on_background_done = self._wake.set
        # A background command's output and end, told as they come (between turns too).
        harness.on_background_event = emit

    # -- commands ------------------------------------------------------------

    def prompt(self, text: str, key, images: Optional[list] = None) -> bool:
        """Start a turn with ``text`` (and its attached ``images``, references
        from ``images.store``), or steer it into the running one (True)."""
        images = list(images or [])
        if self._turn is not None:
            self.harness.steer(text, key, images)
            self._steers[key] = (text, images)
            return True
        self.queue.append((text, images))
        self._wake.set()
        return False

    @property
    def busy(self) -> bool:
        """A turn runs, or one is about to start."""
        return self._turn is not None or bool(self.queue) or self._resume or self._compact

    def resume(self) -> bool:
        """Run a turn that carries on from the history as it is (its unanswered
        calls again, then the loop); False when a turn runs or is due."""
        if self.busy:
            return False
        self._resume = True
        self._wake.set()
        return True

    def compact(self) -> bool:
        """Compact the history now, run as a turn (its events, ``TurnEnded``,
        saved after it; ``stop`` cancels it); False when a turn runs or is due."""
        if self.busy:
            return False
        self._compact = True
        self._wake.set()
        return True

    def stop(self) -> bool:
        """Stop the running turn; False when none runs."""
        if self._turn is None or self._turn.done():
            return False
        self._turn.cancel()
        return True

    def approve(self, call_id: str) -> bool:
        return self._decide(call_id, True)

    def deny(self, call_id: str, reason: str = "") -> bool:
        return self._decide(call_id, False, reason.strip())

    def _decide(self, call_id: str, allowed: bool, message: str = "") -> bool:
        if self._waiting is None or self._waiting != call_id:
            return False
        self._waiting = None
        self.harness.set_user_response(allowed, message)
        return True

    # -- the loop --------------------------------------------------------------

    async def run(self, until_idle: bool) -> None:
        """Run turns as work comes. ``until_idle`` (``moka prompt``): return
        once nothing is queued, waiting or running in the background, or after
        a turn that did not finish."""
        while True:
            self._wake.clear()
            if self.queue:
                text, images = self.queue.pop(0)
                await self._run_turn(self.harness.chat(text, images or None))
            elif self._resume:
                self._resume = False
                await self._run_turn(self.harness.resume())
            elif self._compact:
                self._compact = False
                await self._run_turn(self._compaction())
            elif self.harness.background_waiting():
                await self._run_turn(self.harness.resume())
            elif until_idle and not self.harness.background_running():
                return
            else:
                await self._wake.wait()
                continue
            if until_idle and self.outcomes[-1] != "done":
                return

    async def _run_turn(self, stream) -> None:
        self._turn = asyncio.ensure_future(self._consume(stream))
        outcome = "stopped"
        try:
            outcome = await self._turn
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise                               # the whole run stops
        finally:
            self._turn = None
            self._waiting = None
            # Steers the turn ended before taking are the next turns.
            self.queue[:0] = list(self._steers.values())
            self._steers.clear()
            self.outcomes.append(outcome)
            self.emit(_events().TurnEnded(outcome=outcome))
            if self.on_turn_end is not None:
                self.on_turn_end()

    async def _compaction(self):
        """``harness.compact``'s events; a ``Notice`` when there is nothing to
        compact, ``CompactionFailed`` when the summary request fails."""
        events = _events()
        result: dict = {}
        try:
            async for event in self.harness.compact(result=result):
                yield event
        except Exception as exc:
            yield events.CompactionFailed(message=f"Compaction failed: {exc}")
            return
        if not result.get("ok"):
            yield events.Notice(message=result.get("message", "Nothing to compact."))

    async def _consume(self, stream) -> str:
        events = _events()
        outcome = "done"
        try:
            async for event in stream:
                self.emit(event)
                if isinstance(event, events.PermissionRequest) and not event.auto:
                    if self.answers_itself:
                        self.harness.set_user_response(False, NO_APPROVER)
                    else:
                        self._waiting = event.id
                elif isinstance(event, events.Questions) and self.answers_itself:
                    self.harness.answer_questions(None)
                elif isinstance(event, events.Steered):
                    self._steers.pop(event.key, None)
                elif isinstance(event, events.Error):
                    outcome = "failed"
        except Exception as exc:        # a harness bug must not kill the process
            self.emit(events.Error(message=f"{type(exc).__name__}: {exc}"))
            outcome = "failed"
        return outcome


def _events():
    from moka_code.harness import events

    return events


# -- moka prompt ---------------------------------------------------------------

def run_prompt(args) -> int:
    workspace = os.getcwd()
    _prepare(workspace)
    try:
        return asyncio.run(_prompt(args, workspace))
    except KeyboardInterrupt:       # before the run's own handler is set
        return 130


async def _prompt(args, workspace: str) -> int:
    from moka_code.harness import ask

    try:
        conversation = await Conversation.open(args, workspace, frozenset({ask.NAME}))
    except SetupError as exc:
        _say(str(exc))
        return 2
    except RunError as exc:
        _say(str(exc))
        return 1
    try:
        printer = _Printer(args.output)
        printer.event(conversation.ready)
        code = await drive_prompt(conversation.harness, args.task, printer,
                                  on_turn_end=conversation.save)
        if not conversation.save():
            code = code or 1
        return code
    finally:
        await conversation.close()


async def drive_prompt(harness, task: str, printer: "_Printer", on_turn_end=None) -> int:
    """Run ``task`` and the turns its background commands start; the exit
    code (0 done, 1 failed, 130 / 143 stopped by a signal)."""
    driver = Driver(harness, printer.event, answers_itself=True, on_turn_end=on_turn_end)
    driver.queue.append((task, []))
    try:
        code = await _until_signal(driver.run(until_idle=True))
    finally:
        harness.kill_background()
        printer.finish()
    if code is not None:
        _say("stopped")
        return code
    return 0 if driver.outcomes and driver.outcomes[-1] == "done" else 1


# -- moka serve ----------------------------------------------------------------

def run_serve(args) -> int:
    workspace = os.getcwd()
    _prepare(workspace)
    try:
        return asyncio.run(_serve(args, workspace))
    except KeyboardInterrupt:
        return 130


async def _serve(args, workspace: str) -> int:
    try:
        conversation = await Conversation.open(args, workspace, frozenset())
    except SetupError as exc:
        _say(str(exc))
        return 2
    except RunError as exc:
        _say(str(exc))
        return 1
    try:
        reader = asyncio.StreamReader(limit=_MAX_LINE)
        try:
            await asyncio.get_running_loop().connect_read_pipe(
                lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
        except ValueError:
            # A file ends at once, and the end of input stops the conversation.
            _say("stdin must be a pipe or a terminal: moka serve stops when its input ends")
            return 2
        code = await _until_signal(serve(conversation, reader, _write_stdout))
        return code if conversation.save() else (code or 1)
    finally:
        await conversation.close()


#: The longest command line read (images will come inline).
_MAX_LINE = 64 * 1024 * 1024


def _write_stdout(message: dict) -> None:
    sys.stdout.write(json.dumps(message, ensure_ascii=False, default=str) + "\n")
    sys.stdout.flush()


async def serve(conversation: Conversation, reader, write) -> int:
    """Answer commands from ``reader`` (JSON-RPC lines) and run their turns,
    writing responses and events with ``write`` until the reader ends; 0."""
    server = _Server(conversation, write)
    write_event = server.event
    driver = Driver(conversation.harness, write_event, answers_itself=False,
                    on_turn_end=conversation.save)
    server.driver = driver
    write_event(conversation.ready)
    turns = asyncio.ensure_future(driver.run(until_idle=False))
    try:
        while line := await reader.readline():
            if line.strip():
                server.handle(line)
    finally:
        turns.cancel()
        try:
            await turns
        except asyncio.CancelledError:
            pass
    return 0


class _Refused(Exception):
    """The command is valid but cannot be done now (JSON-RPC error 1)."""


class _BadParams(Exception):
    """JSON-RPC error -32602."""


class _Server:
    """The JSON-RPC side of ``moka serve``: commands in, responses and events out."""

    def __init__(self, conversation: Conversation, write):
        self.conversation = conversation
        self.harness = conversation.harness
        self.write = write
        self.driver: Optional[Driver] = None
        self._steer_count = 0

    def event(self, event) -> None:
        params = _events().to_json(event)
        if params.get("image"):
            # The driver may run on another machine: the bytes go, not a path.
            from moka_code.harness import images
            params["image"] = {**params["image"], "data": images.encode(params["image"])}
        self.write({"jsonrpc": "2.0", "method": "event", "params": params})

    def _error(self, request_id, code: int, message: str) -> None:
        self.write({"jsonrpc": "2.0", "id": request_id,
                    "error": {"code": code, "message": message}})

    def handle(self, line: bytes) -> None:
        try:
            message = json.loads(line)
        except ValueError:
            return self._error(None, -32700, "not JSON")
        if (not isinstance(message, dict) or message.get("jsonrpc") != "2.0"
                or not isinstance(message.get("method"), str)):
            request_id = message.get("id") if isinstance(message, dict) else None
            return self._error(request_id, -32600, "not a JSON-RPC 2.0 request")
        request_id = message.get("id")
        reply = "id" in message                     # a notification gets none
        method = getattr(self, f"_do_{message['method']}", None)
        params = message.get("params", {})
        if method is None:
            return reply and self._error(request_id, -32601,
                                         f"unknown method {message['method']!r}")
        if not isinstance(params, dict):
            return reply and self._error(request_id, -32602, "params must be an object")
        try:
            result = method(request_id, params)
        except _BadParams as exc:
            return reply and self._error(request_id, -32602, str(exc))
        except _Refused as exc:
            return reply and self._error(request_id, 1, str(exc))
        if reply:
            self.write({"jsonrpc": "2.0", "id": request_id, "result": result})

    @staticmethod
    def _text(params: dict, key: str, required: bool = True) -> str:
        value = params.get(key, None if required else "")
        if not isinstance(value, str) or (required and not value.strip()):
            raise _BadParams(f"{key!r} must be a{' non-empty' if required else ''} string")
        return value

    def _do_prompt(self, request_id, params: dict) -> dict:
        text = self._text(params, "text")
        attached = self._images(params.get("images"), text)
        if request_id is None:
            self._steer_count += 1
            request_id = f"steer-{self._steer_count}"
        return {"steered": self.driver.prompt(text, request_id, attached)}

    @staticmethod
    def _images(raw, text: str) -> list:
        """``images``: ``[{"n": int, "data": base64, "name"?: str}]``, each
        stored as a paste is (``images.store``, within ``context.max_image_mb``)
        and attached when its ``[image #n]`` marker is in the text, as the TUI's."""
        import base64
        import binascii
        from moka_code.harness import images

        if raw is None:
            return []
        if not isinstance(raw, list):
            raise _BadParams("'images' must be a list")
        pasted = {}
        for item in raw:
            if (not isinstance(item, dict) or not isinstance(item.get("n"), int)
                    or not isinstance(item.get("data"), str)):
                raise _BadParams('an image is {"n": int, "data": base64}')
            name = item.get("name") if isinstance(item.get("name"), str) else "image"
            try:
                data = base64.b64decode(item["data"], validate=True)
                pasted[item["n"]] = images.store(data, images.max_bytes(), name)
            except binascii.Error:
                raise _BadParams(f"image {item['n']}: not base64")
            except images.ImageError as exc:
                raise _BadParams(f"image {item['n']}: {exc}")
        return images.collect(text, pasted)

    def _do_stop(self, request_id, params: dict) -> dict:
        return {"stopped": self.driver.stop()}

    def _do_approve(self, request_id, params: dict) -> dict:
        call_id = self._text(params, "id")
        if not self.driver.approve(call_id):
            raise _Refused(f"no tool call {call_id!r} waits for approval")
        return {}

    def _do_deny(self, request_id, params: dict) -> dict:
        call_id = self._text(params, "id")
        if not self.driver.deny(call_id, self._text(params, "reason", required=False)):
            raise _Refused(f"no tool call {call_id!r} waits for approval")
        return {}

    def _do_rewind(self, request_id, params: dict) -> dict:
        """Cut the history back, between turns: from the entry ``id`` on (to
        send an edited message in its place), or from the result of the tool
        call ``call`` on (to run that call again with ``resume``). Saved at once."""
        if self.driver.busy:
            raise _Refused("the history changes between turns")
        if "call" in params:
            call_id = self._text(params, "call")
            entry = next((e for e in self.harness.history
                          if e.get("role") == "tool" and e.get("tool_call_id") == call_id), None)
            if entry is None:
                raise _Refused(f"no result of tool call {call_id!r}")
            entry_id = entry["id"]
        else:
            entry_id = self._text(params, "id")
        if not self.harness.truncate_history(entry_id):
            raise _Refused(f"no entry {entry_id!r}")
        self.conversation.save()
        return {}

    def _do_resume(self, request_id, params: dict) -> dict:
        """Start a turn that carries on from the history as it is: its
        unanswered tool calls run again (an ``ask`` asks again), then the loop."""
        if not self.driver.resume():
            raise _Refused("a turn runs")
        return {}

    def _do_compact(self, request_id, params: dict) -> dict:
        """Compact the history now, between turns, as ``/compact`` does: run as
        a turn, so its events come, then ``TurnEnded``, and ``stop`` cancels it."""
        if not self.driver.compact():
            raise _Refused("a turn runs")
        return {}

    def _do_files(self, request_id, params: dict) -> dict:
        """What the TUI's ``@`` picker lists, bounded by the context settings."""
        return {"files": self.harness.list_files_and_folders()}

    def _do_kill(self, request_id, params: dict) -> dict:
        call_id = self._text(params, "id")
        if not self.harness.cancel_tool(call_id):
            raise _Refused(f"tool call {call_id!r} is not running")
        return {}

    def _do_answer(self, request_id, params: dict) -> dict:
        events = _events()
        raw = params.get("answers")
        answers = None
        if raw is not None:
            if not isinstance(raw, dict):
                raise _BadParams("'answers' must be an object or null")
            answers = {}
            for question_id, answer in raw.items():
                if not isinstance(answer, dict):
                    raise _BadParams(f"answer {question_id!r} must be an object")
                choices, text = answer.get("choices", []), answer.get("text", "")
                if (not isinstance(choices, list) or not all(isinstance(c, str) for c in choices)
                        or not isinstance(text, str)):
                    raise _BadParams(f"answer {question_id!r}: choices are strings, text a string")
                answers[question_id] = events.Answer(choices=choices, text=text)
        if not self.harness.answer_questions(answers):
            raise _Refused("no question waits for an answer")
        return {}


# -- output --------------------------------------------------------------------

_EXIT = re.compile(r"\n?\[exit:(-?\d+)\]\s*$")
#: The argument a tool call line shows (others: all arguments as JSON).
_MAIN_ARG = {"bash": "command", "read": "path", "write": "path", "edit": "path"}


def call_line(name: str, args: str) -> str:
    """``[bash] pytest -x``: a tool call on one line."""
    try:
        parsed = json.loads(args)
    except ValueError:
        return f"[{name}] {args}"
    key = _MAIN_ARG.get(name)
    if isinstance(parsed, dict) and key and isinstance(parsed.get(key), str):
        shown = parsed[key]
        if name == "bash" and parsed.get("background") is True:
            shown += "  (background)"
    else:
        shown = json.dumps(parsed, ensure_ascii=False, separators=(",", ":"))
    return f"[{name}] {shown}"


def result_text(name: str, outcome: str, output: str) -> tuple[str, str]:
    """``("[bash → exit 1]", output)`` for a tool result."""
    status = {"completed": "ok"}.get(outcome, outcome)
    code = _EXIT.search(output or "") if outcome == "completed" else None
    if code:
        status, output = f"exit {code.group(1)}", output[:code.start()]
    return f"[{name} → {status}]", output or ""


class _Printer:
    """Writes events to stdout as ``--print`` says: ``final`` the model's
    messages; ``all`` also thinking, tool calls and results, each under a tag
    line; ``events`` one JSON object per event. Problems go to stderr."""

    def __init__(self, mode: str, out=None):
        self.mode = mode
        self.out = out or sys.stdout
        self.block: Optional[str] = None    # what the last write belongs to
        self.wrote = False
        self.at_line_start = True

    def _write(self, text: str) -> None:
        if not text:
            return
        self.out.write(text)
        self.out.flush()
        self.wrote = True
        self.at_line_start = text.endswith("\n")

    def _open(self, block: str, tag: Optional[str] = None, blank: bool = True) -> None:
        """Start a block: a blank line after what came before, then its tag."""
        if self.wrote:
            self._write(("" if self.at_line_start else "\n") + ("\n" if blank else ""))
        self.block = block
        if tag is not None:
            self._write(tag + "\n")

    def event(self, event) -> None:
        from moka_code.harness import events

        if isinstance(event, events.Error):
            _say(event.message)
        elif isinstance(event, (events.Notice, events.CompactionFailed)):
            _say(event.message)
        if self.mode == "events":
            self._write(json.dumps(events.to_json(event), ensure_ascii=False, default=str) + "\n")
            return

        if isinstance(event, events.Start):
            self.block = None                   # a new message: a new block
        elif isinstance(event, events.Token):
            if self.block != "text":
                self._open("text")
            self._write(event.text)
        elif self.mode != "all":
            return
        elif isinstance(event, events.Reasoning):
            if self.block != "thinking":
                self._open("thinking", "[thinking]")
            self._write(event.text)
        elif isinstance(event, events.ToolCall):
            self._open("call", call_line(event.name, event.args))
        elif isinstance(event, events.ToolResult):
            tag, output = result_text(event.name, event.outcome, event.output)
            self._open("result", tag, blank=self.block != "call")
            self._write(output)
        elif isinstance(event, events.BackgroundDone):
            self._open("background", f"[background] {event.label}")

    def finish(self) -> None:
        if self.wrote and not self.at_line_start:
            self._write("\n")
