# moka_code/ — Root Package

Entry point, config loading, and public API exports.

See [notes/architecture.md](../notes/architecture.md) for the full system overview.

---

## Files

### `main.py`
Launcher and command line (`argparse`): `moka list …`, `moka prompt …`,
`moka serve …` and `moka check` go to `headless.py` (prompt and serve share their flags,
`_add_conversation_flags`); bare `moka` runs `startup.prepare()`, builds the `Harness` via
`get_harness()` (which activates the current project's sandbox, if any),
applies the configured theme, and runs `chatTUI`. The TUI modules are imported
only on that path.

### `startup.py`
`prepare(workspace)` — what every command does first: legacy config migration,
role / sandbox / prompt seeding, config file sync, `reload_config()`. Returns
the notes to show; load errors stay in `settings.config.load_errors`.

### `headless.py`
`moka list`, `moka prompt` and `moka serve` (`docs/headless.md`,
`plans/headless.md`, `plans/serve.md`). No `ui/` import; stdout carries only
the output, stderr `moka: …` lines. Exit 0 ok, 1 run failed, 2 setup error
(`SetupError`; `RunError` is 1).
- Choices: `resolve_model()` (flags, else `state.toml`; `--model` alone: the
  last server if it lists it, else the first that does), `resolve_effort()`
  (checked against the catalog's levels), `resolve_role()` (`--role`, the
  `--load` file's, `last_role`, `agent`), `resolve_sandbox()`. An unknown name
  from any source is a `SetupError` naming its source and the fixing flag,
  never a fallback; nothing is written to `state.toml` / `project.toml`.
- `Conversation.open()` resolves the choices and builds the harness
  (`build_harness`), connects MCP, and makes the `events.Ready` sent first;
  `save()` writes `--save` (images embedded; without it nothing is kept, never
  a project session); `close()` kills background commands, the sandbox, the
  endpoint and MCP.
- `Driver` — the one turn loop of prompt and serve: runs a queued prompt or
  a waiting background note (`resume()`), one turn at a time, sends every
  event to `emit` then `events.TurnEnded` (`done` / `failed` / `stopped`),
  calls `on_turn_end` (save). `prompt()` steers into a running turn; steers it
  ends without taking become the next turns. `stop()`, `approve()`, `deny()`.
  `answers_itself` (prompt): a `PermissionRequest` that would ask is denied
  with `NO_APPROVER`, `Questions` dismissed (the `ask` tool is also hidden
  via `hidden_tools`). `run(until_idle=True)` (prompt) returns when nothing is
  queued, waiting or running in the background, or after a failed turn.
- `_until_signal()` — SIGINT / SIGTERM cancel the run (exit 130 / 143); the
  history stays valid and is still saved.
- `drive_prompt()` — `moka prompt`'s turn: the task, then the turns its
  background commands start; exit code.
- `serve()` / `_Server` — `moka serve`: JSON-RPC lines from a reader
  (stdin, a pipe), `_do_<method>` per command (`prompt`, `stop`, `approve`,
  `deny`, `answer`, `kill`), events as `{"method": "event"}` notifications;
  stdin's end stops the turn and returns.
- `run_check()` / `config_problems()` — `moka check [--json]`: `prepare()`,
  then every problem as `{file, message}` (`file` relative to the config
  folder, or null): `load_errors`, `validate_roles()`, `validate_sandboxes()`,
  unset `api_key = "$NAME"` variables. `--json`: `{"ok", "notes", "problems"}`;
  else one line per problem on stdout. Exit 0 none, 1 some, 2 setup error.
- `_Printer` writes `--print final | all | events`; `call_line()` /
  `result_text()` format tool blocks for `all`, `events.to_json()` for
  `events`.

### `settings.py`
`Config` — plain class instantiating the split, user-level config under
`~/.config/moka/` (`ui.toml`, `context.toml`,
`debug.toml`, `servers.toml`, `roles/<name>.toml`, `themes/<name>.toml`, disposable
`state.toml`). Loaded at import as the module-level singleton `settings.config`.
`/reload` mutates it in place. See [notes/config.md](../notes/config.md).

### `__init__.py`
Exports `settings`, `Harness`, `get_harness`, and `__version__`.

### `worker.py`
Stdlib-only tool bodies shared with the sandbox worker: `read`, `write`,
`edit`, `bash` (+ `bash_sync`), and the folded replace-block parser
(`parse_patch` / `apply_patch` / `PatchBlock` / `PatchParseError`) formerly in
`harness/patch_parser.py`. Imported by `harness/tools.py` as the in-process
mechanism; also runs as a standalone script (`python worker.py`) inside a
container, which is why it imports nothing from the package. `bash` runs in its
own process group and accepts an `on_spawn` hook so the caller can cancel it.

**JSONL protocol** — when run as a script, `serve()` reads one request per line
on stdin and writes one response per line on stdout (stdout is protocol-only;
logs go to stderr); requests run concurrently (one task each). Requests are
`{"id", "tool", "args"}`; bash also emits interim
`{"id", "stream": "stdout"|"stderr", "data": …}` frames; responses are
`{"id", "ok", "result"}` or `{"id", "ok": false, "error"}`.
`{"op": "cancel", "id"}` kills one request's command; `{"op": "shutdown"}`
stops the loop, and EOF or shutdown kills what still runs.
  `handle_request()` is the pure request→response step; `main()` calls
  `asyncio.run(serve())`. See [notes/tools-and-permissions.md](../notes/tools-and-permissions.md).

### `projects.py`
The sandbox registry, stored in the user config (never in the repo): one file per
sandbox, global (`~/.config/moka/sandboxes/<name>.toml`) or local
(`projects/<dirname>_<hash>/sandboxes/<name>.toml`); the project's
`project.toml` holds `path` + `active`. Names are unique across both scopes.
- `load_project()` merges both scopes and reports bad files/collisions;
  `validate_sandboxes()`; `active_spec()` → `ContainerSpec`; `set_active()`;
  `create_sandbox()` / `copy_sandbox()`; `sandbox_file_stat()` (reload notice).
- Entries: `type` (podman/docker/bubblewrap), `description`, `image`,
  `dockerfile` (relative to the sandbox file), `network`, `run_args`.

### `sandbox.py`
Host-side sandbox launcher and JSONL client (no `ui/` imports, no policy).
- `ContainerSpec` — runtime + image + `network`/`run_args`/`dockerfile`
  (built from a project entry).
- `build_argv(spec, workspace, worker)` — build the runtime command line
  (`--network=none`, read-only rootfs, caps dropped, workspace + `worker.py`
  mounts; `bwrap` variant for host runs).
- `SandboxProcess` — owns the worker process and the JSONL client: lazy start,
  request/response with id correlation (interim `stream` frames forwarded to
  `on_output`), wall-clock timeout, respawn after a crash, graceful stop, sync
  `kill()` for the stop button.
- `SandboxTransport` — duck-typed `ToolTransport` over a `SandboxProcess`;
  tool-level failures return as result strings (parity with in-process),
  transport failures propagate. `is_sandbox = True` drives the role lock.
- Preflight/build: `runtime_available()`, `image_present()`,
  `build_command()`, `run_build()` (streams output), `containerfile_name()`
  (`Containerfile` for podman / `Dockerfile` for docker) and
  `containerfile_starter(name)` (a ready-to-edit file on `python:3.12-slim`;
  other bases and deps as commented hints). moka never builds implicitly —
  `/sandbox start` offers, `/sandbox build` is explicit.
- Containers run the worker as `python3 /opt/moka_worker.py` (portable across
  `python:*` and distro bases that install `python3`; bubblewrap uses
  `sys.executable`).

See [notes/security.md](../notes/security.md).

---

## Subdirectories

| Directory | Purpose |
|-----------|---------|
| [harness/](./harness.md) | LLM agent core — loop, tools, endpoints, context |
| [ui/](./ui.md) | Terminal user interface — chat display, input, commands |
