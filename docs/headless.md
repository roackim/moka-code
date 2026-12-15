# Scripts and headless runs

These subcommands run moka without its full-screen interface, for scripts and
for programs that drive moka:

- `moka list` prints what can be chosen.
- `moka prompt` runs one turn and exits.
- `moka serve` runs one conversation that another program drives.
- `moka replay` prints a conversation file as the events `serve` sends.
- `moka check` reports what is wrong in the config.
- `moka schema` prints what the config takes, and its defaults.

They write only their output to stdout. Notices, warnings and errors go to
stderr, each line starting with `moka:`.

## moka list

```text
moka list servers
moka list models    [--server NAME]
moka list efforts   [--server NAME] [--model ID]
moka list roles
moka list sandboxes
```

Each line is one name, and each name is a value the matching `moka prompt`
flag accepts. Add `--json` for details: an array of objects with a `name`
and `default: true` on the current choice.

| List | `--json` adds |
|---|---|
| `servers` | `type`, `reachable`, `error` (asks each server) |
| `models` | `server`, `context_window`, `images`, `efforts` |
| `efforts` | the levels of the model `moka prompt` would use |
| `roles` | `description`, `tools`, `mcps`, `require_sandbox` |
| `sandboxes` | `scope`, `type`, `description`, `image`, `image_present`, `image_size` (bytes), `image_created` (epoch seconds), `build_stale` (its build file changed since the image was built) |

`list models` asks every server (or the one `--server` names) for its
models. A server that does not answer is reported on stderr and the others
are still listed. `list sandboxes` lists the sandboxes of the current
directory's project.

Exit codes: 0 listed, 1 nothing could be listed (every server down, no role
loads), 2 a wrong flag or name.

## moka prompt

```text
moka prompt "task" [--load FILE] [--save FILE] [--print final|all|events]
                   [--server NAME] [--model ID] [--effort LEVEL]
                   [--role NAME] [--sandbox NAME | --no-sandbox]
```

The workspace is the current directory, as in the interface.

### What it uses

Each choice comes from its flag; without one:

- **role**: the `--load` file's role, else the role you used last, else
  `agent`;
- **server and model**: the ones you used last. `--model` alone uses the
  last server if it lists that model, else the first server that does (named
  on stderr). `--server` alone uses that server's last model;
- **effort**: the one you chose for that model, else the model's default;
- **sandbox**: the project's active sandbox. `--no-sandbox` runs tools on
  the host, refused when the role has `require_sandbox = true`.

A name that does not exist is an error (exit 2), wherever it comes from: a
flag, the `--load` file or your last choices. moka never picks another one
in its place: no one would see the warning, and another role may allow more.
The error names the flag that fixes it:

```text
moka: unknown role "reviewer" (from run.json); pass --role NAME
```

A run changes none of your last choices: the interface opens as before.

### Conversation files

`--load FILE` starts from a saved conversation (an `/export` file, or one
`--save` wrote). It only reads FILE. `--save FILE` writes the conversation
after the run, images included; it may be the same path:

```text
moka prompt "task" --save run.json                       # new
moka prompt "next" --load run.json --save run.json       # continue in place
moka prompt "try B" --load run.json --save branch.json   # fork
moka prompt "what if" --load run.json                    # try; run.json unchanged
```

Without `--save` nothing is kept: a headless run is never saved as a
session of the project. These files open in the interface with `/import`.

### Output

- `--print final` (default): every message the model writes, in order.
  No thinking, no tool calls.
- `--print all`: also thinking, tool calls and their results, each under a
  tag line, nothing shortened:

  ```text
  I'll check the tests first.

  [thinking]
  The failure is probably in…

  [bash] pytest -x test/test_sessions.py
  [bash → exit 1]
  [stdout]
  FAILED test/test_sessions.py::test_read …

  Fixed: the reader now accepts…
  ```

- `--print events`: one JSON object per line for each event of the turn,
  for a program showing progress. Each has `"v"` (the format version) and
  `"type"`. The first is `Ready` (what the run uses, see `moka serve`); each
  turn ends with `TurnEnded`.

### No one to ask

- A tool the role sets to `ask` is denied, and the model is told that no
  one can approve it. The `ask` tool is not offered.
- Background commands are waited for; their output continues the turn as
  in the interface.
- Ctrl-C or SIGTERM stops the turn and its commands, still saves the
  conversation, and exits 130 or 143.

Exit codes: 0 the turn finished, 1 it failed (a server error, a full
context), 2 nothing was sent (an unknown name, a missing `--load` file, a
sandbox image that is not built, a role that needs a sandbox).

