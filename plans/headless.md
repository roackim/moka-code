# Headless moka

Agreed in discussion, 2026-12-02. Direction, not state.

Goal: moka usable without the TUI (the full-screen terminal UI), from scripts
and from a meta harness (a Codex / T3-style program driving several moka runs).
Headless means plain stdout / stderr, no TUI: nothing redraws, nothing waits on
a key.

Two phases, each useful on its own:

1. `moka list` — show what can be chosen (models, efforts, roles, sandboxes).
2. `moka prompt` — run one turn headless and exit.

A long-lived `moka serve` (JSONL over stdio, several conversations, approvals
answered by the driver) is a possible phase 3 for a GUI; not designed here.
Phases 1–2 should not block it (see "Shared groundwork").

---

## Facts this rests on (checked in the code, 2026-12-02)

- **Conversation file** (`harness/sessions.py`): `{"role", "model", "title",
  "history"}` — what `/export` writes, `/import` reads, and every saved session
  is. `/import` applies the file's role. `/export` embeds images; sessions keep
  references to the image cache.
- **Models are discovered live**: `refresh_catalog()` calls `GET /models` on
  each server (8 s timeout per server), in memory only, never persisted. A model
  is identified by **server + model id**; ids can contain `/`
  (e.g. OpenRouter's `anthropic/…`), so `server/model` is ambiguous.
- **Efforts** come from the catalog per model (`ModelInfo.efforts`); the chosen
  one is saved per server per model in `state.toml` (`/effort`).
- **Last choices** (`last_server`, `last_model`, effort, `last_role`) live in
  `state.toml`; the active sandbox per project in `projects/…/project.toml`.
- The workspace is the current directory (`os.getcwd()` in `main.py`).

---

## Phase 1 — `moka list`

```
moka list servers
moka list models    [--server NAME]
moka list efforts   [--server NAME] [--model ID]
moka list roles
moka list sandboxes
```

- **Plain output** (default): one name per line, pipeable; each line is a valid
  value for the matching `moka prompt` flag. No default marker (it would break piping);
  the default is shown only in `--json`.
- **`--json`**: one array with details and a `default: true` on the current
  default.
  - server: name, reachable or the failure.
  - model: server, id, context window, images, efforts.
  - effort: level names for the model.
  - role: name, description, tools (`no`/`ask`/`yes`), `require_sandbox`.
  - sandbox: name, scope (global / project), type, image, image present.
- `list models` without `--server` lists every server's models (parallel, as
  `refresh_catalog` does). An unreachable server: its failure on stderr, the
  others still listed, exit 0 if at least one answered.
- `list efforts` without flags: the default model's efforts.
- `list sandboxes` lists for the current directory's project (global + local);
  the active one is `default: true` in `--json` only.
- **Read-only**: never starts a container, builds an image, or writes state.

Exit codes: 0 ok, 1 nothing could be listed (e.g. every server down), 2 usage /
config error.

---

## Phase 2 — `moka prompt`

```
moka prompt "task" [--load FILE] [--save FILE] [--print final|all|events]
                   [--server NAME] [--model ID] [--effort LEVEL]
                   [--role NAME] [--sandbox NAME | --no-sandbox]
```

### Choices (server, model, effort, role, sandbox)

Resolved in this order; the first that gives a value wins:

1. the flag;
2. the `--load` file's `role`, only when `--role` is not given (`--role`
   always overrides it; the file's `model` is never used);
3. the interactive defaults: `state.toml`'s last server / model / effort /
   role, the project's active sandbox.

- **Server and model:**
  - `--model ID` alone: the last server, if it lists ID; otherwise the first
    reachable server that lists it, named on stderr. No server lists it:
    exit 2. (Same id on two servers is an edge case for now; `--server`
    settles it.)
  - `--server NAME` alone: the last model, if NAME lists it; otherwise exit 2,
    `pass --model ID`.
  - Effort: `--effort`, else the one saved for that server + model in
    `state.toml`, else the model's default.

