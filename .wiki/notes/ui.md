# UI Architecture

Moka's TUI is built from scratch — no curses, no third-party TUI framework. It owns the full rendering pipeline.

---

## Layer Stack

```
chatTUI (app.py)
  └─ Compositor (tui/compositor.py)       ← render loop, FPS throttle, ui.app_global_padding
       ├─ ChatScreen → AppScaffold (tui/chat_screen.py, tui/scaffold.py)
       │    ├─ top:    NoticeBand         ← what needs fixing now (0..ui.notice_lines rows)
       │    ├─ body:   Hsplit [Fill, Content, Content]
       │    │    ├─ ChatHistoryPanel      ← scrollable transcript
       │    │    ├─ ActionBar             ← 0 rows, or 2 (pad + actions/hint)
       │    │    └─ Box(lines_only) ⊃ InputComponent  ← multi-line editor
       │    └─ bottom: StatusBar          ← one line, the ui.status_bar template
       └─ Overlays (floating, on top)
            ├─ SelectionMenu              ← completion menus, above the input box
            ├─ SearchModal                ← pickers
            ├─ Popup                      ← /help, /debug (full screen)
            ├─ DebugPopup                 ← /activity
            └─ ThemePreview               ← palette strip while picking a theme
```

`AppScaffold` sizes `top` and `bottom` by `get_preferred_height()`; the body
gets the rest.

Typed event dataclasses are defined in `tui/events.py`. Shared focus ownership
is provided by `tui/focus.py`.
`FocusScope` provides modal focus boundaries. `EventRouter` dispatches keyboard
events to the active focus target after application policy handling.
`EventRouter` provides overlay-priority dispatch and layout-based mouse
hit-testing for compositor input.
Keyboard input is normalized to string-compatible `KeyEvent` objects at the
terminal boundary, and terminal resize notifications are dispatched as
`ResizeEvent` objects.
The application-level input/history focus state is backed by `FocusScope`; its
domain-specific Up/Down and inline-editing rules remain in `chatTUI`.

There is one conversation per process: the app owns its runtime agent, history
panel, queue, worker, and conversation-local tool/permission state. Slash
commands use one application-level worker and remain responsive while
conversation generation is running.

## Startup banner (`ui/banner.py`)

An empty transcript shows the moka art (letters + cup), centered and drawn by
`ChatHistoryPanel._render_banner` — not a message, so it never enters history
or exports; it disappears with the first message and returns after `/clear`.
`banner_lines(width)` degrades: letters + cup (70 cols), letters only (46), the
plain name, nothing. It is drawn in the normal text color (`theme.DEFAULT`).
`show_banner = false` in `ui.toml` turns it off.

## Status Bar

The chat workspace includes a one-line `StatusBar` drawn from one template,
`ui.status_bar` (`bars.render_template`); the default is

```toml
status_bar = "[{spinner} ]{model}[:{effort}][  mode:{role}][  ctx {context}][  {cost}] | [  shells:{shells}][  sandbox:{sandbox}]"
```

drawn as `qwen3:high  mode:agent  ctx 12.4k/32k  $0.12`, with `  shells:1  sandbox:none` right-aligned.

- `{name}` is a value (`settings.STATUS_BAR_VALUES`, filled by
  `status_presenter._set_fields`): `endpoint`, `model`, `effort`, `role`,
  `context` (`12.4k/32k`, `~` while estimated), `cost`, `shells` (bash calls
  running, background ones included, empty when none; `Harness.running_tools`; named `running` until
  2026-11-02, the old name is a load error giving the new one), `sandbox`, `state`,
  `workspace`, `spinner` (a frame while the server is checked).
- `[ … ]` is a group: left out when a value directly in it is empty (a nested
  group can go on its own), so a separator belongs inside it. A group is drawn
  whole in the color of its first colored value; outside groups a value has its
  own color and text the bar's.
- A top-level `|` right-aligns what follows; the right part is dropped first
  when the bar is too narrow. An unbalanced bracket is text (and a load error).

