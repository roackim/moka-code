# moka_code/ui/ — Chat UI Layer

Async TUI built from scratch. Handles chat display, user input, message
actions, and slash commands. See [notes/ui.md](../notes/ui.md) for the full
architecture overview.

---

## Files

| File | Purpose |
|------|---------|
| `app.py` | `chatTUI` — main application class: single conversation, layout, compositor, session, popup overlay |
| `chat_history_panel.py` | `ChatHistoryPanel` — scrollable transcript: messages, focus, mouse selection, action hit testing |
| `chat_message.py` | `Message` — wraps content with a `MsgType`, colors, padding, and action set |
| `chat_action_handlers.py` | `ChatActionHandlers` mixin for `chatTUI` — copy/delete/edit message actions |
| `message_selection.py` | `MessageSelection` — terminal-style selection over rendered cells (anchor/head in transcript rows), copy text, highlight |
| `generation_presenter.py` | `TranscriptWriter`: harness events → transcript messages, live (`process_generation`) and on resume (`Replay`) |
| `stream_revealer.py` | `StreamRevealer` — paces streamed-text reveal (no TUI imports; time injected) |
| `status_presenter.py` | Renders agent/endpoint state into the status bar |
| `clipboard.py` | `copy_to_clipboard` (native helpers, then OSC 52); `read_clipboard` for Ctrl+V (image bytes or text) |
| `external_editor.py` | Opens files in `$VISUAL`/`$EDITOR`, suspending the TUI |
| `logging_handlers.py` | `TuiLogHandler` — routes log records to the debug panel |
| `banner.py` | `banner_lines(width)` — the startup art drawn in an empty transcript |
| `answer_split.py` | Splits a finished answer into prose / code / table segments |
| `__init__.py` | (empty) |

### Key details

- **`chatTUI`** owns one conversation: `agent`, `chat_history_panel`,
  `message_queue`, `current_generation_task`, `active_tool_messages`,
  `question_form` (the open `ask` or permission form). `switch_role(role)` applies a role via
  `agent.set_role` and emits a de-duped role-change notice. Ordinary, edited,
  retried, and resumed messages share one enqueue path.
- **Action surface**: a collapsible `ActionBar` above the input shows the
  selected message's actions, or input hints (`/`, `@`, `↑↓`) when focused.
- **Activity overlay**: `SysMsg*` is routed to the activity surface (a
  `DebugPopup`) instead of the transcript; `/activity` toggles it; `/debug` shows the log full screen.
- **Clipboard**: `ui/clipboard.py` is the single owner (native
  `xclip`/`xsel`/`wl-copy`, then OSC 52). VTE terminals ignore OSC 52.
  Reading (Ctrl+V) uses `wl-paste`, `xclip`, then `xsel`; no OSC 52 read.

---

## `commands/` (package)

Slash command system. Leaf commands are plain `async def` handlers wrapped in
`Command(...)`; subcommands are a `Command` tree (`subcommands={...}`), never a
subclass.

| File | Purpose |
|------|---------|
| `registry.py` | The single `COMMANDS` assembly point; `handle_command`, description/completion helpers |
| `base.py` | `Command`, `Param`, `ChatUIProtocol`, completion helpers (`role_*`, `prompt_*`, `theme_*`) |
| `core.py` | Core commands: help, clear, private, reload, config, edit, compact, exit, stop, shells, terminal, debug, activity |
| `conversation.py` | `/import`, `/export`, `/session` |
| `models.py` | `/model`, `/effort` (picker or direct selection) |
| `roles.py` | `/role` — `select [name]`, `edit [name]`, `create`, `path`, `remove` |
| `sandbox.py` | `/sandbox` — verb-first: `edit [name]`, `path [name]`, `create`, `copy`, `remove`, `build <name>`, `start [name]`, `restart`, `init <name> [base]`, `stop`, `terminal` |
| `diff.py` | `/diff` — picker over changed files, opens a read-only diff in `$EDITOR` |
| `prompts.py` | `/prompt` — picker over the `!prompt` files, or open/create one (`moka_code/prompts.py` is the library) |
| `themes.py` | `/theme` — `select [name]` (live-preview picker), `edit [name]`, `create`, `path`, `remove` over `themes/<name>.toml` |

Registered commands: see [notes/ui.md](../notes/ui.md#registered-commands).

- `/config <section>` opens a section file in `$EDITOR` and reloads (sections:
  `ui`, `context`, `debug`, `servers`). `/config` is a `Command` tree built by
  `config_command()` (one subcommand per `settings.CONFIG_FILES` section), so
  completion and hints come from its `params`.
- Roles, themes, prompts and sandboxes share the verbs `edit [name]` (`/role`,
  `/prompt` and `/sandbox` never create; `/theme` writes a built-in out),
  `create`, `path` and `remove` (`base.confirm_remove`: a *Remove* / *Cancel*
  picker). `/role` and `/theme` also take `select [name]`; the bare command lists
  the subcommands (`base.show_subcommands`). Their trees are built by
  `roles.role_command(reload)` / `themes.theme_command(reload)`, which the
  registry hands `reload_and_apply`. The `/cmd ` menu lists only subcommands.
- Domain modules import **only** `base`; `registry.py` is the assembler
  (enforced by `test/test_command_import_graph.py`).
- See [notes/tools-and-permissions.md](../notes/tools-and-permissions.md) for the role model and
  [notes/config.md](../notes/config.md) for themes.

---

## Subdirectories

| Directory | Purpose |
|-----------|---------|
| [tui/](./ui-tui.md) | Low-level terminal rendering engine |
