# Tools and Permissions

The tool system exposes file and shell operations to the LLM agent. Every tool
call goes through the approval gate before execution.

moka implements **no sandbox policy** — there is no permission engine, no
command allowlist, no path confinement. A tool is either disabled, asks, or
auto-approves; a role's `[bash.rules]` (below) can only make a `bash` call
stricter (ask, or deny), never allow one. They are a guard-rail against
mistakes, not a boundary. Isolation is the user's choice via a
per-project sandbox (`/sandbox`, containers/bubblewrap); see
[sandbox.md](./sandbox.md), [security.md](./security.md), and
`plans/sandbox_worker.md`.

---

## Tools

Five tools, declared in `tools.py` (schemas); the first four have bodies in `worker.py`:

| Tool | Operation |
|------|-----------|
| `read` | Read all or part of a UTF-8 text file; an image file is attached |
| `write` | Create or overwrite a file |
| `edit` | Replace one exact text block in a file |
| `bash` | Run a shell command in the workspace |
| `ask` | Ask the user a question (answered by the harness, never by a transport) |

`write` and `edit` replace the file through a temporary file in the same
folder, synced and renamed over it (`worker._replace_file`): the file is the
old one or the new one, whatever stops the write. The old file's permission
bits carry over; a symlink's target is the file replaced; a non-regular file
(a device) is written in place. A file in CRLF only stays CRLF: `edit`
patches it in `\n` (as `read` shows it) and writes it back in CRLF, `write`
turns bare `\n` into CRLF; a mixed file is patched as it is.

**MCP tools.** Configured MCP servers add tools at runtime as
`<server>__<tool>`; they are ordinary `RegisteredTool`s bound to that server's
`McpTransport`, so the registry/permission/execution path is unchanged. A role
enables a server's whole tool set with one `[mcps]` line (see
[mcp.md](./mcp.md)). MCP servers run on the host, outside the sandbox.

`ask` (`harness/ask.py`) takes `question`, `options` (up to 6 suggested answers;
the user may write their own), `multiple` and a short `label`. It needs no
approval (a role's `ask` and `yes` both enable it; `no` hides it). In the tool
loop the first `ask` of a run of adjacent `ask` calls yields one
`events.Questions` holding the valid ones (an invalid one is answered with its
error instead) and waits for `Harness.answer_questions(answers)`: an
`events.Answer(choices, text)` per question id (a missing id is unanswered), or
`None` when the user dismissed the form (outcome `cancelled`). Each call is then
answered at its own place, so results stay in call order, whatever order the
user answered in. Several calls in one response are what models are trained to
send; llama.cpp's server enables them by default when the chat template
supports it, so moka sends no `parallel_tool_calls`.

`read` accepts optional `offset` (zero-based first line) and `limit` (number of
lines) values for targeted reads, `max_chars` for bounded output, and
`include_line_numbers` for stable source references when preparing an edit.
The default call remains a complete, unnumbered file read for compatibility.

**Images.** The harness adds `max_image_bytes` (`context.max_image_mb`) to every
`read` call; the model cannot set it. `worker.read` then sniffs the header and
returns a PNG/JPEG/GIF/WebP file as `{"image": {"path", "data": base64}}`
instead of text — inside the sandbox when one is active, through the same
JSONL protocol. `Harness._take_tool_image` caches the bytes
(`images.store`) and answers the call with `[image: <path>, W×H — attached]`
(or `— not attached: <reason>` when the model is known text-only or the image
is invalid). After the turn's tool results, one user entry
`{"content": "[images returned by read: …]", "images": [...], "source": "tool"}`
carries them (providers reject images in `tool` messages); `source` is not
sent, and the transcript and `/import` skip it (the `read` line shows
`image W×H`).

`bash` runs through `ShellTool`, whose `run_async` path is cancellable: `/stop`
terminates the process group (via `Harness._abort_tool_calls` →
`transport.cancel_active`; in a sandbox a `cancel` op kills that request's
command, and background commands and the worker go on). It also streams: `on_output
(stream, chunk)` forwards interim stdout/stderr, the harness emits a
`ToolOutput` event per chunk, and the UI routes them to the activity surface.
The same callback path serves in-process and sandboxed `bash`.

One call of the turn runs at a time (`Harness._running_tool`, a `RunningTool`: id, name,
args, start time, task; background commands are apart, below); a command backgrounded with `&` still holds the call
until it exits, since the pipes stay open. `Harness.cancel_tool(id)` kills just
that call (same `transport.cancel_active`) without stopping the turn: its
result becomes `outcome="cancelled"` (`cancelled by the user after Ns` plus the
output so far), the model gets `[TOOL CANCELLED] …` and is asked again. The UI
reaches it three ways: `k` (`MsgAction.KILL`) on a running bash line, `/shells`
(a picker of the running bash calls with their elapsed time, ticking each
second while open; Enter selects the call's line in the transcript,
`[^K] kill` kills it), and the status bar's `{shells}` count (Enter on it opens
`/shells`).