## moka serve

```text
moka serve [--load FILE] [--save FILE]
           [--server NAME] [--model ID] [--effort LEVEL]
           [--role NAME] [--sandbox NAME | --no-sandbox]
```

One conversation for another program (a GUI, a supervisor): it reads
commands on stdin and writes responses and events on stdout, one JSON-RPC
2.0 message per line, until stdin closes. The flags, their choices and
their errors are those of `moka prompt`; role, model and sandbox stay fixed
for the process (to change one, end it and start `moka serve --load FILE`
with other flags).

Commands (a response comes when the command is accepted, not when the turn
ends):

| Method | Params | Does |
|---|---|---|
| `prompt` | `text` | Starts a turn. During one, joins it at the next tool boundary (`"steered": true`); one the turn ends without taking becomes the next turn. |
| `stop` | | Stops the running turn. |
| `approve` | `id` | Runs the tool call that waits for approval (a tool set to `ask`). |
| `deny` | `id`, optional `reason` | Refuses it; the reason reaches the model. |
| `answer` | `answers`: `{question id: {"choices": [...], "text": "..."}}`, or `null` to dismiss | Answers the `ask` tool's questions. |
| `kill` | `id` | Kills one running tool call or background command; the turn carries on. |

```text
→ {"jsonrpc": "2.0", "id": 1, "method": "prompt", "params": {"text": "Fix the tests"}}
← {"jsonrpc": "2.0", "method": "event", "params": {"v": 1, "type": "Ready", …}}
← {"jsonrpc": "2.0", "id": 1, "result": {"steered": false}}
← {"jsonrpc": "2.0", "method": "event", "params": {"v": 1, "type": "Token", "text": "I'll"}}
…
← {"jsonrpc": "2.0", "method": "event", "params": {"v": 1, "type": "TurnEnded", "outcome": "done"}}
```

- The first event is `Ready`: the protocol version, moka's version, the
  server, model, effort, role and sandbox in use, the tools offered, and the
  loaded conversation (`history`).
- Every turn ends with `TurnEnded`: `outcome` is `done`, `failed` or
  `stopped`. A failed turn does not end the process.
- Nothing waits with a time limit: a `PermissionRequest` (with `"auto":
  false`) waits for `approve` / `deny`, `Questions` waits for `answer`.
- A turn can start without a prompt: a background command that ends while
  nothing runs starts one, as in the interface.
- An error response has `code` -32700 (not JSON), -32600 (not a request),
  -32601 (unknown method), -32602 (bad params) or 1 (not possible now:
  nothing to approve, nothing running).

`--save` is written at each step (your message, each model reply, each tool
call started and answered), after every turn and when the process ends. A
call running when the process dies is saved answered as interrupted, so
`resume` does not run it again. Closing stdin
stops the turn, kills its commands, saves and exits 0; SIGINT / SIGTERM do
the same and exit 130 / 143. stdin must be a pipe: a file would end at once.

## moka replay

```text
moka replay FILE
```

Prints a conversation file (`--save`'s, or an `/export`) as the events
`moka serve` sends live, one JSON object a line, as `--print events`: a
program draws a past conversation with the code that draws a live one.
Each user message is a `UserMessage` (`message_id`, `text`, and its
`images`: `n`, `name`, `mime`, the base64 `data` the file kept) followed by
its `Start`; each reply the events that drew it, its tool calls approved
(`"auto": true`); each turn ends with `TurnEnded`. A compaction comes where
it happened live. The last line is `ContextEstimate` (`tokens`: the next
request's size, estimated from the last compaction on; a file keeps no
usage). Nothing is loaded or written. Exit 2: not a conversation file;
3: no such file.

## moka check

```text
moka check [--json]
```

Prepares the config as every command does, then prints one line per
problem. `--json` prints `{"ok", "notes", "problems"}`, each problem
`{"file", "section", "message"}`: `file` relative to the config folder
(null when no file is to blame), `section` the table it is about
(`servers.<name>`; null when none). Exit 0: none, 1: some, 2: setup error.

## moka schema

```text
moka schema [--pretty]
```

Prints, as one JSON object, what moka's config takes, for a program that
edits it: `servers` (each type, its label, its `fixed_url` or
`default_url`), `tools` (the built-in tools, in order), `role` (a role's
defaults), `context` (`context.toml`'s keys and defaults), `sandbox`
(`types`, the `name` pattern, the default `image`), `images` (the image
types a message takes).
