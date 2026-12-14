# moka serve

Agreed in discussion, 2026-12-03. Direction, not state.

One conversation per process, driven over stdin / stdout by another program
(the meta harness's daemon, a script). It is `moka prompt` in a loop: the
same flags, choices, errors and event JSON (see [headless.md](headless.md)),
with commands read from stdin until it closes.

moka never knows who drives it. Several conversations = several processes;
the driver multiplexes, numbers events (`seq`) and tags them (session, host).
The conversation file (`--save`) is the only record: the driver keeps no log
of its own and draws a past conversation from that file.

---

## Starting

```
moka serve [--load FILE] [--save FILE]
           [--server NAME] [--model ID] [--effort LEVEL]
           [--role NAME] [--sandbox NAME | --no-sandbox]
```

- Same resolution and errors as `moka prompt`: an unknown name from any
  source is exit 2 with a stderr line, before any protocol traffic.
- The workspace is the current directory (the driver starts it in the
  worktree).
- Role, model and sandbox are fixed for the process. To change one, the
  driver ends the process and starts `moka serve --load FILE` with new flags
  (background commands die with it; accepted).

## Wire format

Newline-delimited JSON-RPC 2.0 on stdio. stdout carries the protocol only;
logs and notices go to stderr.

- **Command** (driver → moka): a request with an `id`.
  `{"jsonrpc": "2.0", "id": 1, "method": "prompt", "params": {"text": "…"}}`
- **Response**: when the command is accepted, not when the turn ends.
  `{"jsonrpc": "2.0", "id": 1, "result": {…}}` or
  `{"jsonrpc": "2.0", "id": 1, "error": {"code": …, "message": "…"}}`
  Codes: -32700 not JSON, -32600 not a request, -32601 unknown method,
  -32602 bad params, 1 refused now (e.g. nothing to approve).
- **Event** (moka → driver): a notification carrying `events.to_json`.
  `{"jsonrpc": "2.0", "method": "event", "params": {"v": 1, "type": "Token", …}}`

## Commands

| Method | Params | Does |
|---|---|---|
| `prompt` | `text`, optional `images`: `[{n, data (base64), name?}]` | Images are stored as a TUI paste (within `context.max_image_mb`) and attached when their `[image #n]` marker is in the text. Starts a turn; while one runs, steers into it (joins at the next tool boundary). Result: `{"steered": bool}`. A steer the turn ends before taking becomes the next turn. |
| `stop` | — | Stops the running turn (as Ctrl-C in the TUI). Result: `{"stopped": bool}`. |
| `answer` | `answers`: `{question id: {"choices": [...], "text": "…"}}`, or `null` to dismiss | Answers the waiting `Questions` (the `ask` tool). Error 1 if none waits. |
| `approve` | `id` (tool call id) | Approves the waiting `PermissionRequest`. Error 1 if that call does not wait. |
| `deny` | `id`, optional `reason` | Denies it; the reason reaches the model. |
| `kill` | `id` | Kills one running tool call or background command; the turn carries on. Error 1 if not running. |
| `rewind` | `id` (history entry), or `call` (tool call id) | Between turns: cuts the history from entry `id` on (an edited message is then sent with `prompt`), or from the result of tool call `call` on (run it again with `resume`). A compaction still in effect keeps its marker. Saved at once. Error 1 while a turn runs or when there is no such entry. |
| `resume` | — | Starts a turn that carries on from the history as it is: its unanswered tool calls run again (an `ask` asks again, a tool set to `ask` waits for approval again), then the loop. Error 1 while a turn runs. |
| `compact` | — | Compacts the history now, as `/compact`: between turns, run as a turn (`CompactionStarted`, `CompactionText`…, `Compacted` with the estimated `tokens` after it, then `TurnEnded`; saved after it; `stop` cancels it). Nothing to compact: a `Notice` instead; the summary request failing: `CompactionFailed`, the history unchanged. Error 1 while a turn runs. |
| `files` | — | The files and folders the TUI's `@` picker lists (`Harness.list_files_and_folders`, bounded by the context settings). Result: `{"files": [...]}`. Answered during a turn too. |

No timeout on `approve` / `answer`: the turn waits for the driver.

## Events

The harness events (`harness/events.py`, `to_json`), plus two sent by the
driver loop shared with `moka prompt`:

- **`Ready`**, first, once: `protocol` (1), `moka` (version), `server`,
  `model`, `effort`, `role`, `sandbox` (null: host), `tools` (names offered),
  `history` (the loaded conversation's entries, `[]` when none).
- **`TurnEnded`**, after every turn: `outcome` = `done` | `failed` |
  `stopped`. The harness's own `Done` is not sent on every path (a failed
  turn ends with `Error`), so this is the event a driver waits for.

A `ToolResult` with an `image` (a `read` of an image file) carries its
bytes too, as `image.data` (base64): the driver may run elsewhere.

A turn can start without a `prompt`: a background command that ends while
idle starts one (its `BackgroundDone` comes first), as in the TUI.

A background command (`bash` with `background: true`) is told as it goes,
between turns too: its output as `ToolOutput` events with its call's `id`,
and its end at once as **`BackgroundEnded`**: `id`, `job` (`bg1`…),
`outcome` = `done` | `failed` | `killed`, `how` (in words), `seconds`,
`code` (when it exited). Its note joins the conversation later, at the
next step, as `BackgroundDone`. `kill` with its call's `id` stops it.

## Saving

`--save FILE` is written at each step (a history entry added, a tool call
started), after every turn and on exit (atomically, images embedded). Without
`--save` nothing is kept. A crashed process loses at most the model reply
streaming; a tool call running then is saved answered as interrupted
(`Harness.saved_history`), so `resume` does not run it again. The driver
restarts it with `--load FILE`.

## Ending

- stdin closes (EOF): stop the turn, kill commands, save, exit 0. So stdin
  must be a pipe (or a terminal): a file would end at once, and is refused
  (exit 2).
- SIGTERM / SIGINT: the same, exit 143 / 130.
- A failed turn does not end the process; it emits `TurnEnded` `failed` and
  waits for the next command.

---

## One core for prompt and serve

`moka prompt` becomes "serve with one scripted prompt": the same driver
loop, with

- asks answered by moka itself (a tool set to `ask` denied with a note, the
  `ask` tool hidden), since no one can answer;
- the end after the prompt's turn and the turns its background commands
  start;
- events printed per `--print` instead of as JSON-RPC.

The loop: run a turn when a prompt is queued, or a background note waits;
route events to the output; between turns, wait for a command or a
background command to end. `moka prompt`'s exit codes and output do not
change.