### Background bash

`bash` with `background: true` (the one schema addition; there is no read by
id) is approved like any call, then `Harness._start_background` starts it as a
task, keyed by call id in `Harness._background` (`RunningTool.job` = `bg1`,
`bg2`…), and answers at once: `Started in the background as bg1…` (naming the
its `timeout` when it has one: the model's, else the role's; none by default). Its output is kept in memory
(`on_output` pieces). When it ends (exit, timeout, `cancel_tool`, error),
`_background_ended` queues a note — `<system-reminder>` with id, command, how
it ended and the elided output (`[exit:N]` result, else the pieces) — and calls
`Harness.on_background_done` (set by the UI). Notes join history as
`{"role": "user", "source": "background", "label": …}` at the top of
`_agent_steps` (after steers), each yielding `events.BackgroundDone`; a final
answer with notes waiting loops once more instead of ending. Idle, the UI
queues `(None, None, [])` and `Harness.resume` runs a turn for them (also after
a turn that ended as one arrived); a turn waiting on a permission or `ask` form
takes them only after the answer. `running_tools()` lists background commands
after the turn's call (`/shells`, `{shells}`, `k`). `kill_background()` kills
them all with no notes: on exit (`chatTUI` shutdown), `/clear`
(`clear_history`) and `load_history`. In-process, a background run does not
take `ShellTool._active_proc` (cancelling its task kills its process group).

The tool *bodies* are stateless functions in `worker.py` (stdlib-only). The
`Harness` owns all state and passes a `cwd` in. The only stateful adapter is
`ShellTool`, which remembers the live process so it can be cancelled; the tool
layer never checks permissions itself — the gate decides before a tool runs.

`worker.py` also runs as a standalone script inside a container/bubblewrap:
`serve()` speaks a JSONL request/response protocol on stdin/stdout (stdout is
protocol-only). The host-side `ToolTransport` seam keeps the registry and
schemas identical whether execution is in-process or sandboxed. See
[sandbox.md](./sandbox.md).

## Tool Registry (`tools.py`)

Each tool is declared once with the `@tool` decorator, which carries its name,
OpenAI function schema, and handler:

- `ToolDefinition` / `RegisteredTool` — registry record and the bound instance
  returned to the harness.
- `get_schema()` — returns the function schema for the LLM.
- `RegisteredTool.execute()` — an async dispatcher that delegates to the bound
  `ToolTransport`.

`registered_tool_names()` is the canonical registry view: the list of tool names
a role file lists.

`ToolTransport` is the execution seam: `execute(name, args, on_output=None)`
(bash streams chunks through `on_output`) and `cancel_active(name)`;
`is_sandbox` marks a real sandbox transport (drives the role lock). `InProcessTransport` (bare mode) runs the registered
handler against one `MinimalToolset` — preferring the async handler so shell
commands stay cancellable. `create_toolset(workspace_path, transport=None)` —
factory that builds an `InProcessTransport` when none is given. Registers
`read`, `write`, `edit`, `bash`, `ask` (whose handler only raises: the harness
answers it before any transport).

## Approval Flow

```
LLM generates tool call
        ↓
Harness._execute_tool_calls()
        ↓
PermissionGate.decide(tool, args)         ← the single decision point
        ↓
  role's per-tool value: no → deny · ask → prompt · yes → allow
  bash only: a [bash.rules] deny match → deny; else an ask match → prompt
        ↓
  deny → blocked, the reason returned to the LLM
  ask  → UI shows permission prompt, awaits (allowed, message)
  allow→ RegisteredTool.execute(args) → transport
        ↓
result appended to conversation history
```

What the model reads when a call is not simply run (2026-11-30):

| Case | Tool result |
|---|---|
| a deny rule | `[TOOL DENIED] Blocked by user rule DENY "<pattern>".` |
| the user denies | `[TOOL DENIED] Denied by the user.` (`+ User message: <message>`) |
| the user allows with a message | `[TOOL APPROVED] Approved by the user. User message: <message>`, a blank line, the output |
| a tool set to `no` | `[TOOL DENIED] The tool "<name>" is disabled for this role.` |

