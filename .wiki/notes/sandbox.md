# Sandbox

Moka can run **tool execution** inside a container (`podman`/`docker`) or under
`bubblewrap`, while the UI, agent loop, conversation, LLM calls, and config all
stay on the host. The container side is a tiny, stateless **worker** with no
config, no network, no model, and no policy.

This is transport, not policy: moka adds no path confinement or command parsing.
The isolation is the runtime's, and the user names the backend explicitly. See
[security.md](./security.md) for the trust boundary.

---

## Execution modes

| Mode | How tools run | Selected by |
|---|---|---|
| bare (default) | in-process, on the host | no active sandbox |
| podman / docker | host's `worker.py` injected into a container | project `active` sandbox |
| bubblewrap | host process under `bwrap`, no image | project `active` sandbox |

The harness only knows the `ToolTransport` seam, so the tool registry and
schemas are identical in all modes.

## The worker (`moka_code/worker.py`)

A **stdlib-only** module that is both the host's source of tool bodies and the
container entrypoint (`python3 /opt/moka_worker.py`, run as a script so the package
`__init__` never loads). It owns:

- the four verbs `read` / `write` / `edit` / `bash` (plain functions taking
  `cwd`), plus `bash_sync`;
- the replace-block parser folded from `harness/patch_parser.py`
  (`parse_patch` / `apply_patch` / `PatchParseError`);
- the JSONL protocol: `_TOOL_TABLE` dispatch, `handle_request()`, `serve()`,
  `main()`.

Protocol: one request per line on **stdin**, one response per line on **stdout**
(stdout is protocol-only; logs go to stderr). Requests are
`{"id", "tool", "args"}`; `bash` may emit interim
`{"id", "stream": "stdout"|"stderr", "data": …}` frames before
`{"id", "ok": true, "result"}` or `{"id", "ok": false, "error"}`. A bare
`{"op": "shutdown"}` stops the loop. Requests run concurrently (one task each;
file verbs in a thread), so frames of several ids interleave — a background
`bash` runs while the turn goes on. `{"op": "cancel", "id"}` kills that
request's command (its reply still comes, with the output so far and
`[exit:-9]`) or, before it spawned / for another verb, abandons it
(`error: "cancelled"`). At EOF or shutdown every running command is killed.

## Host-side layers

- `harness/tools.py` keeps the `@tool` registry (names, descriptions, JSON
  schemas) and binds each to a `ToolTransport`. `InProcessTransport` runs the
  handler against a `MinimalToolset`; `SandboxTransport` (in `sandbox.py`) sends
  the request over JSONL. `RegisteredTool.execute(on_output=..., **args)`
  delegates to the transport.
- `moka_code/sandbox.py` owns the launcher and client:
  - `ContainerSpec` (runtime/image/network/run_args/dockerfile/instructions) and
    `build_argv()`;
  - `SandboxProcess` — the process + JSONL client: lazy start (one spawn under
    a lock when requests come together), one reader task (`_read_frames`)
    routing frames by id to the waiting requests (`_pending`: future,
    `on_output`, background flag) and failing them all when the worker ends,
    interim `stream` frames to `on_output`, a request limit (see below; on
    timeout the request is cancelled, and the worker stopped only if nothing
    else runs there), a cancelled request sends `cancel`,
    `cancel_foreground()` (what `SandboxTransport.cancel_active("bash")` does:
    background requests go on), respawn after a crash, graceful `stop()`,
    sync `kill()`;
  - `SandboxTransport` — the `ToolTransport` adapter (`is_sandbox = True`);
    tool-level failures return as result strings (parity with in-process),
    transport failures propagate;
  - preflight/build: `runtime_available()`, `image_present()`,
    `build_command()`, `run_build()`, `containerfile_name()`,
    `containerfile_starter(name)`.
- `harness/harness.py` builds the transport (`_build_transport`), swaps it live
  (`set_sandbox`), exposes `sandboxed()` / `sandbox_required()`, gates `chat()`
  when a role requires a sandbox, and yields interim `ToolOutput` events.

### Runtime command line