- **Nothing is written back** to `state.toml` or `project.toml`: a headless run
  never changes what the TUI opens with.
- **A name that does not exist is an error** (exit 2), wherever it comes from:
  flag, `--load` file or `state.toml`. Never a fallback (the only exception
  is `--model` alone picking its server, above) — headless, no one
  would see the warning, and a fallback role may allow more than the one asked
  for. The stderr line names what is missing and the flag that fixes it
  (`unknown role "reviewer" (from run.json); pass --role NAME`). Applies to
  server, model, effort, role and sandbox.
- Names are the ones `moka list` prints.
- `--no-sandbox` runs on the host; still refused when the role has
  `require_sandbox = true` (the role file always wins).
- Roles and sandboxes come from their files only (`roles/*.toml`,
  `sandboxes/*.toml`): flags pick by name, no inline config. A driver needing a
  custom role writes a role file.

### Conversation file

- `--load FILE`: start from the conversation in FILE (the conversation file
  format above). Read only: FILE is never written by `--load`. FILE must
  exist: a missing or unreadable one is exit 2.
- `--save FILE`: write the conversation after the run to FILE (atomically, as
  `sessions.write` does); created or overwritten. It may be the same path as
  `--load`.
- No `--load`: start empty. No `--save`: nothing is kept; a headless run is
  never saved as a project session (2026-12-03).

```
moka prompt "task" --save run.json                       # new
moka prompt "next" --load run.json --save run.json       # continue in place
moka prompt "try B" --load run.json --save branch.json   # fork
moka prompt "what if" --load run.json                    # try; run.json unchanged
```

- Written with the role and model actually used, images embedded (like
  `/export`), so the file is portable and opens in the TUI with `/import`.

### Output

- `--print final` (default): every message the model writes this run, as
  plain text, in order. No thinking, no tool calls, no tool results.
- `--print all`: also thinking and tool calls / results, as readable text.
  The model's messages stay untagged (so `final` is `all` minus the tagged
  blocks); other blocks get a tag line; blank lines between blocks; nothing
  elided; no colors:

  ```
  I'll check the tests first.

  [thinking]
  The failure is probably in…

  [bash] pytest -x test/test_sessions.py
  [bash → exit 1]
  FAILED test/test_sessions.py::test_read …

  Fixed: the reader now accepts…
  ```

  A tool call shows its main argument (bash: the command; read / write /
  edit: the path); other tools their arguments as compact JSON.
- `--print events`: the event stream as JSONL (one versioned object per
  harness event), for a driver showing progress live.
- stdout carries only the chosen output; notices, warnings and errors go
  to stderr.

### Behavior without a person

- A tool set to `ask` is denied, with a note to the model that no one can
  approve in headless mode. The `ask` tool is hidden.
- Background bash: wait for its notes (they continue the turn as in the TUI),
  then kill anything left before exit.
- Ctrl-C / SIGTERM: stop the turn, kill commands, still write the `--save`
  file, exit 130 / 143.

### Exit codes

- 0: the turn finished.
- 1: the turn failed (server error, context overflow after compaction, …).
- 2: setup error before any request — unknown server / model / effort / role /
  sandbox (from any source), missing image (moka never builds implicitly), role
  needs a sandbox, missing or unreadable `--load`.

---

## Shared groundwork

- **One startup function** out of `main.py`'s TUI path: config migration and
  sync, seeding, reload, choice resolution, harness building. The TUI, `list`,
  `prompt` (and a later `serve`) call it; the TUI-only parts stay in `main.py`.
- **Event serializer** in the harness (no `ui/` import): each
  `harness/events.py` event → one JSON object with a schema version field. Used
  by `--print events`, later by `serve`, and by tests. Decide the version field
  from day one.
- **Model choice by server + id** everywhere (`--server` / `--model`), never a
  joined string.