A plain approval adds nothing. The history entry keeps `rule` (only a deny
rule's) and `message` for the transcript (`denied · rule …`, `✎ <message>`).

### Bash rules (`[bash.rules]`)

```toml
[tools]
bash = "yes"

[bash.rules]
ask  = ["git push"]
deny = ["git push *--force*", "rm -rf /"]
```

- Rules only escalate: deny > ask > the role's `bash` value. There is no
  allow list on purpose: a pattern that matched too much would run what was
  never approved, while an ask/deny that misses only falls back to the role.
- A pattern is a glob (`*` `?` `[...]`, `*` crossing spaces) found **anywhere**
  in the command, at word boundaries (`[\w-]`); a `*` at an edge lifts that
  boundary. Commands and patterns are normalized first (quotes dropped,
  whitespace collapsed). Nothing is split, so `cd x && git push`,
  `bash -c "git push"`, `sudo git push` and `$(git push)` all match; a false
  positive costs one prompt or denial (`permissions.matching_rule`).
- With `bash = "ask"` the ask list changes nothing; with `bash = "no"` no rule
  does, and `validate_roles` reports it. Other keys in `[bash]` /
  `[bash.rules]`, and non-string entries, are load errors.
- The permission form names the ask rule (`asked by rule: …`).
- New role files carry a commented example section (`_bash_rules_section_lines`);
  startup adds it to an existing file with no `[bash.rules]` line, set or
  commented (`_migrate_role_file`), once.

## Roles (`roles.py`, `permissions.py`)

`Role` is the single source of truth for a conversation's enabled tools and
per-tool approval setting:

- Each tool is exactly one of `no` / `ask` / `yes`:
  - `no` — disabled; **not put in `tool_schemas`**, so the model never sees it.
  - `ask` — enabled; the harness prompts before the call.
  - `yes` — enabled; runs without prompting.
- There is no `deny`: a tool you would always deny is simply `no`.
- `enabled_tool_names()` returns every value except `no`; `permission_for(name)`
  returns the raw value.

`PermissionGate` (`permissions.py`) maps the value to the harness decision
(`allow` / `ask` / `deny`), builds the prompt (`build_prompt()`), and owns the
async queue the UI uses to deliver the user's answer on the `ask` path.

### Role files

One file per role at `<config>/roles/<name>.toml`. The file name is the role
name; the body is `description` / `prompt` / technical scalars, then a
`[tools]` table with one `<tool> = "no" | "ask" | "yes"` entry per built-in
tool and a `[mcps]` table with one line per configured MCP server (unset = no).
The file lists every available built-in tool so the user can comment/uncomment
or edit values — the "all options visible" style of `servers.toml`. Old flat
role files are migrated on startup.

Built-in roles (`agent`, `chat`) are seeded as files on first run (an empty
roles folder) by `ensure_roles_dir()`. A role is its file: there is no code
fallback, so deleting `agent.toml` never brings the permissive built-in back.
The running conversation keeps its role in memory and the notice band warns when
the file is gone or changed. `ensure_role_file(name)` writes a template from the
registry (all tools `no`) when the file is missing; `delete_role(name)` unlinks
the file, refusing to remove the last role.

`ensure_roles_dir()` also migrates retired tool keys in existing role files,
preserving comments and everything else: `patch → edit`, `run_command → bash`,
and the removed `subagent` / `wait_for_subagents` keys are dropped. The same
aliases are applied on load, so an unmigrated file still round-trips. A
registered tool a file does not list (e.g. `ask`, added 2026-10-29) is inserted
as `"no"` after the last tool line, aligned with it: an upgrade never enables a
tool.

Unknown tool names and values other than `no`/`ask`/`yes` are reported as
`roles/<name>.toml: ...` by `validate_roles()`, surfaced by `/reload` and
`/role edit`.

### Command surface

| Command | Behavior |
|---------|----------|
| `/role` | list the subcommands (the `/role ` menu lists only the verbs) |
| `/role select [name]` | switch the active role; no name opens a picker, the active one marked |
| `/role edit [name]` | open an existing role's file in `$EDITOR`, reload; no name opens a picker; never creates |
| `/role create <name>` | write a starter file, open it, reload (refuses an existing name) |
| `/role path [name]` | print (and copy) the file path; defaults to the active role |
| `/role remove <name>` | *Remove* / *Cancel* picker, then unlink (at least one role must remain) |

## Edit Tool (`worker.py`)

The `edit` tool takes `path` + `search` + `replace`; it assembles an
aider-style search/replace block internally:
```
<<<<<<< SEARCH
old content
=======
new content
>>>>>>> REPLACE
```

`parse_patch()` extracts the block and `apply_patch()` applies it with a
3-mode cascade: exact → whitespace-normalized → indentation-normalized. It fails
if the `SEARCH` block is not found or is ambiguous. Both functions (and
`PatchBlock` / `PatchParseError`) now live in `worker.py`, folded from the
deleted `harness/patch_parser.py`.