`cost` (`$0.12`, rounded to the cent, from `Harness.conversation_cost`) is empty
until the provider reports a cost (`TokenUsage.cost`, e.g. OpenRouter's
`usage.cost`; `/compact`'s request counts too). It is per conversation: `/clear`
and `/import` (`Harness.load_history`) start it over.

Colors: `spinner`/`endpoint`/`model`/`effort` follow the server's connection
state (green ok, orange checking, red on error); `context` how full the window
is (green below 33%, orange below 66%, red above); `sandbox` is green
(`ui.sandbox_active_color`) when a sandbox is active and orange
(`ui.sandbox_inactive_color`) when tools run unsandboxed (never empty: `none`).
Provider-reported prompt usage replaces the context estimate after a response
supplies authoritative usage data.

Keyboard focus: the status bar is the third app focus target (`_FOCUS_IDS`:
input, history, status). ↓ on the input's last line
(`InputComponent.is_cursor_on_last_line`) focuses it when it shows a value of
`app.STATUS_PICKERS` (`model`, `effort`, `role`, `sandbox`, `shells`); that value is drawn inverted
(`StatusBar.focused_value`; template runs carry their value name, and a `[ … ]` group's text
carries its first value's, so the whole block inverts and is clickable, minus the spaces at its edges). ←/→ move
between those values in screen order, Enter sends `/model`, `/effort`, `/role select`,
`/sandbox` or `/shells` (their pickers) and returns to the input, ↑/Esc return to it, any other key is
typed into it. A click on the bar focuses it on the value under the pointer
(`StatusBar.value_at`); a click on the value already focused opens it, like Enter. The action line reads `←→ field · [ENTER] open · [ESC] back`.

The `role` value reflects the active conversation role and is refreshed
whenever the role changes (via `/role select <name>` or a conversation import that
applies a saved role). A role file's `color` (palette name or `#rrggbb`) colors
this field and the focused input bars (`chatTUI._input_box_fg`); without one they
keep `DEFAULT` / `USER`. The seeded `agent` is `WARNING`, `chat` is `SUCCESS`.
`switch_role` marks the input box changed so the bars recolor at once.

## Sessions (`harness/sessions.py`)

The conversation file format (`{"role", "model", "history"}`, written
atomically) is shared by `/export`, `/import` and autosave
(`sessions.write` / `sessions.read`). Sessions are saved per project in
`$XDG_STATE_HOME/moka/sessions/<dir name>-<path hash>/<timestamp>-<rand>.json`
(state, not cache — they are user data):

- `chatTUI.session_path` is where the current conversation is saved;
  `new_session()` picks a fresh path at startup, `/clear` and `/import` (the
  previous file stays).
- `save_session()` runs at each step (`Harness.on_change`: an entry added, a
  tool call started; it writes `Harness.saved_history()`, where a running call
  is answered as interrupted), after every generation (worker `finally`) and
  on exit; it skips an empty history and keeps the `context.sessions` most
  recent (default 10; `0` = never saved) via `sessions.prune`, at turn ends
  only. Image references are
  saved as references (`/export` embeds them).
- `/session` opens the search picker (this project's sessions, newest first;
  the current one, once saved, tagged `active`; row = the session's `title`,
  else its first user question, description = age · messages · model). Enter runs
  `load_conversation` (shared with `/import`) and sets `session_path` to that
  file, so a resumed session keeps writing to it; Enter on the active one does
  nothing. Refused while a response is
  generating. Its action row: `[^R] rename` puts the title in the input box
  (`chatTUI.prompt_text`: Enter saves it with `sessions.rename`, empty removes
  it, Esc cancels; the draft comes back; the action line's italic label reads
  `Renaming session`) and reopens the list; `[^D] delete`
  deletes the file at once (no confirmation) and the list stays open; the
  active session is never deleted (a flash says so).
- The title is `chatTUI.session_title` (read by `load_conversation`, cleared by
  `new_session`, kept by `/import`), written by `save_session` and `/export`.
- **One renderer** (2026-11-30). A loaded conversation is drawn by the same
  `generation_presenter.TranscriptWriter` that draws a live turn:
  `conversation._rebuild_ui_from_history` adds user messages, system notices
  and compaction lines itself and hands each assistant entry to
  `generation_presenter.Replay`, which feeds the writer the events
  `sessions.turn_events` rebuilds (`Start`, `Reasoning` with its `seconds`,
  `Token`, then per call `ToolCall`, `PermissionRequest(auto=True, diff)`,
  `ToolResult(outcome, output, answer)`). For that, history keeps what the
  transcript needs beside what the model reads, outside `_API_FIELDS` (never
  sent): a tool entry's `outcome` (`completed`, `denied`, `cancelled`,
  `error`, `stopped` for a call a stop answered), `diff` (an `edit`'s),
  `answer` (an `ask`'s `{choices, text}`), `rule` (the deny rule that blocked
  it), `message` (what the user wrote in the permission form) and `output` (the transcript's
  short text when it differs from the model's, e.g. `Invalid JSON …`; never a
  completed call's full output, so `o` shows the elided copy after resume);
  an assistant entry's `thought_seconds` (request → first answer or tool-call
  chunk; written by `Harness._answer_call` and the stream). An entry saved
  before these fields is drawn neutral (`unknown`: no outcome word, the TOOL
  color; an `ask` reads `—`); the model's text is never parsed back.
- `moka --resume` / `-r` queues `/session` at startup (`chatTUI(resume=True)`).
- **A call waiting for approval survives quitting** (2026-11-03): on exit
  (`stop_generation(quitting=True)` sets `Harness.keep_pending`),
  `_abort_tool_calls` leaves that call and the turn's later ones without a
  result (a `/stop` still cancels them). `load_conversation` (`/session`,
  `/import`) sees them (`Harness.pending_tool_calls`) and calls
  `chatTUI.resume_turn`: the replay left their restored lines in
  `active_tool_messages`, so the live writer takes them over (an `ask`
  without a result is not replayed: its form opens again), and a
  generation with no input runs `Harness.resume`, which executes those calls
  (each asks again as its role says, in the permission form) and carries on
  the loop (`Harness._agent_loop`, shared with `chat`).

### Private mode (`/private`)

`/private` sets `Harness.private` (per process, never persisted). While on:
`save_session` writes nothing (`/session` resume included), the debug log is
muted (`DebugStream.muted`), and images go to a temp folder
(`images.set_private`) deleted when the mode ends and at exit. The notice band
shows `private · nothing is saved · /clear to leave` above any real notices.
`/clear` is the only way out (it also clears the history, so private turns never
reach disk). Entering mid-conversation deletes the earlier turns' session file
(`session_path`; 2026-11-03, it used to stay), so nothing of the conversation
is left on disk. `/export` stays available (explicit user action);
provider-side retention is out of moka's hands.

## Conversation import/export

`/export <file>` writes `{"role": ..., "history": [...]}`; image references
carry their bytes (`"data"`, base64 — `harness.images.embed`) so the file is
self-contained.
`/import <file>`:
- Fuzzy-autocompletes `.json` files in the current directory.
- Restores the saved role; if the role no longer exists, it falls back to the
  `agent` role and posts a warning message in the chat.
- Writes embedded images back to the image cache and repoints the references
  (`harness.images.restore`); an image with neither bytes nor file is listed
  as `unavailable` and sent as an `[image #N unavailable]` text part.
- Rebuilds visible messages: a stored `reasoning` field renders as a
  `ThinkingMsg`; `content` is shown verbatim (inline `<think>` tags of older
  exports included).

## Library Contracts

### Widget Lifecycle and Ownership

Containers assign child geometry through `set_layout()` and `layout()`. The
compositor renders the root tree after layout, then renders registered overlays
above it. Components mark content changes with `mark_changed()` and geometry
changes with `mark_layout_changed()`; the compositor uses those states to
request redraws. Widgets own presentation and local interaction, screens own
workflow and focus/action scope, and the application owns domain state and
services.

### Event and Focus Flow

`EventRouter` checks overlays from newest to oldest first. An unhandled event
then passes through the application interceptor, semantic `ActionMap`, mouse
hit path, focused widget, or root fallback as appropriate. Mouse paths are
built from component rectangles and are tried child-first; a component stops
propagation by returning `True`. The application interceptor handles policy
and focus transitions. `FocusScope` selects the keyboard target and keeps
modal focus bounded.

### Layout and Coordinates

Coordinates are zero-based terminal cells. Component rectangles use absolute
`x`, `y`, `width`, and `height`; the right and bottom edges are exclusive.
Containers allocate child rectangles before rendering. `Padding` insets a
child, `Align` positions it within its allocation, `Stack` paints children in
order, and `ScrollView` clips content to its viewport. Rendering writes to the
allocated `Buffer` or `SubBuffer` and should not perform layout for siblings.

### Screens and Navigation

Create a screen by composing components into a root, then pass optional
`FocusScope`, `ActionMap`, and model values to `Screen`. Install an initial
screen with `Navigator`; use `push`, `pop`, `replace`, or `back` for movement.
Use `ModalHost.present_screen()` for modal screens so enter/leave lifecycle
hooks and overlay ownership are handled together.

### API Stability

The stable library surface is the typed events, `Action`/`ActionMap`, focus
scopes, `Component`, layout primitives, reusable components, `Screen`,
`Navigator`, and `ModalHost`. Modules named
as application adapters, private attributes (leading `_`), compositor internals,
and legacy `chatTUI` callbacks remain internal and may change during migration.

### Library-Only Example

The former `example_screen.py` was removed in the toolkit pruning pass. There is
no library-only demo screen; tests compose library primitives directly.

## Integration Boundary

Behavior-preserving migration: keep compatibility at the application boundary
and remove legacy paths only after production references reach zero.

## Compositor (`tui/compositor.py`)

- Runs an async render loop at ~30 FPS
- Manages overlay stacking (e.g., permission prompts, menus, popups)
- Tracks dirty state; only redraws when something changed
- `Compositor.invalidate()` — marks the frame as needing redraw
- `add_overlay(component)` / `remove_overlay(component)` — register floating components rendered on top of the main tree
- `add_frame_callback(cb)` / `remove_frame_callback(cb)` — per-iteration hooks called with `time.perf_counter()`; a callback returns `True` when it produced work, which requests a repaint. Iteration runs over a copy so callbacks may unregister themselves. The stream revealer uses this as its clock (see below).

## Popup System (`tui/components/popup.py`)

Centered overlay popups for commands that benefit from floating display rather than chat history messages.

- `Popup` extends `Component`, built on `Box` + `TextComponent` component tree
- `show(title, content)` — displays popup, auto-centers, registers with compositor
- `hide()` — dismisses popup, unregisters from compositor
- **Action bar**: `[Esc] close` rendered by Box's native action system — identical positioning and style to message box action bars
- **Clickable action bar**: hit regions computed by Box during render; click detection uses Box's `_action_hit_regions`
- **Scroll**: arrow keys (±1), mouse wheel (±3), clamped to bounds
- `PopupAction(key, label)` dataclass — compatible with Box's `.format()` action protocol, no MsgAction coupling
- Scroll position indicator overlaid on bottom-right when content overflows
- Input interception: when popup is visible, the `EventRouter` overlay-priority
    path routes input to the popup before normal focus handling
- Auto-sizing: `max_width_ratio` / `max_height_ratio` control popup dimensions relative to terminal
- Currently used by: `/help` (command list) and `/debug` (`show(fill=True, tail=True, copy_text=...)`: `[c] copy` appears only when there is a text to copy)

## No In-App Forms

The interactive form stack (`form.py`, `form_popup.py`, `field_models.py`,
`form_schema.py`, `role_editor_model.py`, `config_overlay.py`, `input/basic.py`)
was removed. Configuration is edited as files: `/config <section>` and
`/role edit <name>` open the file in `$EDITOR` and reload. Pickers and viewers
are fine, in-app editing of settings is not; see
[notes/principles.md](./principles.md).

## Foreground programs (`ui/external_editor.py`)

`$EDITOR` (`/config`, `/edit`, `/role edit`, `/prompt edit`, `/sandbox edit`) and
`/terminal` run through `run_in_foreground(ui, argv, cwd)`, which hands the
terminal to the child **without freezing the conversation** (streams, tools and
permission prompts keep going; the transcript is redrawn on return):

- the child (`preexec_fn`) resets SIGINT/SIGQUIT/SIGTSTP/SIGTTIN/SIGTTOU to
  default, gets its own process group, and makes it the terminal's foreground
  group before exec — so Ctrl+C / Ctrl+Z reach only the child;
- moka ignores SIGINT meanwhile (backup), `Compositor.pause()`s (no input
  reads, no drawing — `render()` is a no-op, so the presenter's direct render
  for a permission prompt is safe), and polls `waitpid(WNOHANG|WUNTRACED)` so
  the event loop stays free; a stopped child's **group** is `SIGCONT`ed
  (continuing only the direct child left `sh` waiting on a stopped `sleep`);
- afterwards it reclaims the terminal (`tcsetpgrp`, SIGTTOU ignored), resumes
  raw mode and `Compositor.resume()`s with a full redraw.

Without job control (moka not the terminal's foreground group) the handover is
skipped and only the SIGINT backup applies. Verified in a pseudo-terminal: at
HEAD before this change, Ctrl+C in a non-job-control child (`sh -c "sleep 5"`)
killed moka; now it survives (also Ctrl+C at a shell prompt / on `sleep`,
Ctrl+Z on a plain child, and an answer streaming throughout).

**`/terminal`** always opens `$SHELL` (else `/bin/sh`) on the host, in the
workspace; **`/sandbox terminal`** opens a shell inside the active sandbox
(`sandbox.shell_argv`: the same mounts/network/limits as the worker, bash if
present, `-it` for podman/docker), or says there is none. Both go through
`commands/base.open_shell`. moka runs on the terminal's alternate screen (`Terminal`: `?1049h` on enter/resume, `?1049l` on suspend/cleanup), so the shell (or editor) gets the normal screen, quitting moka leaves no frames in the scrollback, and moka repaints fully on return. `exit` returns.
The shell gets `MOKA_TERMINAL=<outer pid>`; `main()` refuses to start when it
is set ("moka is already running (pid N) … Type 'exit' to return to it.",
exit code 1), so mokas never nest and fight over one terminal
(`MOKA_TERMINAL= moka` overrides deliberately). Editors are not marked.


## Single Conversation

There is one conversation per process. The app (`chatTUI`) owns the agent,
history panel, message queue, generation task, tool state, and pause/steer
state directly; there is no `ConversationRuntime`, `TabView`, or `TabBar`.

**One generation at a time.** A single `agent_worker` serves `message_queue`:
`run()` records it in `worker_task`, so `_ensure_worker()` never starts a
second one (two workers on one queue used to run generations concurrently). A
message sent while the model answers is queued (`Message.set_queued(n)`: muted
text, dashed muted gutter, and a muted `queued #n` tag right of the first line,
numbered in send order; its columns are reserved in `tag_reserve`, so text never
runs under it) and **stays last**:
`ChatHistoryPanel.new_message(append=True)` inserts new lines above trailing
queued messages, so the running generation's tool lines and text never land below
a queued question. A selected queued message offers `[s]` steer, `[e]` edit
(unqueue, text and images back in the input, replacing any draft) and `[x]`
cancel; the worker skips an unqueued entry (`message.cancelled`).
`[s]` steer (`handle_steer_action`) hands the message to `Harness.steer`: it
joins the running turn as a user message at the top of the next loop step (after
the running tools, before the next request), signalled by `events.Steered`
(`on_steered` links it and moves it above the other queued messages). Until then
it is tagged `steering` and goes first in the queue, so a turn that ends before
that step (its final answer was already streaming) sends it next; `_agent_loop`
drops untaken steers when the turn ends, and `[e]`/`[x]` call `Harness.unsteer`.
A *sent* user message also offers `[e]` (not while a response is generating):
`Harness.truncate_history(id)` drops it and everything after it, the panel drops the
same messages (`truncate_from`), and its text and images go back in the input,
replacing the draft. Sending it again continues from there. The session file keeps
the old tail until the next save. **`/stop`** cancels only the
running generation (`stop_generation` sets `_stop_requested`; the worker keeps
serving the queue). The presenter then `aclose()`s the harness stream so
`Harness._abort_tool_calls` runs at once: it kills the running tool
(`transport.cancel_active` — a bash process group, in a sandbox through the
worker's `cancel` op; background commands go on), answers every unanswered
call of the turn with a `[CANCELLED]` tool message (keeping history a valid
request), and clears stale permission answers (`PermissionGate.clear_pending`,
so a late "allow" cannot approve the next prompt). The presenter also closes
an open permission or `ask` form (`question_form.close_form(app, "stopped")`).

## Shutdown

Ctrl+C is read as a raw `\x03` byte by the compositor's input loop
(`_handle_shutdown_key`), which sets `running = False` and the app
`shutdown_event`. `agent_worker` races its queue against `shutdown_event`, and a
`shutdown_watcher` task cancels any in-flight generation, so one Ctrl+C exits
promptly and cleanly. `main.py` also swallows a stray `KeyboardInterrupt` so a
mis-timed interrupt never prints a traceback. The watcher and `run()`'s
`finally` also call `Harness.kill_background()`: no background command
outlives moka.

## Turn end and background notes

After a generation the worker checks, in order: a background note waiting
(`Harness.background_waiting`, a command ended as the turn finished) queues a
resume turn `(None, None, [])`; then, with nothing queued, `notify_turn_end()`
writes `ui.turn_end_notify` — `"bell"` (`\a`) or `"osc9"`
(`ESC ] 9 ; moka: turn done BEL`, a desktop notification), `""` nothing. A
stopped turn (`CancelledError`) does neither. `chatTUI.on_background_done` (the
harness hook) refreshes `{shells}` and, idle with an empty queue, queues the
same resume turn; the input's draft is untouched.

## Debug view (`/debug`)

`TuiLogHandler` feeds what the program logs into a `DebugLogPanel` (a ring of
1000 lines, in memory only). `/debug` (`chatTUI.show_debug`) shows it in the
`Popup` full screen (`fill`), opened at its end (`tail`), long lines wrapped:
`[c] copy` copies the whole log (unwrapped, no colour), `[Esc] close`;
↑/↓, PgUp/PgDn, Home/End and the wheel scroll, the position (`25/25`) sits on
the top border. It is a snapshot taken when opened. The file log
(`debug_stream.log`) is separate: `debug.toml` `log_enabled`.

`ChatHistoryPanel.activity_sink` routes `SysMsg*` to the activity overlay
(`/activity`, a live strip that lets input through).

## Buffer (`tui/buffer.py`)

- Grid of `Cell` objects (character + foreground RGB + background RGB)
- `SubBuffer` — a viewport into a parent buffer, enables clipping
- Components write to their allocated `SubBuffer`; compositor merges and flushes to terminal
- **Solid-colored text (rare; e.g. the notice band)**: draw the color as the
  *foreground* with `reverse=True`, never as a background. The text then takes
  the terminal's own background color, so it stays consistent with the user's
  terminal whatever the theme (ANSI palette slots included).

## Components (`tui/components/`)

All components extend `Component` (base.py):
- `render(buffer)` — draw self into SubBuffer
- `handle_input(event)` — process keyboard/mouse events
- `dirty` flag — set when state changes, cleared after render

Key components:
- `Box` — bordered wrapper with optional title and action buttons
- `TextComponent` — static/scrollable text display
- `SelectionMenu` — floating dropdown with fuzzy filtering
- `InputComponent` — multi-line editor (see below)
- `DebugLogPanel` — scrolling log display
- `MarkdownComponent` — live markdown renderer (see [Markdown Rendering](#markdown-rendering) below)

## Input Component (`tui/components/input/`)

The most complex component. Responsibilities are split across sub-modules:

| Module | Responsibility |
|--------|---------------|
| `input.py` | Coordinator; cursor animation, menu orchestration, schema-driven parameter hints |
| `text_buffer.py` | Text storage, undo/redo |
| `input_handlers.py` | Keyboard, mouse, paste events |
| `completion.py` | `Completer` base + the four trigger-based providers: `CommandCompletion`, `SubcommandCompletion`, `ArgumentCompletion`, `ContextCompletion` |

Accepting a completion (Tab, or Enter before submit) adds a **space** (or steps
over an existing one), so the next word's menu — subcommands, the next
argument — opens right away (`_accept_completion`). The exception is a folder
picked from the `@` menu: no space, the menu stays open to drill into it.
The `@` list (`Harness.list_files_and_folders`) is the bounded walk plus the
whole `.agents/skills/` tree (`context_builder.list_tree`), whatever the depth,
file count, dotfile and `.gitignore` settings.

`/model ` and `/effort ` show their choices inline (the same rows as their
Enter pickers: `models.model_completions` / `effort_completions`, the current
one described `active`); bare `/model` / `/effort` + Enter opens the picker.
Completion menus sit above the whole
input box (not the trigger's line), so a multiline draft stays visible.

Unless a completion menu is open (Tab then accepts) or the `ask` form takes
it, **Tab** cycles roles and **Shift+Tab** cycles the
project's sandboxes then none, the draft kept (an edit of a sent message too;
until 2026-11-03 only on an empty input); both queue the ordinary `/role` / `/sandbox`
command (`next_role_command`, `next_sandbox_command`). Terminal focus
reporting (`?1004`) is on: while the window is unfocused, the input / history
drop their focus styling (`chatTUI.handle_global_input`).

`KeyboardHandler.on_submit` may return `False` to refuse a submission; the text
then stays in the input (used when an image cannot be attached).

### Image attachments (`harness/images.py`)

- **Ctrl+V** (`\x16`, input focused) → `chatTUI.paste_clipboard()`:
  `ui/clipboard.read_clipboard()` asks `wl-paste`, then `xclip`, then `xsel`
  (text only). Text goes through the normal `PasteEvent` path. An image is
  saved by content hash to `~/.cache/moka/images/` (`images.store`) and
  inserted as `[image #N]`; `chatTUI._pasted_images` maps N to it for the draft.
- **On submit** `images.collect` attaches the pasted images whose marker is
  still in the text. `@path` never attaches: `chat_message.unmention` drops
  the `@` from the text sent to the model and from slash commands (`/edit
  @a.py` opens `a.py`); the transcript keeps `@path`. `endpoint.accepts_images() is False` → refused ("<model> can't read
  images…"); unknown → sent.
- The user message lists them under its text (`ChatHistoryPanel.add_user_message`);
  `c` copies only the text. `[image #N]` markers and `@path` mentions are drawn
  in the `FOCUSED` color, in the focused input and in user messages
  (`chat_message.reference_spans`, set as the component's `highlighter`; the
  toolkit's `TextComponent`/`InputComponent` repaint those spans per line via
  `text.paint_spans`). The references travel through `message_queue`
  as `(text, message, attached)` to `agent.chat(text, attached)`.
| `scroll_manager.py` | Scroll offset for large input |
| `cursor_renderer.py` | Cursor visibility and animation; not drawn while the input is unfocused or an overlay other than its own completion menus (or one with `passes_keys`, the debug log) is open (`InputComponent.keys_elsewhere`); `Popup` lets `TickEvent`s through so the input can erase it |
| `coordinate_mapper.py` | Screen position → text offset |

### Completion menu styling

All four input completion menus (command `/`, subcommand, argument, `@` file
picker) share **one** look, applied by `Completer._apply_selector_style()` in
`input/completion.py`:

- `set_fill_width(True)` — span the full screen width;
- `frame_color = theme.FOCUSED` — accent frame (the selected row is `FOCUSED` too; `USER` stays on the input and the user's turns);
- `content_color = theme.DEFAULT` — normal suggestion text;
- descriptions rendered as muted, right-aligned tails
  (`SelectionMenu.item_descriptions`, optionally a `footer` tag).

**Rule:** a new completion provider must call `self._apply_selector_style()` in
its constructor and pass descriptions via `_show(..., descriptions=...)`. Never
style one provider's menu inline — that is how the argument menu drifted from
the `/` and `@` menus. Descriptions come from `Command.get_descriptions(...)`
(`Param.descriptions`).

### Prompts (`!name`, `moka_code/prompts.py`)
`!name arg1 arg2` as the first characters of the input expands `<name>.md`: global
in `<config>/prompts/`, local in the workspace's `.moka/prompts/` (local wins).
The file is the template, read when used (no cache, no watcher); `{moka:param}`
is a parameter (distinct names, in order of first appearance; the last takes the
rest of the line; quotes group an earlier argument); every other brace is text;
the menu description is the file's first non-empty line; a `#` one is only
the description, never sent (`prompts.body_of`). The call is the first
line: the lines after it are the user's own text, sent after the prompt with a
blank line between (`prompts.Expansion`: `call`, `prompt`, `rest`; `text` is what
is sent, `typed` what `[e]` edit restores). `on_user_submit` expands it; the model
gets the expansion, the transcript shows it folded: the call, a muted
`── name · N lines ──` rule, then the user's text. `o` (`MsgAction.PROMPT`)
unfolds the prompt between rules and folds it back; `c` copies what was sent.
The user's history entry keeps `prompt = {call, chars}` (`Expansion.meta`, never
sent; `content[:chars]` is the prompt), so `/session` and `/import` fold it again
(`prompts.from_history`). `@path` in the
arguments becomes a plain path; the template itself is never `unmention`ed. An
unknown name or wrong argument count is an error and the text stays in the input;
a leading space (or `!` followed by a space) sends it literally. `!` is a second
`CommandCompletion` (`trigger="!"`, names read live), with the parameters still to
type shown as a hint after the name. `/prompt` opens a picker of the prompts to
edit; `/prompt edit [name]` opens one (never creates), `/prompt create <name>
[global|local]` writes a starter (global by default), `/prompt path [name]` prints
the file the name resolves to, `/prompt remove <name>` deletes it after *Remove* /
*Cancel*.

Skills are `!name` too (`prompts.list_skills`): every `SKILL.md` under the
workspace's `.agents/skills/`, at any depth, named by its frontmatter `name`
(else its folder) and described by its `description` (`prompts.split_frontmatter`;
a folded value is joined into one line), shown `[skill]`. A prompt of the same
name wins. A skill has no parameters: the call's arguments and the lines below
are the user's text, and the call is kept as bare `!name`. What is sent is
`Use the skill <name> (<path>; paths in it are relative to its folder):` then
the file without its frontmatter. `/prompt edit` opens a skill's file;
`/prompt remove` refuses (a skill is a folder).

On startup (`main`) `prompts.seed_global_prompts()` writes each `prompts.SEEDED`
file missing from `<config>/prompts/` (an existing one is never touched): `moka-config.md`, the
`!moka-config` prompt (no parameter: bare, the model first asks what to configure;
text on the lines below the call is the request). It says the config folder is
almost always `~/.config/moka`, and tells an unsandboxed agent where every config file
lives, points it at the self-documenting ones (settings, servers, roles, themes)
and details sandboxes and prompts; the model edits files, the user runs the slash
command it names. A deleted seed comes back on the next start. `test_the_config_prompt_names_every_sandbox_type_key_and_config_file`
guards it against the sandbox types/keys and `settings.CONFIG_FILES`.

### Schema-Driven Parameter Hints

When typing a `/command`, the input component shows grey hints for upcoming parameters. This is driven by the `Param` dataclass on each `Command`:

1. `resolve_command(parts)` walks the command/subcommand tree to find the deepest matching `Command` and the argument offset
2. `_get_parameter_hint()` names only the slots still to type, never their options (the completion menu lists those): `<subcommand>` where a subcommand is expected, then `<NAME>` per remaining required param and `[NAME]` per optional one (`cmd.params[len(typed):]`)
3. A slot is hinted until it is begun: the word being typed fills its own slot; nothing is hinted while the command or subcommand name itself is still being typed
4. Hints are rendered in grey at the end of the current text (not at the cursor position), also while a completion menu is open
5. `!prompt` calls get the same hint from the prompt's `{moka:param}` names (`<file> <focus>`)

## Mouse Interaction Model

The TUI supports full mouse interaction via ANSI SGR mode (`?1006h`).

### Following the end (`ChatHistoryPanel.auto_scroll`)
The transcript follows its end exactly when the view is at the bottom
(`_hold_view` derives it from the position): scrolling up stops following,
reaching the bottom again (wheel, Ctrl+PgDn, showing the last message) or sending
a message starts it again. Focus changes never touch it. A transcript that fits
the view always follows.

While the view is off the end and content arrived after it left, a pill on the
panel's bottom row reads `↓ N new · [^PgDn] end` (N messages added) or
`↓ new output · [^PgDn] end` (the last one grew), in `FOCUSED`, reversed
(`_new_below`, `_render_pill`). A click on it goes to the end; the app handles
that click before any focus change, so typing in the input is not interrupted
(`click_pill`).

### Text Selection (`ui/message_selection.py`)
Terminal-style selection over **rendered cells**. State is two points
`(transcript row, panel column)`: `anchor` (press) and `head` (pointer).
Transcript rows are the panel's virtual rows (`_row_index`), so wheel
scrolling mid-drag keeps the selection; `_selection_point` clamps the
pointer to the panel.
- **Press** focuses the message under the pointer (split-answer rules
  unchanged) and sets the anchor. **Drag** moves the head on every event (no
  throttle; repaints coalesce in the compositor). **Release** — anywhere, even
  outside the panel (handled before the bounds check) — ends the drag; the
  highlight stays. A plain click leaves no selection.
- **`c`** with a selection copies it instead of the focused message:
  `MessageSelection.take()` returns the text and clears it, and the panel
  hands it to `on_copy` (the app's `copy_text`, shared with the `c` action:
  `copied ✓` / `sent via OSC 52`, or an error).
- **Moving focus cancels it**: `set_focused_message` clears the selection
  unless a drag is in progress (arrows, `→`/`←`, a click, `Esc`, focus
  leaving the panel all go through it); `Esc` also drops a selection made
  from a gap (no focused message).
- Text and highlight read the same cells: each message box's sub-buffer
  holds all its rendered rows. Only the text area counts (`child.x` ..
  `child.x + child.width`, not the gutter bar or padding); rows past the
  child (none today) and gaps between messages copy as blank lines. Wide-char
  continuation cells are skipped, ANSI stripped, trailing spaces trimmed.
- A selection may cross messages; a width change clears it (rows move).

### Action Button Clicks
- Action buttons (e.g. `[c] copy`) in box bottom borders are clickable
- `_hit_test_action_bar()` computes button hit regions on-demand (replicates Box border layout calculation)
- Clicking triggers the action with a brief **reverse-video flash** feedback (150ms)
- Flash is managed by `_flash_msg` / `_flash_action_key` / `_flash_until` on `ChatHistoryPanel`
- Box renders the flash by checking `parent_msg._flash_action_key` and applying `reverse=True`

## Message Types (`tui/msg_types.py`, `chat_message.py`)

Every message displayed in the chat history has a `MsgType` that controls its title, border color, content color, and available action buttons.

### MsgType Hierarchy

| Class | Title | Frame Color | Actions |
|-------|-------|-------------|---------|
| `MsgType` | *(base)* | DEFAULT | none |
| `UserMsg` | "user" | USER | COPY |
| `AssistantMsg` | "moka" | ASSISTANT | COPY |
| `ThinkingMsg` | "thinking" | MUTED | COPY |
| `SysMsg` | "system" | MUTED | COPY |
| `SysMsgError` | "error" | ERROR | COPY |
| `SysMsgWarning` | "warning" | WARNING | (inherits COPY) |
| `ToolCallMsg` | "tool" | TOOL | OUTPUT, COPY |
| `ToolOutputMsg` | "output" | MUTED | OUTPUT, COPY |
| `QuestionMsg` | "question" | PERMISSION | COPY |
| `BackgroundMsg` | "background" | MUTED | COPY |

`BackgroundMsg` is the transcript line of a background command's note
(`events.BackgroundDone.label`, e.g. `bg1 exited with code 0 after 42s · npm
test`), above the reply it started (moved above the wait line); restored from
the history entry's `label` (`source: "background"`). Not a `SysMsg`, so it
stays in the transcript instead of the notice band.

`clamped` types (`ThinkingMsg`, `ToolCallMsg`) are
*activity*: they stack with no gap; see the spacing rule below.

### Tool-call lines

`ToolCallMsg` renders compact (one line until `[o] expand`, focused or not;
`MessageView.compact`):
`name target metric trailing`, single-spaced, with **no status glyph**. Only the
name (WARNING while drafting/running, PERMISSION while asking, SUCCESS when
completed, ERROR when failed/denied) and the colored counts/state stand
out; the target and the `▌` bar are MUTED, so activity
reads apart from prose. A call waiting for approval (`asking`) is unfolded
(its body: the diff, the full command) and its prefix (bar, bullet or tree
branch) and name are PERMISSION; the decision is taken in the permission form above the
input (see *The `ask` form*). Long paths are shortened from
the left (`…/commands/models.py`) so the metric stays visible. An expanded bash
line shows just `bash` in the header and the full command wrapped below.

```
read src/main.py:10-59 50 lines
write big.py +300 lines
edit src/main.py +2 lines −1 line
edit README.md +1 line
bash pytest -q running 12s        (elapsed time ticks; last output lines below)
bash pytest -q exit 1
edit a.py Search block not found  (error: name + reason red)
edit a.py +2 lines −1 line denied
```

- **Metric rule:** a sign means the file changed, a plain count means it did not.
  Each side carries its own unit (`+2 lines −1 line`, singular per side) and is
  colored whole — `+N lines` SUCCESS, `−N lines` ERROR; only nonzero sides show.
  (`_line_metric`, `_tool_target_metric`.)
- **Trailing word only when it is news** (`Message._tool_trailing`):
  `running Ns` (after 1s), `denied`, `cancelled`, the first line
  of an error, or a non-zero bash `exit N` parsed from the worker's `[exit:N]`.
- **State** (`Message.tool_state()`): `drafting` → (`asking`) → `running` →
  `completed` / `error` / `denied` / `cancelled`. `set_tool_status("running")`
  starts the elapsed clock.
- **Expanded body** (`_tool_body`): edit → the file's own unified diff when the
  harness read it (`PermissionRequest.diff`, kept as `Message.tool_diff`, drawn by
  `_diff_body`: `42 + text` with the file's line number, the old one for a removed
  line, `…` between hunks, `context.diff_context` lines around the change), else
  (drafting, or the edit would not apply) a `SequenceMatcher` diff of search →
  replace (`  `/`- `/`+ `); indentation kept, capped; `+`/`-` lines colored whole
  SUCCESS/ERROR; write → first 20 lines as `+ ` then
  `… +N more lines`; bash → the full command on the header's first line,
  continuing indented when it wraps; other tools → `key: value`. `[o]
  expand` (`handle_tool_fold_action`, `MsgAction.EXPAND` / `COLLAPSE` by
  state) on a finished call with output splits it into the expanded `command`
  + `output` segments (shared `ToolGroup`); any other call (running, no
  output) unfolds in place with its inline output, capped head 20 / tail 10,
  bash `[stdout]`/`[exit:N]` markers dropped. `[o] collapse` folds it back.
  Focus never expands a line; an `asking` line always shows its body.
- **Copy:** an unsplit tool call copies only its raw command while the output is
  hidden; when output is shown inline it copies the terminal transcript
  (`bash cmd` then output). In a split group, the whole group copies both, the
  `command` segment copies the raw command, and the `output` segment copies the
  raw output without transport markers.
- **Running bash** shows its last 5 output lines under the line (even compact),
  fed by `ToolOutput` → `Message.append_live_output`; they fold away once the
  call finishes (the activity surface still logs everything).
- Tool lines are **built for the width** (clipped with `…`, never re-wrapped):
  `_render_revealed` skips `_format_line_wrap` for tool messages, which used to
  strip code indentation. `reformat` rebuilds them for a new width.

**Drafting is the tool line itself.** A `ToolCallDraft` event opens a
`ToolCallMsg` in `drafting` state that grows in the final format (a `write`
counts the escaped newlines streamed so far: `+12 lines` → `+300 lines`, even
when the trailing `path` is not yet salvageable); the complete `ToolCall`
updates the same message. Partial JSON args are salvaged by
`_parse_tool_args()`; a draft never full-parses (`full=False`), and
parse/metric/body are cached by args identity. The harness throttles
`ToolCallDraft` to one per 100 ms per call. A tool line is one `ToolCallMsg`
from draft to result (the permission message type and its retyping were
removed on 2026-11-03). If generation ends abnormally, `finalize_active_tools()`
closes any line still drafting/asking/running as `cancelled`/`error`.

Live labels are refreshed by the panel's `TickEvent` path every 250 ms
(`_LIVE_TICK_INTERVAL`); `Message.tick()` redraws only when its label changes.

`ThinkingMsg` and `SysMsgError/Warning` extend `AssistantMsg` / `SysMsg` — they inherit defaults and override only what differs.

Actions are deliberately limited to non-destructive operations. State-changing
actions (retry/stop/steer/pause/resume) and removal/edit are **not** message
actions; when needed they belong to explicit commands. `SysMsg*` notices are
routed to the activity surface rather than the transcript (see below).

### MsgAction Enum

| Action | Key | Label |
|--------|-----|-------|
| `COPY` | `c` | copy |
| `OUTPUT` | `o` | output |

### Message Selection and the Mode Line
Messages are gutter-threaded and do not render actions inline. Messages use a
full-height `▌` prefix bar (`Box.full_height_gutter`) whose color encodes the
type, from the theme: user `USER`, answers `ASSISTANT`, thinking/tool calls
`MUTED` (thoughts: `ui.thought_*_color`), a tool call waiting for approval `PERMISSION`. User content is normal text color (the accent is only the bar).
`ChatHistoryPanel` keeps a `focused_message_index`
(the selected message); the selected message's prefix bar is replaced with a
brighter `▌` marker (no extra column, nothing shifts, no leading margin).

**Split answers and tool output.** Once an answer is complete (end of generation, or the
deferred reveal finalize in `chatTUI._finalize_stream`; also `/import`),
`ChatHistoryPanel.split_answer` replaces it with segment messages from
`ui/answer_split.py` — prose, top-level code blocks (fence at column 0), tables
(header + separator) — sharing an `AnswerGroup` (`Message.group`,
`segment_kind`, `copy_text`). Segments touch (no gap, no blank lines between
them). Navigation has two levels:

- **↑/↓** move between messages; a split answer (or an expanded tool call) is
  one stop, selected whole (bright `▌` on all its segments), and `c` copies the
  whole answer;
- **PgUp/PgDn** jump to the previous/next user message
  (`ChatHistoryPanel.move_focus_to_user`); PgUp from the input starts at the
  last one, PgDn past the last one returns to the input;
- **Ctrl+PgUp/Ctrl+PgDn** scroll to the transcript's start/end, from any focus
  (`scroll_to_start`/`scroll_to_end`; focus does not move);
- **→** enters a split answer (`inside_group`): the selected segment gets `▐` (the others keep the thick wall, in `MUTED`), the
  action line reads `code 2/5` with `↑↓ part · ← back`; ↑/↓ move between
  segments and stop at the edges; `c` copies the segment (`copy_text_for`: code
  without fences). **←**/**Esc** return to the whole answer. **→** on a single
  message only flashes "single block". A click selects a split answer whole;
  a click on the already-selected answer selects the segment under the cursor.
  The same navigation applies to a finished tool call expanded with `o`
  (`ToolGroup`: `command` + `output`); `o` collapses it back to one line.
  While the `output` segment is selected the `command` segment stays fully
  expanded (it does not fall back to its compact header), and moving focus away
  from the tool call collapses the output automatically.

**Compaction line** (`CompactionMsg`, `ChatHistoryPanel.add_compaction`). The
conversation stays on screen as it was. Where it is compacted (`/compact` or
auto-compaction, both through `ChatHistoryPanel.on_compaction`), a live line
opens on `events.CompactionStarted`: `─ compacting conversation · 12s  <the
summary's latest line>`, ticking like a running tool; `CompactionText` streams
into it (focus shows the summary so far). On `Compacted` it becomes one muted
rule, `─ compacted · 30 turns summarized, 9 kept · ~85k → ~12k tokens ───`; on
`CompactionFailed`, an error, or a stop it is removed (`drop_live_compaction`)
and the error goes to the activity overlay. A request's empty "waiting" thought
is dropped when a compaction starts before it. The folded line unfolds
when focused (a thought waits for `o`): it unfolds to what the model now sees, the summary (markdown)
then one line per kept turn, whose messages are above (`compaction.compaction_view`). On resume/import the
marker is never drawn as an answer: its line comes after the marker's `until`
entry, where it appeared live (`conversation._with_compaction_lines`).
Editing a sent message (`handle_edit_sent_action`) cuts nothing at first
(2026-11-03; it used to cut at once): its text goes to the input (the draft
there is kept), and a red rule goes above it, `── editing message, sending will
discard everything below ───` (`ChatHistoryPanel.add_edit_rule`, an
`EditRuleMsg` drawn like the compaction rule; display only, never in the
history). Focusing the input scrolls to the end, so the view is then held with
the rule on its top row (`ChatHistoryPanel.scroll_to_top_of`); Esc goes back to
following the end. The action line reads `[ENTER] send (changes not undone) · [ESC]
cancel`, and the action line's italic label reads `Editing message`. Sending
(`on_user_submit` → `commit_edit`) removes the rule, cuts the
history and transcript back to before the message, then sends; Esc from the
input (`cancel_edit`) removes the rule and restores the draft. One that a compaction summarized first asks *Drop compaction and
edit* / *Cancel* with the cost (`uncompacted_estimate`: the full history up to
it is sent again); without a picker nothing happens. Editing a kept message
keeps the compaction, and its line is added again after what is left
(`_cut_back`).

An **action line** sits above the input with a blank pad row above it
(`ActionBar.set_top_pad`): an `ActionBar` mounted permanently in the workspace
body (`ChatScreen(..., action_bar=...)`), collapsed to zero rows and expanded to
two (pad + content) when needed. The app (`_update_action_strip`) drives it in
two modes:

- **Message selected** — shows the message's actions (`[c] copy`, `[o] expand`)
  in the muted style, right-aligned as a group with the
  `↑↓ move · esc back` hint (`ActionBar.set_align_right`).
  Mouse clicks are dispatched by the app interceptor to
  `ActionBar.handle_input`; key dispatch goes through
  `ChatHistoryPanel.handle_input` → `on_action`. `ChatHistoryPanel` notifies the
  app via `on_selection_changed`.
- **Input focused** — shows a single muted, right-aligned hint:
  `[/] command  [@] file  [!] prompt  [↑↓] move`. `@` works mid-text, so the line
  stays visible while typing. `InputComponent.on_change` (fired on every text
  change) refreshes it.

**Input mode label.** The action line names the alternative mode the input
serves, italic at its left edge, opposite the right-aligned key hints:
`Editing message` while a sent message is being edited (`chatTUI._editing`),
and the caller's label while `chatTUI.prompt_text` takes one line for a command
(`Renaming session` from `/session`). The text comes from
`chatTUI._input_mode_label()` via `ActionBar.set_label`; its color is the same
`_input_box_fg` provider that colors the input's bars and prefix, so it follows
the input's focus and role color and reads as a mode of that field. The
input's border stays a clean rule. The label is drawn whole or not at all — on a bar
too narrow for it and the hints, the hints win and the label is dropped, so
neither is chopped. The normal composer has no label. `question` / `permission`
forms are not labelled: their selector already names them, and they keep the
input's placeholder as the typed-answer hint.

The status bar stays visible below in both modes. `Esc`/`Enter`/`i` clear the
message selection and collapse the line, except `Enter` on a message with an
`o` action (thought, tool call output, `!prompt`): it runs that action
(`ChatHistoryPanel.toggle_focused`) and the selection stays. `Esc` while the input is focused keeps
the input focused; in history it peels one layer at a time (mouse selection →
split segment → selected message), and `Esc` with nothing selected returns to
the input.

### Activity Surface and Toasts

Non-conversation output (shell commands/results, command status, errors, role
changes, generation-stopped notices) must not live in the transcript.
`ChatHistoryPanel.add_message` routes `SysMsg`/`SysMsgError`/`SysMsgWarning`/
`SysMsgSuccess` to `activity_sink` when set; the app's sink (`chatTUI._on_activity`)
always appends to the **activity overlay** (a `DebugPopup` overlay toggled by
`/activity`), then:

- an error, warning or success is **posted on the notice band**
  (`NoticeFeed.post`, below): an error or warning stays until its `✕`, a success
  goes after `SUCCESS_SECONDS` (6 s);
- anything else, and a reply starting with `Usage:` (a mistyped command: you are
  looking at the input anyway), flashes its first line, colored by level, on the
  hint row above the input (`chatTUI.notify` → `flash_hint`, auto-expiring; the
  status bar keeps its fields).

The returned message is detached (not appended). Explicit `ui.activity(text)`
writes to the overlay only.

### Notice Band and Setup Notes

Two places say what needs fixing, each line as `problem → fix`:

- **Notice band** (`NoticeBand`, the scaffold's top slot): what is wrong
  *right now* — no server, server unreachable, `api_key` `$NAME` unset, no models
  listed, role requires a sandbox, sandbox runtime/image missing
  (`Harness.sandbox_problem`), selected model no longer served.
  `status_presenter.notices(agent)` recomputes it on every status refresh, so
  a line disappears once fixed. Error/warning solid color (see Buffer:
  foreground color + reverse); at most
  `ui.notice_lines` rows, the last then reads `+N more · /activity` (a click on
  it opens `/activity`). Each notice is logged to the activity overlay when it
  appears and when it is fixed.
  Each line (not `+N more`, not a job) ends with ` ✕ `: a click on it hides that
  notice (`NoticeBand.dismissed`, by text) until it is no longer given, so a
  problem that is fixed and comes back shows again; the private line too. A
  click on a line's text opens it whole (`show_popup`). A line too long for the
  width keeps its `→ fix` and shortens the problem with `…` (`NoticeBand.fit`).
  Lines are `Notice`s (`text`, `color`, `on_click`, `on_dismiss`, `dismissible`).

  Top down, the band shows (`status_presenter.draw_band`): the private line,
  **jobs**, **posted messages** (newest first), then the live problems last
  computed (`app._notices`). Both come from `chatTUI.notice_feed`
  (`ui/notice_feed.py`):
  - a **job** is work running in the background (`chatTUI.start_job(label)` /
    `end_job`): `⠋ building godot · 1m12s · <its latest output line>` in
    `FOCUSED`, no `✕`. `/sandbox build` (and *Build now*) run as one, as a task, so
    other commands keep working; the same sandbox is not built twice at once.
  - a **posted message** shows its first line (`· more` when it has more; the
    click shows all of it). The same text posted again moves to the top. Its `✕`
    removes it from the feed.

  While the feed changes by itself (a job's clock, a success's end), the tick
  redraws the band ~10×/s (`draw_band` reads no state).
- **Setup notes** (`chatTUI.refresh_setup_notes`, drawn with the banner in an
  empty transcript): config and role file errors, no `$VISUAL`/`$EDITOR`, the
  one-time config-folder migration. Recomputed at startup and after every
  reload (`commands.core._report_reload`). Under the art when there is room,
  else next to the cup, else alone.

### How to Add a New Message Type

1. **Define the class** in `moka_code/ui/tui/msg_types.py`:
   ```python
   class MyMsg(MsgType):
       name = "my_type"
       title = "my title"           # shown in box border
       frame_color = "WARNING"      # key in theme dict (colors.py)
       content_color = "MUTED"      # optional; None = default text color
       actions = [MsgAction.COPY, MsgAction.DELETE]
   ```
   Use an existing class as a base if it's a variant (e.g. `class MyMsg(SysMsg)`).

2. **Import it** wherever you create messages (usually `app.py` already imports all types).

3. **Use it** when adding to the chat panel:
   ```python
   ui.chat_history_panel.add_message("text", msg_type=MyMsg())
   ```

4. **Handle any new actions** — if you added a new `MsgAction`, wire up a handler callback in `ChatHistoryPanel` (e.g. `on_my_action`) and connect it in `app.py` via `ChatActionHandlers`.

### How Messages Are Displayed

`ChatHistoryPanel.add_message(text, msg_type, title=None, ...)` creates a `Message` object and appends it (or routes it to the activity sink for `SysMsg*`).
`Message` wraps a `TextComponent`/`MarkdownComponent` inside a thread-mode `Box`
(role gutter, no border).

**Padding is owned by the `Box`.** The panel passes the wrap width to `Message`
(content width = panel width − gutter − padding); `Box` lays the child out at
`x + gutter + content_pad_left` with width reduced by the right pad. Content
components render *unpadded* (plain text is no longer pre-padded and
`MarkdownComponent` gets `left_pad=0`), so "where content starts and how wide it
is" has a single owner. `Message.ingest()` appends arrived text without
rendering (canonical `base_text`); `Message.reveal_to(n)` renders
`base_text[:n]` through the append-only markdown fast path. `Message.append()`
is `ingest` + `reveal_to(len(base_text))` for non-streamed callers and drops
leading whitespace on the first chunk, since models often open with a space.

Messages are separated by `ui_msg_v_margin` blank lines (default `1`; set it in
`ui.toml`). Spacing rule (`chat_history_panel._gap_before`): every message gets
the gap, except the segments of one split answer and two groupings, both off by
default. `ui.group_thoughts_and_calls` drops it between adjacent activity
lines (`MsgType.clamped`: `ThinkingMsg`, `ToolCallMsg`;
thought↔tool, tool↔tool, thought↔thought). `ui.group_reasoning_and_answers`
drops it between an activity line and the answer (`AssistantMsg`) right after
it; an answer followed by activity keeps it. They replaced `thought_gap`,
`tool_gap` and `stack_activity` (2026-11-02, retired).

Thought colors: `ui.thought_color` colors the folded line and its bar,
`ui.thought_expanded_color` the unfolded text and its bar (both `MUTED` by
default; palette name or `#rrggbb`, resolved by `colors.resolve_color`;
`Message._apply_thought_colors` re-applies them on fold, theme switch and reload).

Indent: `ui.indent_thoughts_and_calls` (cells, default `0`) shifts thoughts,
tool lines and their output right (`Message._apply_indent` sets their
`left_margin`, which the panel lays out after; re-applied on reload).

Tree: `ui.tree_thoughts_and_calls` (default `true`) draws a run of activity
(thoughts, tool lines) as `┌─` / `├─` / `└─` branches (`──`
for a run of one) in place of their bullets and walls, muted, in the focus
color for the selected one (no focus wall), in PERMISSION for a call waiting
for approval. Their text moves one cell right
(after `├─ `; `Message._apply_indent`). Rows below a branch carry `│` unless it
is the last; with `group_thoughts_and_calls` off the blank row between branches
does too. The segments of one expanded tool call are one branch
(`chat_history_panel._tree_marks`, drawn by the panel after each message).

Highlight: `ui.user_highlight` (default `true`), `answer_highlight`,
`thought_highlight`, `tool_highlight` (default `false`) draw the message (box
and text) on the theme's `USER_HIGHLIGHT` (user) or `ASSISTANT_HIGHLIGHT` (the
rest) background; nothing when the theme has none (`Message._apply_highlight`,
re-applied on theme switch and reload). `user_highlight_pad` (default `true`)
adds a lit blank row above and below a highlighted user message
(`MessageView.content_pad_y`; the bullet stays on the first text row).
`code_highlight` (default `true`) draws the rows of fenced code blocks on
`ASSISTANT_HIGHLIGHT`, from the last 2 cells (`MarkdownComponent.code_bg_pad`) of the code
indent (`code_prefix`) to the right edge; the rest of the indent, the bullet
column and the blank rows around a split block keep the
message's background (`MarkdownComponent.code_bg`; streaming answers too).
`code_highlight_pad` (default `true`) adds an empty code row at each fence,
inside the block and so on the band (`BlockParser.code_pad`, set by
`MarkdownComponent.set_code_pad`, which re-parses); only while the block is
highlighted.

Bullets: `ui.user_bullet`, `answer_bullet`, `thought_bullet`, `tool_bullet`
(calls and output), `ask_bullet` (questions and permissions); by default
user, answer and ask are `true`, thought and tool `false`. Focus is drawn by the panel (below). Unfocused, a message of
these types shows `ui.bullet` (default `•`) on its first row, or nothing when
its toggle is `false` (`MessageView.bullet`: glyph, `""` for nothing, `None`
for a type that keeps its gutter, such as system lines; set by
`Message._apply_bullet` at construction and on theme switch and reload).
Contiguous answer blocks (the segments of a split answer) show the bullet on
the first only: the render loop sets `MessageView.bullet_continued` from
`_continues_answer`.
Below the bullet, unfocused, `ui.wall_char` (default `" "`: none; `""`/`" "` = none)
runs down the message in `MUTED` (`MessageView.wall`), the whole height of a
continued block. Focused, the panel draws `ui.focus_wall_char` (default `┃`)
on every row in `FOCUSED`, bullet included (a one-line message must still read
as selected); inside a split answer the selected segment gets `▐` and the others the thick wall in `MUTED`.
`ChatHistoryPanel` is the owner of the message list — it handles layout,
selection, scrolling, and width-change reformatting.

### Wait-phase feedback

Each generation opens a collapsed `ThinkingMsg` wait line so it never looks
frozen. There is no spinner: the label ticks (`Message._thinking_label`).

- `process_generation` creates it *before* consuming the harness stream (phase
  `processing`); it reads `waiting 0s`, or `preparing Ns` once that phase has
  lasted 0.5 s;
- at `Start(assistant)` the phase becomes `thinking`; with no reasoning yet it
  reads `waiting Ns`, and once reasoning arrives `thinking Ns` followed by a
  muted preview of the tail of the latest reasoning line;
- at the first content/tool boundary (`end_status_message()`): if the
  reasoning earns a line (`thought_worth_showing`: ≥ `ui.thought_min_tokens`,
  default 100, estimated at ~4 chars/token; `0` shows every non-empty thought)
  it is finalized to `thought for Xs` (`o` on the focused thought unfolds the reasoning, `MsgAction.EXPAND` / `COLLAPSE` by state, and so do Enter and a click on it, the first included — on release, when no drag selected text; leaving folds it); otherwise
  the line was only a wait indicator and is **removed**
  (`ChatHistoryPanel.remove_message`). Short reasoning stays in history and
  exports; `/import` applies the same threshold. A tool loop with little
  reasoning therefore shows only tool lines.

`end_status_message()` is used at every hard boundary (Token, ToolCallDraft,
ToolCall, PermissionRequest, Error, cancel, and Done — which also removes an
empty wait line instead of deferring it). It drains the revealer before its
`current_msg` check, so pending streamed text cannot surface only once the tool
finishes. `chatTUI.disengage_stream()` flushes once more before dropping the
stream reference. A later turn after tool calls opens a fresh wait line.

A tool-call delta is **not** a content boundary. Providers may interleave
content and tool-call deltas within one response, so the presenter tracks
`response_text_msg` (reset at each `Start(assistant)`) and appends all of a
response's content to that one `AssistantMsg`. The `ToolCallDraft` handler finalizes
the text above (fully revealed and styled at once); content resuming after the
draft goes back into `response_text_msg`. This prevents
the assistant's sentence from being sliced into a second message below the tool
line (regression test: `test_content_resuming_after_tool_draft_stays_one_message`).

---

## Commands (`commands/` package)

Slash commands typed by the user (e.g. `/model`, `/theme`, `/help`).
The package lives in `moka_code/ui/commands/`:

- `registry.py` — the single `COMMANDS` assembly point and `handle_command()`.
- `base.py` — `Param`, `Command`, `ChatUIProtocol`, completion helpers.
- Domain modules (`core`, `conversation`, `models`, `roles`, `themes`) import
  **only** `base`; `registry.py` assembles them. This shape is enforced by
  `test/test_command_import_graph.py`.
- Leaf commands are plain `async def` handlers wrapped in
  `Command(name, description, handler=..., params=[...])`.
- **Subcommands are a first-class `Command` tree.** Pass
  `subcommands={"start": Command(..., params=[Param(...)])}` and a fallback
  `handler` for the bare command. `Command.execute()` resolves the tree and
  dispatches to the leaf with the remaining args, so handlers never parse
  `args[0]`. `ArgumentCompletion` already resolves the same tree, so each
  subcommand's `params` complete positionally — subcommands at `/cmd `, then
  the resolved subcommand's params at `/cmd sub `. `/sandbox` is the reference.
- A `Command` is never subclassed: completion, descriptions and hints all read
  `params` / `subcommands` (guarded by `test_command_contract.py`). How to write
  one: [commands.md](./commands.md).

### Registered Commands

`help`, `clear`, `private`, `reload`, `config`, `edit`, `export`, `import`, `session`,
`compact`, `exit`, `stop`, `shells`, `terminal`, `debug`, `activity`, `model`, `effort`, `role`,
`sandbox`, `diff`, `prompt`, `mcp`, `theme`

### Sandbox (`/sandbox`)

Verb-first command tree (`COMMANDS["sandbox"].subcommands`):

- `/sandbox` → start picker (subcommand help when none exists).
- `/sandbox edit [name] [runcfg|image]` / `path [name] [runcfg|image]` → open /
  print a sandbox's `.toml` (`runcfg`, the default) or its image's build file
  (`image`: podman/docker only; `edit` writes the starter when it is missing).
- `/sandbox create <name> <type> [scope]`, `copy <name> <scope> <new_name>`,
  `remove <name>` (asks to confirm) → manage sandbox files.
- `/sandbox start [name]` → activate; no name opens a picker (name, type or
  description, the active one tagged); missing image offers *Build now* / *Cancel*.
- `/sandbox build <name>` → build the image (streams to activity; no activate).
- `/sandbox restart` → restart the active sandbox from its current image.
- `/sandbox stop` → deactivate.
- `/sandbox terminal` → shell inside the active sandbox (`open_shell`).

`NAME` params use `sandbox_id_completions` + `sandbox_id_descriptions`; `TYPE`,
`SCOPE` and `FILE` use `sandbox_type_completions`, `sandbox_scope_completions`
and `sandbox_file_completions` (+ `sandbox_file_descriptions`). All positional completion comes from the tree,
not from a hand-rolled `get_completions`.

### MCP (`/mcp`)

A viewer (`commands/mcp.py`): `/mcp` lists each configured server with transport,
connection state, tool count and the active role's `[mcps]` setting;
`/mcp <server>` lists that server's tools. `SERVER` completes from
`mcp.configured_names()`. The file is edited with `/config mcp`. See
[mcp.md](./mcp.md).

### Diff review (`/diff`)

- Git only, read-only (`harness/changes.py`): the working tree against `HEAD`
  (the empty tree in a repository without commits), untracked files included,
  renames shown as a deletion plus an addition. A workspace inside a repository
  sees only its own folder's changes. No ref, no tracking, nothing is recorded.
- `/diff` opens a picker (`(all changes)` first, then one row per file:
  `M  +12 −3`; status `M` `A` `D` `??`); choosing one opens its diff in
  `$EDITOR`. `/diff <file>` opens that file at once, and suggests only changed
  files. The diff is a read-only (0444) `.diff` file under `~/.cache/moka/diff/`,
  removed when the editor closes.
- Context: `context.toml` `diff_context` sets the unchanged lines around each
  change (a number, default 3; also used by the edit lines).
  `diff_full_file = true` shows the whole file instead, changes marked in place
  (`changes.WHOLE_FILE`).
- Discoverability: the `/diff` row of the `/` menu reads "Review changes · 3
  files" (`Command.live_description`, evaluated each time the menu updates; git is
  asked at most every 3 s, `changes.cached_changes`). Descriptions in the `/`
  menu may be a function, not only a dict.
- Later (todo): a focusable REF commit (pick a commit from `git log --oneline` to
  diff against), a session-start snapshot, git commands.

### Server & model selection

- Servers are configured by editing `servers.toml` (`/config servers`); there is
  no `/server` command.
- `/model` — opens a searchable picker; `/model <model>` selects directly. Refreshes discovery live, resolves a model across servers, switches the harness, and selects it. The picker (`SearchModal`) shows the in-memory catalog instantly, refreshes in the background, tags the current model with a green `active`, and supports type-to-filter.

### Roles

- Bare `/role` lists its subcommands (a name after `/role` is an unknown
  subcommand). `/role select` opens a picker (the active role tagged `active`);
  `/role select <name>` switches directly. Tab sends `/role select <next>`.
- A role is its file: nothing comes from code. The running role is kept in memory;
  the notice band says when its file is `gone` (running from memory) or `changed on
  disk → /reload` (`Harness.role_problem`, gated by a `stat`). At startup the
  conversation takes the last role used (`state.toml` `last_role`, saved by
  `chatTUI.switch_role`), else `agent`, else the first role that loads; with none, a no-tool
  placeholder and an error notice (`no role file loads → /role create agent`).
- `/role edit [name]` opens `roles/<name>.toml` in `$EDITOR` and reloads; `/role
  create <name>` writes a starter first; `/role path [name]` prints the path;
  `/role remove <name>` deletes it after *Remove* / *Cancel*.

### Themes

- Bare `/theme` lists its subcommands. `/theme select` opens a searchable picker
  with live preview (built-ins plus `themes/<name>.toml` files); `/theme select
  <name>` selects directly. The choice persists in `state.toml`.
- `/theme edit [name]` opens `themes/<name>.toml` and reloads (a built-in without
  a file is first written out with its full palette); `/theme create <name>`
  copies the active palette into a new file (a built-in name is refused: edit
  it); `/theme path [name]` and `/theme remove <name>` take only themes that
  have a file.

- `/edit ` completes the workspace files and folders (the same list as the `@`
  menu: bounded, gitignore-aware, filtered as you type); `Param(path=True)` means
  a workspace file. A typed `@` is dropped by `unmention`, as for any command.

### One behaviour for every choice (guarded by `test_command_contract.py`)

- `/cmd ` always suggests its values (`Param.completions` + `descriptions`, shown
  automatically, fuzzy-filtered); a parameter without suggestions must be free
  text and is listed in the test's `FREE_TEXT` (today only `/export FILENAME`).
- A bare `/cmd` that selects among values opens a picker over the same values,
  through `base.pick` (headless: the same list as text); `/cmd <value>` selects
  directly. `/model`, `/effort`, `/session`, `/role`, `/config`,
  `/sandbox start` all do (`/theme` is the exception below). Values and descriptions have one source each
  (e.g. `theme_name_completions` / `theme_descriptions`).
- `/theme` is the exception on purpose (decided 2026-10-01): it takes **no
  argument** and has no argument suggestions, because the point of choosing is
  the live preview while browsing. Type `/theme` and press Enter; the picker
  previews each theme as you move over it (`on_highlight`), Enter keeps it, Esc
  restores the saved one.

### Structure

- `Param` dataclass — a command argument: `name`, `completions` (static list or callable), `descriptions`, `path` (filesystem scan), `required`.
- `Command` — `name`, `description`, `handler` or `subcommands`, `params`. `resolve_command()`, `get_completions(arg_index, prior_args)`, `get_descriptions(...)`, `execute(ui, args)`.
- `COMMANDS: Dict[str, Command]` — registry.
- `handle_command(ui, text)` — strips the leading `/`, looks up `COMMANDS`, calls `execute`.

### How to Add a New Command

See [commands.md](./commands.md).

## Terminal I/O (`tui/terminal.py`)

- Sets raw mode, captures mouse/keyboard events
- `ANSI` constants for escape codes
- `Terminal.write()` flushes the buffer to stdout

## Colors and Layout

- `tui/colors.py` — `RGB` class, theme dictionary, hex parsing
- `tui/layout_utils.py` — `wrap_text()`, `display_width()` (wcwidth-aware for Unicode), `strip_ansi()`
- `tui/container.py` — explicit layout pass; `Vsplit`/`Hsplit` support fixed, percentage, content, and fill policies, with `Padding`, `Align`, `Stack`/`Overlay`, and `ScrollView`

### Built-in themes (`tui/colors.py`)

`terminal` (ANSI slots: follows the terminal's own palette) plus seven RGB
palettes for dark terminals: `moka` (hand-tuned: light-brown user, sage
answers, one gold for focus and warning), `nord`, `dracula` (stock with softer
greens and an orange warning), `gruvbox` (purple user and focus, orange
answers, warm highlights), `github-dark` (GitHub's dark default; softer green
and amber, near-neutral user text), `rose-pine` (main; a green added for
SUCCESS), `everforest` (dark medium). Overhauled and extended on 2026-11-02
(`tokyo-night` removed then, as were the briefly added `catppuccin` and
`kanagawa`); the earlier set was removed on purpose, 2026-09-28. Palette
keys: `BACKGROUND DEFAULT MUTED ERROR WARNING SUCCESS PERMISSION TOOL USER
ASSISTANT FOCUSED`, `USER_TEXT ASSISTANT_TEXT` (message text, `DEFAULT` unless
set), for answers `HEADING EMPHASIS CODE`, and for code blocks `KEYWORD
FUNCTION STRING NUMBER TYPE` (the `syntax_highlight` defaults; comments are `MUTED`, diffs `SUCCESS` / `ERROR`) — the markdown
styles name them (`"fg": "HEADING"`), so a theme recolors answers too
(`terminal` keeps pink / gold / light blue). Accents are free per theme; the
semantic keys are not: `test_builtin_palettes_are_legible_and_coherent` checks
every RGB palette against its background and black — DEFAULT and USER_TEXT
≥ 7:1; ASSISTANT_TEXT ≥ 7:1 and dimmer than DEFAULT; ERROR,
WARNING, SUCCESS, HEADING, EMPHASIS, CODE ≥ 4.5:1; MUTED ≥ 3:1 and dimmer than
DEFAULT; bars/markers ≥ 3:1 — the hues (ERROR red, WARNING amber, SUCCESS
green), and that the user's turns and the answers tell apart: USER / ASSISTANT
CIE76 ΔE ≥ 40 (the text colors are free: they may be close); and FOCUSED (the selected
row of a picker or menu, drawn among body text) ΔE ≥ 20 from DEFAULT (it may
equal WARNING: moka's gold is both); USER ΔE ≥ 30 from WARNING, ERROR and SUCCESS (your color is never a
status); USER_HIGHLIGHT lighter and ASSISTANT_HIGHLIGHT darker than
BACKGROUND. In the RGB built-ins, USER_TEXT is the body text tinted toward USER
and ASSISTANT_TEXT a slightly dimmed (warmer where the theme allows) body
text; `terminal` leaves both at the terminal's default fg.

### Theme switching

Components resolve theme colors when they are **constructed**, not per render
(the `theme` singleton is mutated in place by `set_theme()`, so re-render alone
does not recolor cached fg/bg). A theme change therefore must:

1. `set_theme(name)` — mutate the palette in place;
2. `chatTUI.refresh_theme()` — re-resolve the chrome (input, bars, debug/activity
   panels), the long-lived overlays (`Popup`, `DebugPopup`), the cached
   completion menus (`InputComponent.refresh_theme()` →
   `Completer.refresh_theme()` → `SelectionMenu.apply_theme()`), and every
   transcript message (`Message.refresh_theme()`), then call
   `Compositor.request_full_redraw()` so cached frame cells are discarded.

Anything that stores a `theme.*` color at construction and lives across a theme
switch must expose a `refresh_theme()` (or `apply_theme()`) and be called from
`chatTUI.refresh_theme()`. `/theme` and `_apply_theme()` (called by `/reload`
and `/config`) do this. `/theme` additionally registers a `ThemePreview` overlay
(a compact top-strip palette overview) while you move through the list and
previews each theme live via `SearchModal.on_highlight`; cancelling restores the
previous theme. The picker is kept short (`max_height = 8`) so the top overview
and the input-anchored picker don't overlap. The default theme is `terminal`.

## Markdown Rendering

Live markdown rendering for chat messages, added to support streaming output with rich formatting.

### Modules

- `tui/components/markdown.py` — parser + `MarkdownComponent` (append-only commit path for streaming; `parse(open_tail=True)` renders the open line plain)
- `tui/ascii_table.py` — `AsciiTable` renders markdown tables with squared-style borders
- `tui/syntax_highlight.py` — a per-line regex scanner, no grammar: `scan(line, lang, state)` returns `(text, type)` pairs and what the line leaves open (a `"""` string, a JS template, a `/* */` comment), which the markdown parser hands to the next line (`CodeBlockLine.state`). Types: keyword, function, string, comment, number (numbers and constants such as `None`, `MAX`), type (Capitalized names, builtin types, Rust lifetimes), decorator (`@x`, `#[x]`), variable (`$x`), key (JSON/YAML/TOML keys, CSS properties), operator (`= == -> && |`, keyword color; not punctuation nor a lone `:`; shell: pipes and redirects only; none in data formats), added / removed / hunk (diffs). Languages by name or alias (`py`, `js`, `ts`, `sh`, `rs`, `yml`...): Python, JS, TS, Rust, Go, C, C++, Java, Bash, SQL, Lua, Ruby, PHP, JSON, YAML, TOML, diff, HTML/XML, CSS; another name gets generic rules; no language (or `text`) stays plain, and an unclosed quote is never a string

### Pipeline

1. `BlockParser` splits raw text into blocks (paragraphs, headers, code fences, lists, quotes, HR, tables)
2. `InlineParser` parses inline `**bold**`, `*italic*`, `` `code` ``, `[text](url)`
3. `Markdown.parse()` returns `List[List[StyledSegment]]` (display lines)
4. `MarkdownComponent` wraps lines to the component width (word-wrap for prose, hard-break for code blocks/tables)
5. `render()` writes styled segments to the buffer

### Incremental (streaming) updates

`MarkdownComponent.update(text, append=True)` commits *complete* lines atomically
and re-parses/re-wraps only the open (uncommitted) tail, so an append costs
O(open region) rather than O(message length):

- `BlockParser.find_commit_line(lines, start, last_open)` returns the largest
  line index that can be committed: a line the parser visits outside a
  fence/table, never the still-growing last line, never a run of trailing blank
  lines, and never a potential table header whose separator has not arrived.
- Committed segments/wrapped rows are cached (`_committed_parsed` /
  `_committed_wrapped`) and only ever appended to. The open region is re-parsed
  and re-wrapped each append, then concatenated after the caches.
- `take_dirty_from_line()` returns the open region's first wrapped row
  (reduced across appends); `Box`/`MessageView` reuse that as the tail raster.
- **Open-tail rendering (approach A):** while the final line is still growing it
  is rendered *plain* (no `InlineParser`), so closed spans such as `**bold**` on
  the open line stay literal until its newline arrives. `set_streaming(False)`
  (called by `Message.finalize()`) re-parses in full so the line is styled.
  `Markdown.parse(..., open_tail=True)` carries the same rule; tests use it for
  a streaming-aware reference.
- An open code fence or table is held whole until it closes (bounded by its own
  size); a single never-ending line is still re-wrapped per append (O(line)).

`notes/bench_render.py` has a `stream` scenario (append+render per frame), a
`stream_smooth` scenario (ingest + one revealer tick + render), and a
`stream_micro` table (µs/append vs length for prose/code/table); baseline in
`notes/bench_stream_baseline.json`.

### Stream smoothing (`ui/stream_revealer.py`)

Decouples how fast text *arrives* from how fast it *appears*.

- `StreamRevealer` is a pure controller (no TUI imports, all time passed in):
  `ingest(text, now)` schedules arrived text, `tick(now)` returns the next slice
  to release, `drain()` releases everything. The deadline is anchored to the
  **oldest** buffered character (`oldest + max_window`), so no character is held
  longer than `max_window` (250 ms) no matter how many newer chunks merge in.
  A small chunk reveals one cluster per frame; a large chunk spreads across the
  window. Behind schedule (`now >= deadline`) it releases everything. Grain =
  non-whitespace grapheme clusters, derived from the remaining window and
  `smooth_target_fps`; whitespace is released for free.
- `ui/tui/graphemes.py` provides `split_clusters` / `count_nonws` /
  `advance_nonws` (combining marks, ZWJ, variation selectors, skin tones,
  regional-indicator pairs, Hangul jamo) — vendored rather than adding `regex`.
- `chatTUI` owns `stream_revealer`, the active `stream_message`, and
  `stream_revealed`; `_on_frame` (registered via the compositor frame callback)
  calls `revealer.tick`, applies the slice with `message.reveal_to(...)`, and
  returns whether the rendered output changed. It deliberately returns `False`
  when the revealer is merely waiting for its next step: a render request with
  no dirty rects makes the compositor full-redraw, so signalling every frame
  would full-redraw at `target_fps` during the whole stream. The compositor's
  idle wakeups (`1/target_fps`) still tick the revealer. `generation_presenter`
  routes Token/Reasoning through `message.ingest` + `revealer.ingest` and flushes
  synchronously before tool calls, permission requests, reasoning↔content
  switches, errors, and message replacement/clear. On a natural `Done` the
  revealer drains and the frame callback finalizes (spinner persists ≤250 ms);
  the presenter `finally` force-drains as a backstop.
- Config: `stream_smoothing` (bool, default `true`) and `smooth_target_fps`
  (int, default `60`). `stream_smoothing = false` keeps the direct-append path.

### Styling

Styles are driven by `settings.config.markdown_styles` (see [config.md](./config.md)). Each element (`header1`–`header6`, `bold`, `italic`, `code`, `code_block`, `quote`, `list`, `hr`, `table`, `link`, `paragraph`) maps to `fg`/`bg`/`bold`/`italic`/`underline`/`reverse`; `fg`/`bg` take a hex color or a theme color name (`"MUTED"`, resolved by `_resolve_color` so it follows the active theme, ANSI palettes included). Defaults: color marks structure, weight marks emphasis — headers bold pink `#FF79C6`, `**bold**` bold gold `#FFD700`, `*italic*` italic in the text color, inline code `#9CDCFE`, code blocks in the text color plus syntax highlighting (no `plain` syntax style: unhighlighted code is the text color) and drawn after `ui.code_prefix` (default `│  `, in `MUTED`, `""` = none; `markdown.code_indent()`, repeated on hard-wrapped rows; a `StyledSegment(indent=True)`). A split code-block message also gets `MessageView.content_pad_y = 1` (a blank row above and below); mouse selection skips both the pad rows and the prefix columns, so copies are the code only, quotes `MUTED` with a `│ ` bar, links `#569CD6` underlined, rules `MUTED`. Never `reverse` (it reads as an inversion). `Cell`/`SubBuffer`/`Buffer.render` carry italic (SGR 3/23) and underline (4/24). Unordered list items use pastilles (`•`/`◦`/`▪` by nesting level).

### Tables

Markdown tables (`| ... | ... |` with a `---` separator row) are detected by `BlockParser`, grouped into `TableLine` runs, and emitted by `Markdown.parse` as one `TableSegment` placeholder line (cells stripped of inline markers such as `` ` `` and `**`). `MarkdownComponent._wrap_all` renders it via `AsciiTable(..., total_width=<width>)` with the `squared` style, so tables are laid out for the actual width and again on resize: columns keep their natural width when the table fits; otherwise the widest shrink first (`_fit_widths`, floor 6 cells) and their cells word-wrap onto several lines, and rows are then separated by horizontal lines (`├───┼───┤`). No blank line is added before or after a table. Column alignment (`:--`/`--:`/`:-:`) is read from the separator row. Rendered lines use `code_block=True` so they are never re-wrapped. Cells measure/pad by display width (`layout_utils.display_width`, grapheme-aware). `Buffer`/`SubBuffer.write_str` iterate grapheme clusters (`buffer._text_tokens`) so emoji sequences (variation selectors, ZWJ, keycaps) occupy one cell with the correct width — the previous per-code-point walk split them and broke alignment. `Markdown._hard_break_line`/`_break_segments` are cluster-aware too, so wide emoji count as 2 when wrapping (otherwise a line was left unbroken and clipped at the right edge).

## The `ask` form (`question_form.py`)

**Permission** (2026-11-03; it replaced the `AskPermissionMsg` line and its
`[a]`/`[x]` actions): a `PermissionRequest` the user must decide opens the same
form (`open_permission`) with one question, `<tool line header> — allow?`,
rows `1. Allow` / `2. Deny`, titled `permission` (`PermissionForm`; the
`[bash.rules]` ask rule that triggered it, if any, on a second line `asked by
rule: …`). A message typed in the input goes to the model with either choice
(2026-11-30, `Harness.set_user_response(allowed, message)`; see
[tools-and-permissions.md](./tools-and-permissions.md) for the texts).
`ui.permission_default` (`deny`) is highlighted when the form opens, so Enter
on an empty input denies and allowing takes ↑; once something is typed,
`ui.permission_typing` (`none`) is highlighted: with `none`, Enter flashes
`pick Allow or Deny (↑↓)` until ↑ (Allow) or ↓ (Deny) picks one. Esc asks
*Dismiss* (= deny, no message) as below; a stopped turn answers nothing. No
`QuestionMsg` record: the tool line is the record (`denied · rule …`, and the
message as `✎ …` when unfolded). The input's placeholder reads `a message for
the model (optional)…`.

`events.Questions` (a run of adjacent `ask` calls, see
[tools-and-permissions.md](./tools-and-permissions.md)) opens a `QuestionForm`
drawn in a `FormMenu`: a `SelectionMenu` placed above the input on every draw
(`place_menu_above_input`, full width like the `@` file menu) and counted in
the input's `_own_menus`, so the input keeps its cursor and the keys. Its top
border holds the tab strip, the `header` (a `SelectionMenu` option: text
wrapped above the items, then a blank row; `header_rows(width)` is added to the
placed height and to click mapping) holds the question, the rows are the
options (`1. Postgres`, or `[x] unit` / `[ ] slow` on a `multiple` question),
or `(type your answer below)` for a question without options. The user's own
answer is typed in the input only (never echoed in the selector): while the
form is open the input bars take the PERMISSION color (`_input_box_fg`) and the
empty input shows a muted `InputComponent.placeholder` (`your own answer…`);
while it holds text no option is highlighted (`input_changed`, from the
input's `on_change`) and the hint reads `[ENTER] keep your answer`. A kept own
answer shows in the bottom border (`✎ …`). The Send tab lists each label with
its answer. `ask` calls get no tool line (their drafts and
`ToolCall` are skipped by the presenter; an invalid one's error goes to the
notice band). The app routes keys to `question_form.handle_key` while
`app.question_form` is set and the input is focused, after the completion menu
and before Esc-stops-the-turn:

- one tab per question (its `label`, else `Q<n>`; `✓` once answered) plus a
  last `Send` tab when there are several; ←/→ change tab on an empty input
  (else they move the text cursor), Tab/Shift+Tab always;
- ↑/↓ move the option highlight; Space toggles it on a `multiple` question; a
  click on an option toggles or picks it;
- Enter keeps the typed text as the own answer (on a single-choice question it
  replaces the pick) or picks the highlight, then goes to the next unanswered
  question, else to Send; Enter on Send (or on a lone question) answers every
  call (`Harness.answer_questions`); a `/` line still runs as a command;
- Enter on a question without options, with nothing typed or kept, flashes
  "type your answer first";
- Esc first turns the selector into a warning (WARNING frame, `dismiss?`:
  `Keep answering` highlighted, `Dismiss` below); ↑↓ choose, Enter confirms,
  Esc again keeps answering. Dismissing answers each call as dismissed; a turn that ends while the form is open
  closes it as `stopped` (`close_form` from the presenter's `finally`).

The action line shows `QuestionForm.hint()`. The form only answers
(`Harness.answer_questions`); the transcript record is drawn by
`TranscriptWriter` from the calls' results, live and on resume alike: a
`QuestionMsg` with one `question → answer` line per call of the run (the
harness stores each call's `outcome` and `answer`; a question the turn ended
on reads `stopped`, an entry saved before 2026-11-30 `—`): the question in
`PERMISSION` (the form's color), `→` in `MUTED`, the answer in `USER_TEXT`
(`MUTED` when dismissed or stopped). `question_form.record_line` gives a line
and its spans by theme color name; `Message.set_line_spans` maps them onto the
wrapped rows (`wrapped_spans`), so they survive wrapping and a theme switch.
`ask` calls never get a tool line.