Containers (`podman`/`docker`): `run -i --rm -w /workspace --read-only
--tmpfs /tmp --cap-drop=all --security-opt no-new-privileges` (plus
`--network=none` unless `network = true`), `run_args`, then the workspace mount
(`<workspace>:/workspace:Z`), the worker mount
(`<installed worker.py>:/opt/moka_worker.py:ro`), the image, and
`python3 /opt/moka_worker.py`.

bubblewrap: binds `/usr`, `/lib`, `/lib64`, `/bin`, `/etc` read-only, creates
`/opt` (`--dir` — bwrap's root is **empty**), binds the worker there and the
workspace at `/workspace`, `--tmpfs /tmp`, `--proc /proc`, `--dev /dev`,
`--unshare-net`/`--unshare-pid`/`-ipc`/`-uts`/`-cgroup-try`, `--die-with-parent`.
The environment is cleared (`--clearenv`): only `HOME`/`TMPDIR` (= the `/tmp`
tmpfs), a fixed `PATH`, and `TERM`/`LANG`/`LC_ALL` (if set on the host) are
passed, so host API keys and venv paths do not leak in. `run_args` are appended
**last** (just before the command), so they override moka's defaults.

**Transport failures.** A worker that dies, hangs or writes something other than
the protocol ends the turn with `sandbox <name> failed: <the worker's error, with
its stderr> → /sandbox restart` (`Harness._error_text`; junk output adds that the
image printed before the worker, check its ENTRYPOINT), posted on the notice band.

**Interpreter requirements.** The image must provide `python3` (worker.py needs
only the stdlib). Containers call `python3` (present on `python:*` and after the
distro `python3` package); the starter Containerfile builds on `python:3.12-slim`
and lists `debian`/`ubuntu` bases with their `apt-get … install python3` line,
commented. bubblewrap prefers the
system `/usr/bin/python3` (already inside the bind) over `sys.executable`, which
for a pipx/pixi/venv run lives outside the bound dirs; if it must use an
out-of-tree interpreter it binds that prefix. Worker stderr is surfaced in the
failure message (and to the debug stream), so a bad image or missing interpreter
is diagnosable.

## One container per sandbox and project (podman, docker)

Since 2026-12-14, a container sandbox's chats and terminals share one
container per sandbox and project (`shared_container`): started detached
(`run -d --name moka-<hash>`, the sandbox's flags whole, `-p` included) with
an idle loop as its process 1; each worker (`SandboxProcess.from_spec`: its
`prepare` starts the container when none runs, `start_shared`) and each shell
(`in_sandbox`: `moka shell`, `/sandbox terminal`) is `exec`'d in it
(`exec_argv`), with a heartbeat touching `/tmp/.moka-used` every 60 s while it
runs; the loop exits (`--rm`) once a `SHARED_IDLE` (600 s) passes without one.
The name hashes the start command, the worker's code and the image's id: a
changed sandbox file, a moka update or a rebuilt image gives a new container
to what starts next. Killing a worker (`podman exec`'s client) gives it EOF:
it kills its commands and exits; the container and the others go on. Before,
each worker was its own `run -i --rm` container, so a published port worked
in the first only (MOKA_ISSUES in mokaccino, 2026-12-14). bubblewrap and
`none` are unchanged: a process each.

## Tool-call timeout

The model's own **`timeout`** in a `bash` call (seconds, in the tool schema),
else the role's **`tool_timeout`** (default 0; a role file's `# tool_timeout = 0`
line). **0 or less (`0`, `-1`) means no limit** (the default since 2026-12-14): the
command runs until it ends or `/stop`, and the sandbox's request limit is lifted too.
The harness sends it with every `bash` call (`Harness._bash_timeout`, like
`max_image_bytes` for `read`), so it applies in bare and sandbox mode alike. The
worker's `bash` enforces it and ends the command with "Command timed out after Ns
(its timeout)". The sandbox file has **no** `timeout` key (retired: a file that still
has one is reported and skipped). The sandbox's request limit only catches a hung
worker: a bash call's `tool_timeout` + 10 s, `DEFAULT_REQUEST_TIMEOUT` (120 s) for
other tools. The server's own `timeout` (`servers.toml`, default 30 s) is a different
thing: waiting on the model's HTTP response.

## Role of bubblewrap

Linux hosts only. A zero-setup guard against accidents (stray writes outside the
workspace, leaked secrets) for **simple agentic usage** — bash, `python3`,
coreutils; not a boundary against hostile code. It does not grow: when a project
needs tooling that is hard to set up under bwrap (`git`/`node`/`pixi` under `$HOME`,
specific versions, system packages), use a **podman/docker** sandbox
(`/sandbox create <name> podman [scope]`). The bubblewrap starter file says so, and
`run_args` is the only escape hatch (e.g. `--ro-bind ~/.pixi ~/.pixi`).

## Registry & selection (`moka_code/projects.py`)

**One TOML file per sandbox**, in the user config (never in the repo), in one of
two scopes:

```
~/.config/moka/
├── sandboxes/<name>.toml                    # global: usable from any project
└── projects/<dirname>_<hash>/
    ├── project.toml                         # path = "<resolved>", active = "<name>"
    └── sandboxes/<name>.toml                # local: this project's own
```

- A project's folder is `<workspace dir name>_<4 hex of a hash of the resolved
  path>`, so same-named workspaces never share locals. A moved repo gets a new
  folder (its locals and `active` stay behind).
- **Names are unique across both scopes** (`[A-Za-z0-9_-]`, starting with a letter
  or digit; files starting with `_` or `.` are ignored). A name present in both
  scopes is an error (banner + `/reload`) and **neither entry is usable** until one
  is renamed. Scope is only a display tag (`global · name — description`).
- `copy`-only: no inheritance. Divergence = copy, then edit.
- Locals live in the user config, not the workspace, on purpose: the agent can write
  the workspace and must not be able to loosen its own sandbox.
- `load_project()` merges both scopes (+ `active`) and reports bad files, unknown
  keys and collisions; `validate_sandboxes()` returns just those errors;
  `active_spec()` → `ContainerSpec`; `set_active()` writes `project.toml`;
  `create_sandbox()` / `copy_sandbox()` write new files (a copy is a plain file copy,
  so comments survive, and a relative Containerfile beside the source comes along).
  A container starter sets `image = "moka-<name>"` and `dockerfile =
  "<name>.Containerfile"` (`.Dockerfile` for docker), and `create_sandbox()` writes
  that starter build file beside it (`write_containerfile`, never over an existing
  one). `SandboxEntry.build_file()` is where a container's build file is: its
  `dockerfile`, else that default name.
- A relative `dockerfile` resolves **next to the sandbox file**, and the build
  context is the Containerfile's folder (not the workspace).

`get_harness()` activates the project's active sandbox at startup. A deleted or
renamed active sandbox is simply no longer active (with an error notice).

**First run.** `main()` calls `seed_default_sandbox()`: when the global
`sandboxes/` folder does not exist yet, it writes the default `bubblewrap` there (a
commented starter), unless that name is already taken for the current project.
Deleting the file later stays deleted; edits are kept.

**Moved repo.** A moved or renamed workspace hashes to a new project folder, leaving
its locals and `active` behind. While the new project has no local sandbox, the
banner warns about a same-named project folder whose recorded `path` is gone and
that holds sandboxes, with the `mkdir -p … && mv …/sandboxes …/` command that moves
them (`moved_project_notes()`).

**Stale image.** For a container with a `dockerfile`, the harness reads the image's
build time (`sandbox.image_created()`, from `image inspect`) when the sandbox is
activated, after `/sandbox build` and on `/reload`. The band warns **"sandbox <name>:
its image is older than its dockerfile → /sandbox build <name>"** while the
Containerfile's mtime is newer (`sandbox_stale()`, a `stat` per refresh).
`/reload` does not rebuild — moka never builds implicitly.

**Reload.** The harness remembers the active sandbox's name and file `stat`
(`sandbox_drift()`): the notice band says **"sandbox <name> changed on disk →
/reload"** (or that its file is gone). `/reload` re-resolves the active sandbox and
applies it (deferred while a response is being written). A running container keeps
its old config until stop/start. See [config.md](./config.md).

**Model notice and `instructions`.** When the active sandbox changes — and when a
conversation starts already sandboxed — the harness appends a `system` notice
`[Sandbox: <runtime>]` to history (consecutive changes collapse to the last one,
and the active notice is re-emitted after `/compact`, whose marker replaces earlier
messages). An optional `instructions` key in the sandbox file is appended verbatim
under the notice, so the model knows the environment (`/workspace`, network off,
…). The notice is a history entry, **not** the role's system prompt: the sandbox can
change mid-conversation and changing the system prompt would invalidate the
provider's prompt cache.

## Command surface (`/sandbox`)

A verb-first `Command` **tree** (registry), so dispatch and positional
completion come from the framework (see [ui.md](./ui.md)):

| Subcommand | Behavior |
|---|---|
| `/sandbox` | opens the `start` picker when a sandbox exists (like `/model`, `/role`); otherwise, and for an unknown subcommand, lists the subcommands |
| `/sandbox edit [name] [runcfg\|image]` | open that sandbox's `.toml` (`runcfg`, the default: how it runs) or its image's build file (`image`: how it is built; podman/docker only; the starter is written first when missing, and a missing `dockerfile` key is reported). No name opens a picker. Editing the build file applies nothing: the band's stale-image notice says to `/sandbox build` |
| `/sandbox path [name] [runcfg\|image]` | print (and copy) one of those files' path (defaults to the active sandbox), to edit it outside the TUI |
| `/sandbox create <name> <type> [global\|local]` | create a file from a type-specific starter (global by default), plus the starter Containerfile/Dockerfile for podman/docker, then open the `.toml` |
| `/sandbox remove <name>` | *Remove* / *Cancel* picker, then unlink the file (stops it first when active; a dockerfile next to it stays) |
| `/sandbox copy <name> <global\|local> <new-name>` | copy a sandbox into the other (or same) scope |
| `/sandbox start [name]` | activate; no name opens a picker (tagged `global`/`local`); missing image offers *Build now* / *Cancel* |
| `/sandbox restart` | re-read the active sandbox's file and start a fresh worker (podman/docker: in the shared container; a rebuilt image or changed file names a new one) from its **current** image (never rebuilds: that is `build`). Checked like `start` first (a missing runtime/image leaves the running one alone); the old worker gets `shutdown` and is waited for (its `--rm` container exits), then the new one starts on the next tool call |
| `/sandbox build <name>` | build the image in the background (a job line on the notice band: spinner, clock, latest output; the output streams to activity; does not activate). A failure posts `build <name> failed (exit N): <cause> → /sandbox edit <name> image`, the cause being the last output line mentioning an error that is not the runtime's closing summary (`_failure_line`, a heuristic), with the last 40 lines behind a click; a success posts `built <name> in 2m03s (image …)` for a few seconds |
| `/sandbox stop` | deactivate (back to in-process) |
| `/sandbox terminal` | shell inside the active sandbox (same mounts/network/limits as the tools); `exit` returns |

moka **never builds implicitly**: `start` offers, `build` is explicit. A
missing image prints the exact command; `run_args` bind sources must already
exist on the host.

## Role lock (`require_sandbox`)

A role may set `require_sandbox = true`. While it is active and no sandbox is,
the conversation is locked: `on_user_submit` refuses normal messages and
`Harness.chat()` yields an `Error`; slash commands still work so `/sandbox`
(or `/role`) can unblock. The lock is derived (`sandbox_required()`), not
stored, so activating a sandbox lifts it automatically.

## Output elision

Independent of sandboxing, `harness/elision.py` bounds oversized tool results
before they enter history (head + tail + `… N chars elided …`); the `ToolResult`
event keeps the full output for the UI. See [tools-and-permissions.md](./tools-and-permissions.md).

## Key files

`moka_code/worker.py` · `moka_code/sandbox.py` · `moka_code/projects.py` ·
`moka_code/harness/tools.py` · `moka_code/harness/harness.py` ·
`moka_code/harness/elision.py` · `moka_code/ui/commands/sandbox.py`.
