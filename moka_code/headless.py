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
                         "tools": dict(role.tools), "mcps": dict(role.mcps),
                         "require_sandbox": role.require_sandbox,
                         "default": name == default})
        found = bool(rows)
        if not rows:
            _say("no role file loads")

    else:   # sandboxes
        from moka_code.sandbox import image_present

        errors: list[str] = []
        project = projects.load_project(workspace, errors)
        for error in errors:
            _say(error)
        for name, entry in sorted(project.sandboxes.items()):
            row = {"name": name, "scope": entry.scope, "type": entry.type,
                   "description": entry.description, "image": entry.image,
                   "default": name == project.active}
            if args.json:
                row["image_present"] = image_present(entry.to_spec()) if entry.image else None
            rows.append(row)

    if args.json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
    else:
        for row in rows:
            print(row["name"])
    return 0 if found else 1


# -- moka prompt ---------------------------------------------------------------

def run_prompt(args) -> int:
    workspace = os.getcwd()
    _prepare(workspace)
    try:
        return asyncio.run(_prompt(args, workspace))
    except KeyboardInterrupt:       # before the run's own handler is set
        return 130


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


async def _prompt(args, workspace: str) -> int:
    from moka_code.harness import ask
    from moka_code.harness.endpoint import get_endpoint
    from moka_code.harness.harness import build_harness

    try:
        loaded_role, history, title = (_read_conversation(args.load) if args.load
                                       else (None, None, None))
        role = resolve_role(args.role, loaded_role, args.load)
        sandbox, entry = resolve_sandbox(args.sandbox, args.no_sandbox, workspace, role)
        server, model = await resolve_model(args.server, args.model)
        effort = resolve_effort(server, model, args.effort)
    except SetupError as exc:
        _say(str(exc))
        return 2
    except RunError as exc:
        _say(str(exc))
        return 1

    endpoint = get_endpoint(server, model)
    endpoint.effort = effort
    harness = build_harness(workspace, entry.to_spec() if entry else None, sandbox,
                            history=history, role=role, endpoint=endpoint,
                            hidden_tools=frozenset({ask.NAME}))
    try:
        if harness.sandbox_problem:
            _say(f"sandbox {sandbox}: {harness.sandbox_problem}")
            return 2
        code = await _run(harness, args.task, _Printer(args.output))
        if not _save(harness, args, model, title):
            code = code or 1
        return code
    finally:
        await _close(harness)


async def _run(harness, task: str, printer: "_Printer") -> int:
    """Run the turn, then the turns ended background commands start, until
    none runs. Ctrl-C / SIGTERM stops it (130 / 143); the history stays valid."""
    loop = asyncio.get_running_loop()
    wake = asyncio.Event()
    harness.on_background_done = wake.set
    stopped: list[int] = []

    async def drive() -> bool:
        ok = await _consume(harness, harness.chat(task), printer)
        while ok:
            wake.clear()
            if harness.background_waiting():
                ok = await _consume(harness, harness.resume(), printer)
            elif harness.background_running():
                await wake.wait()
            else:
                break
        return ok

    driver = asyncio.ensure_future(drive())

    def stop(code: int) -> None:
        if not stopped:
            stopped.append(code)
            driver.cancel()

    signals = ((signal.SIGINT, 130), (signal.SIGTERM, 143))
    for sig, code in signals:
        loop.add_signal_handler(sig, stop, code)
    try:
        ok = await driver
    except asyncio.CancelledError:
        if not stopped:
            raise
        ok = False
    finally:
        for sig, _code in signals:
            loop.remove_signal_handler(sig)
        harness.kill_background()
        printer.finish()
    if stopped:
        _say("stopped")
        return stopped[0]
    return 0 if ok else 1


async def _consume(harness, stream, printer: "_Printer") -> bool:
    """Print a turn's events, answering what would wait for a person; False
    when the turn failed."""
    from moka_code.harness import events

    ok = True
    async for event in stream:
        printer.event(event)
        if isinstance(event, events.PermissionRequest) and not event.auto:
            harness.set_user_response(NO_APPROVER)
        elif isinstance(event, events.Questions):
            harness.answer_questions(None)
        elif isinstance(event, events.Error):
            ok = False
    return ok


def _save(harness, args, model: str, title: Optional[str]) -> bool:
    """Write the conversation to ``--save`` (images embedded); without it
    nothing is kept (no project session). False when it could not be written."""
    from moka_code.harness import images, sessions

    if not args.save:
        return True
    try:
        sessions.write(args.save, harness.role.name, images.embed(harness.history), model, title)
        return True
    except (OSError, ValueError) as exc:
        _say(f"could not save the conversation: {exc}")
        return False


async def _close(harness) -> None:
    from moka_code import mcp

    close = getattr(harness.transport, "close", None)
    if callable(close):
        close()
    if harness.endpoint is not None:
        await harness.endpoint.aclose()
    await mcp.close_all()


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
