# Scripts and headless runs

Two subcommands run moka without its full-screen interface, for scripts and
for programs that drive moka:

- `moka list` prints what can be chosen.
- `moka prompt` runs one turn and exits.

Both write only their output to stdout. Notices, warnings and errors go to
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
| `sandboxes` | `scope`, `type`, `description`, `image`, `image_present` |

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
  `"type"`.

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
