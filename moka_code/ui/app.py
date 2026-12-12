"""
moka TUI Application.
"""

import os
import sys
import asyncio
import atexit
import time
from typing import Any

from moka_code import prompts
from moka_code.ui.tui.compositor import Compositor
from moka_code.ui.tui.events import KeyEvent, MouseEvent, PasteEvent, TickEvent
from moka_code.ui.tui.components import (
    Box, InputComponent,
)
from moka_code.ui.tui.components.bars import ActionBar, ActionItem, BarStyle, NoticeBand
from moka_code.ui.tui.components.debug_panel import DebugLogPanel
from moka_code.ui.tui.components.popup import Popup, PopupScreen
from moka_code.ui.tui.components.debug_popup import DebugPopup
from moka_code.ui.tui.components.bars import StatusBar
from moka_code.ui.chat_history_panel import ChatHistoryPanel
from moka_code.ui.chat_message import Message, reference_spans, unmention
from moka_code.ui.commands import (
    handle_command, get_command_list, get_command_descriptions,
    get_subcommand_list, get_subcommand_descriptions,
    next_role_command, next_sandbox_command, auto_select,
)
from moka_code.ui.generation_presenter import process_generation
from moka_code.ui.stream_revealer import StreamRevealer
from moka_code.ui.notice_feed import NoticeFeed
from moka_code.ui.status_presenter import draw_band, refresh_status_bar
from moka_code.ui import question_form
from moka_code.ui.tui.focus import FocusScope
from moka_code.ui.tui.navigation import ModalHost
from moka_code.ui.tui.chat_screen import ChatScreen

        # Setup logging to debug panel
import logging
from moka_code.ui.tui.colors import resolve_color, theme
from moka_code.ui.tui.msg_types import MsgAction, SysMsg, SysMsgError, SysMsgWarning

from moka_code import settings
from moka_code.ui.logging_handlers import setup_tui_logging
from moka_code.ui.chat_action_handlers import ChatActionHandlers
from moka_code.ui.clipboard import read_clipboard
from moka_code.harness import images


#: Status bar values that Enter opens a picker for (keyboard focus on the bar).
STATUS_PICKERS = {"model": "/model", "effort": "/effort", "role": "/role select",
                  "sandbox": "/sandbox", "shells": "/shells"}
#: Application focus targets, in ``_focus_targets`` order.
_FOCUS_IDS = ("input", "history", "status")

# While idle, the current server is reprobed this often (``idle_probe``).
IDLE_PROBE_SECONDS = 60.0


class _AppFocusTarget:
    """Adapter exposing an application focus target to the TUI focus API."""

    focusable = True
    enabled = True

    def __init__(self, component, on_focus, handle_input):
        self._component = component
        self._on_focus = on_focus
        self._handle_input = handle_input
        self.focused = False

    @property
    def x(self):
        return self._component.x

    @property
    def y(self):
        return self._component.y

    @property
    def width(self):
        return self._component.width

    @property
    def height(self):
        return self._component.height

    def set_focused(self, focused: bool):
        self.focused = focused
        self._on_focus(focused)

    def handle_input(self, event):
        return self._handle_input(event)


def _show_role_change(panel: ChatHistoryPanel, previous_name: str, role_name: str) -> None:
    """Show a role-change notice, de-duping consecutive notices."""
    if previous_name == role_name:
        return

    text = f"Role changed: {previous_name} -> {role_name}"
    messages = getattr(panel, "messages", [])
    last = messages[-1] if messages else None
    if getattr(last, "_is_role_change_notice", False):
        replacement = panel.new_message(text, msg_type=SysMsg(), title="role")
        replacement._is_role_change_notice = True
        panel.replace_message(last, replacement)
        return

    notice = panel.add_message(text, msg_type=SysMsg(), title="role")
    if notice is not None:
        notice._is_role_change_notice = True


class chatTUI(ChatActionHandlers):
    """Terminal UI for the agent."""

    def __init__(self, agent, resume: bool = False, migration_notice: str | None = None):
        self.agent = agent
        if hasattr(agent, "on_background_done"):
            agent.on_background_done = self.on_background_done
        if hasattr(agent, "on_change"):
            # Saved at each step; the session list is pruned at turn ends.
            agent.on_change = lambda: self.save_session(prune=False)
        # One-time note on the banner (the pre-rename config folder was moved).
        self._migration_notice = migration_notice
        # ``moka --resume``: open the /session picker once the UI is up.
        self._resume_on_start = resume
        # Pre-warm .local hostname resolution for the agent so the
        # first message doesn't stall on DNS/mDNS lookup.
        endpoint = getattr(agent, "endpoint", None)
        if endpoint is not None:
            from moka_code.harness.endpoint import prewarm_local_resolution
            prewarm_local_resolution(endpoint._original_base_url)
        self.compositor = None
        self.modal_host = None
        self.popup_screen = None
        self._last_focus_id = "input"
        self.chat_history_panel = ChatHistoryPanel()
        self.input_component = InputComponent("", id="entry", frame_color=theme.USER)
        self.input_component.config = settings.config
        self.input_component.on_submit = self.on_user_submit
        self.input_component.highlighter = reference_spans
        self.input_component.setup_commands(get_command_list(), get_command_descriptions)
        self.input_component.setup_subcommands(get_subcommand_list, get_subcommand_descriptions)
        get_context_items = lambda: agent.list_files_and_folders() if hasattr(agent, "list_files_and_folders") else []
        self.input_component.setup_context(get_context_items)
        self.input_component.setup_prompts(self._prompt_names, self._prompt_descriptions, self._prompt_params)
        from moka_code.ui.commands import COMMANDS
        self.input_component.setup_command_registry(COMMANDS)
        self.input_box = Box(
            self.input_component,
            title="",
            fg=theme.USER,  # Color the bars/prefix with the user color.
            lines_only=True,
            color_provider=self._input_box_fg,
        )
        # Mute the typed text too when the input loses focus; keep default
        # content color (None) while focused.
        self.input_component.set_content_color_provider(lambda: (
            None if self.input_box.focused else theme.MUTED
        ))
        self.debug_panel = DebugLogPanel(max_lines=1000, frame_color=theme.ERROR, content_color=theme.MUTED, left_pad=1, right_pad=0)
        # Activity surface: non-conversation output (command status,
        # notices) lives here, not in the transcript.
        self.activity_panel = DebugLogPanel(max_lines=2000, frame_color=theme.WARNING, content_color=theme.MUTED, left_pad=1, right_pad=0)
        self.activity_popup = DebugPopup(self.activity_panel, title="activity")
        self.chat_history_panel.activity_sink = self._on_activity
        self.popup = Popup()
        self.popup.on_copy = self.copy_text
        setup_tui_logging(self.debug_panel)
        # Left-align the status text (no leading padding).
        self.status_bar = StatusBar(
            template=settings.config.ui_status_bar,
            id="status",
            style=BarStyle(theme.DEFAULT, theme.get_bg(), theme.FOCUSED, padding=1),
        )
        self._status_spinner_frame = 0
        self._focus_targets = [
            _AppFocusTarget(self.input_component, self._set_input_focus, self.input_component.handle_input),
            _AppFocusTarget(self.chat_history_panel, self._set_history_focus, self.chat_history_panel.handle_input),
            _AppFocusTarget(self.status_bar, self._set_status_focus, self._handle_status_input),
        ]
        self._focus_scope = FocusScope(self._focus_targets)
        # Top band: what needs fixing right now (``status_presenter.notices``).
        self.notice_band = NoticeBand(max_lines=settings.config.ui_notice_lines,
                                      more="+{n} more · /activity")
        self.notice_band.on_more = self.toggle_activity
        self._notices = []
        # Posted errors/warnings/successes and running jobs (``ui/notice_feed.py``),
        # drawn on the band above the live problems.
        self.notice_feed = NoticeFeed()
        self._band_drawn_at = 0.0
        # Bottom mode line: shows the selected message's actions while a message
        # is selected, otherwise the status bar is mounted there.
        self.action_bar = ActionBar(
            id="actions",
            style=BarStyle(theme.MUTED, theme.get_bg(), theme.MUTED, padding=1),
        )
        self._mode_hint_default = "↑↓ move · esc back"
        self.action_bar.set_hint(self._mode_hint_default)
        self.action_bar.set_top_pad(True)
        self.action_bar.set_align_right(True)
        self._sync_banner_slack()
        self._hint_flash_until = 0.0
        self._hint_flash = ("", None)
        self.refresh_setup_notes()
        self.chat_history_panel.on_selection_changed = self._update_action_strip
        self.chat_history_panel.on_hint = self.flash_hint
        self.chat_history_panel.on_copy = self.copy_text
        self.input_component.on_change = self._on_input_change
        self.command_queue = asyncio.Queue()
        self.shutdown_event = asyncio.Event()
        # Single-conversation state (formerly owned by ConversationRuntime).
        self.message_queue = asyncio.Queue()
        self.current_generation_task = None
        self.worker_task = None
        # Set by stop_generation so the worker survives a /stop cancel.
        self._stop_requested = False
        self.active_tool_messages = {}
        # The open ``ask`` or permission form and its selector (``question_form``).
        self.question_form = None
        # ``prompt_text``: ``(on_done, the draft it replaced, mode label)``
        # while the input takes one line for a command (e.g. renaming a session).
        self._text_prompt = None
        # A sent message being edited: ``(message, history entry, draft, rule)``
        # (``_begin_edit``); None otherwise.
        self._editing = None
        self.question_menu = None
        self._active_user_msg = None
        # Images pasted into the input draft, by their ``[image #N]`` number.
        self._pasted_images = {}
        # Where this conversation is saved (``harness.sessions``); a new
        # session until /session resumes an older one.
        self.session_path = None
        # Its name from the /session picker (None: the first question names it).
        self.session_title = None
        self.new_session()
        # Stream smoothing: the revealer owns timing, the message owns the
        # canonical arrived text plus its rendered prefix.
        self.stream_revealer = None
        self.stream_message = None
        self.stream_revealed = 0
        self._stream_finalize_pending = False
        # Single time source for stream ingestion; tests can replace it.
        self._clock = time.perf_counter
        atexit.register(self._emergency_cleanup)

    def switch_role(self, role):
        """Apply a role and show a role-change notice."""
        if self.is_generating():
            raise RuntimeError("Role changes apply after the current response finishes.")
        previous_name = getattr(getattr(self.agent, "role", None), "name", "agent")
        self.agent.set_role(role)
        settings.config.save_last_role(role.name)  # the next start opens on it
        _show_role_change(self.chat_history_panel, previous_name, role.name)
        # The input bars take the role's color: repaint them now, not at the
        # next keystroke.
        self.input_box.mark_changed()
        if self.compositor is not None:
            self.compositor.request_render()
        return self.agent.role

    def is_generating(self) -> bool:
        return (
            self.current_generation_task is not None
            and not self.current_generation_task.done()
        )

    # -- stream smoothing ----------------------------------------------------

    def reset_stream_revealer(self):
        """(Re)initialize smoothing state for a new generation."""
        if settings.config.ui_stream_smoothing:
            self.stream_revealer = StreamRevealer(settings.config.ui_smooth_target_fps)
        else:
            self.stream_revealer = None
        self.stream_message = None
        self.stream_revealed = 0
        self._stream_finalize_pending = False

    def start_stream_message(self, msg):
        """Mark ``msg`` as the message the revealer currently feeds."""
        self.stream_message = msg
        self.stream_revealed = msg._reveal_len
        self._stream_finalize_pending = False

    def stream_ingest(self, text: str):
        """Schedule arrived text for smoothed release."""
        if self.stream_revealer is not None:
            self.stream_revealer.ingest(text, self._clock())

    def flush_stream(self):
        """Release all pending text into the active message immediately."""
        if self.stream_revealer is None or self.stream_message is None:
            return
        released = self.stream_revealer.drain()
        if released:
            self.stream_revealed += len(released)
            self.stream_message.reveal_to(self.stream_revealed)

    def defer_stream_finalize(self):
        """Let the revealer drain, then finalize from the frame callback."""
        if self.stream_revealer is not None and self.stream_message is not None:
            self._stream_finalize_pending = True

    def _finalize_stream(self):
        if self.stream_message is not None:
            self.stream_message.finalize()
            # The deferred end of an answer: split it now that it is complete.
            self.chat_history_panel.split_answer(self.stream_message)
        self.stream_message = None
        self.stream_revealed = 0
        self._stream_finalize_pending = False

    def disengage_stream(self):
        """Drop the active-stream reference once the stream has ended.

        Flushes any remaining pending text first so a boundary that missed the
        final flush cannot drop a chunk.
        """
        self.flush_stream()
        self.stream_message = None
        self.stream_revealed = 0
        self._stream_finalize_pending = False

    def _on_frame(self, now: float) -> bool:
        """Compositor frame callback: reveal a grain and manage finalization.

        Returns True only when it changed the rendered output. Returning True
        with no dirty rects makes the compositor fall back to a full-screen
        redraw, so a stream must not request a repaint on every frame while the
        revealer is merely waiting for its next step.
        """
        if self.stream_revealer is None:
            return False
        changed = False
        released = self.stream_revealer.tick(now)
        if released and self.stream_message is not None:
            self.stream_revealed += len(released)
            self.stream_message.reveal_to(self.stream_revealed)
            # Keep the growing text in view while it animates.
            if self.chat_history_panel.auto_scroll:
                self.chat_history_panel.scroll_offset = 0
            changed = True
        if self._stream_finalize_pending and not self.stream_revealer.active():
            self._finalize_stream()
            changed = True
        return changed

    def _on_input_change(self) -> None:
        question_form.input_changed(self)     # typing takes an open form's highlight
        self._update_action_strip()

    def _input_box_fg(self):
        """Color the input row by focus (muted when unfocused) and the role's
        ``color`` (the theme's USER when it sets none)."""
        if not self.input_box.focused:
            return theme.MUTED
        if self.question_form is not None:     # the input answers the form
            return theme.PERMISSION
        role = getattr(self.agent, "role", None)
        return resolve_color(getattr(role, "color", ""), theme.USER)

    def _input_mode_label(self) -> str:
        """The alternative mode the input serves, or "".

        One input component serves the composer, an edited sent message
        (``_editing``) and a one-line command prompt (``_text_prompt``, e.g.
        renaming a session). The label is drawn italic at the left of the
        action line above the input, in the input's own color, opposite the
        key hints.
        """
        if self._editing is not None:
            return "Editing message"
        if self._text_prompt is not None:
            return self._text_prompt[2]
        return ""

    def refresh_status_bar(self) -> None:
        """Refresh local status fields (see ``ui/status_presenter.py``)."""
        refresh_status_bar(self)

    def refresh_setup_notes(self) -> None:
        """Recompute the setup problems shown with the banner: config and role
        file errors, a missing editor, the one-time migration note. Called at
        startup and after every reload."""
        from moka_code import projects
        from moka_code.harness import roles
        from moka_code.ui.external_editor import resolve_editor
        from moka_code.ui.tui.colors import theme_problems

        sections = {name: section for section, name in settings.CONFIG_FILES.items()}
        notes = []
        for error in settings.config.load_errors:
            section = sections.get(error.split(":", 1)[0])
            notes.append(("error", f"{error} → /config {section}" if section else error))
        notes += [("error", f"{error} → /role edit") for error in roles.validate_roles()]
        workspace = getattr(getattr(self, "agent", None), "workspace", None) or os.getcwd()
        notes += [("error", f"{error} → /sandbox edit")
                  for error in projects.validate_sandboxes(workspace)]
        notes += [("warning", note) for note in projects.moved_project_notes(workspace)]
        notes += [("error", f"{problem} → /theme") for problem in theme_problems()]
        agent = getattr(self, "agent", None)
        if getattr(agent, "agents_md_error", None):
            notes.append(("error", agent.agents_md_error))
        if not resolve_editor():
            notes.append(("warning", "no $VISUAL or $EDITOR (config files open in it) → export EDITOR=…"))
        if self._migration_notice:
            notes.append(("info", self._migration_notice))
        self.chat_history_panel.setup_notes = notes

    def apply_layout_settings(self) -> None:
        """Apply the settings the layout holds on to (padding, fps), at startup
        and on ``/reload``: everything else is read where it is used."""
        pad = settings.config.ui_msg_h_padding
        panel = self.chat_history_panel
        if (panel.left_pad, panel.right_pad) != (pad, pad):
            panel.left_pad = panel.right_pad = pad
            for message in panel.messages:
                message.left_pad = message.right_pad = pad
                message.box.content_pad_left = pad
                message.box.content_pad_right = pad + message.tag_reserve
            if panel.width > 0:
                panel.on_width_change(panel.width)   # rewraps every message
        if self.compositor is not None:
            self.compositor.padding = settings.config.ui_app_global_padding
            self.compositor.fps = settings.config.ui_target_fps

    def refresh_theme(self) -> None:
        """Re-apply the active theme everywhere and force a full repaint.

        Colors are resolved when components are built, so a theme switch must
        re-resolve the chrome and every existing message, then ask the
        compositor to repaint every cell (cached frame content is stale).
        """
        self.input_component.frame_color = theme.USER
        self.input_component.content_color = theme.DEFAULT
        self.input_component.bg = theme.get_bg()
        self.input_box.fg = theme.USER
        self.input_box.bg = theme.get_bg()

        self.debug_panel.frame_color = theme.ERROR
        self.debug_panel.content_color = theme.MUTED
        self.debug_panel.fg = theme.MUTED
        self.debug_panel.bg = theme.get_bg()

        self.activity_panel.frame_color = theme.WARNING
        self.activity_panel.content_color = theme.MUTED
        self.activity_panel.fg = theme.MUTED
        self.activity_panel.bg = theme.get_bg()

        self.chat_history_panel.fg = theme.DEFAULT
        self.chat_history_panel.bg = theme.get_bg()

        self.status_bar.style = BarStyle(theme.DEFAULT, theme.get_bg(), theme.FOCUSED, padding=1)
        self.action_bar.style = BarStyle(theme.MUTED, theme.get_bg(), theme.MUTED, padding=1)

        # Modals/overlays cache their colors at construction too.
        self.input_component.refresh_theme()
        self.popup.refresh_theme()
        self.activity_popup.refresh_theme()

        self.chat_history_panel.refresh_theme()

        # Field values/colors (e.g. the server:model tint) are computed from
        # ``theme`` by the presenter, so re-run it to recolor them.
        refresh_status_bar(self)

        if self.compositor is not None:
            self.compositor.request_full_redraw()

    def _emergency_cleanup(self):
        """Emergency cleanup handler called by atexit."""
        terminal = getattr(self.compositor, "terminal", None)
        if terminal:
            try:
                terminal.cleanup(clear_screen=False)
            except Exception:
                pass


    async def _process_generation(self, user_input, user_msg, attached=()):
        """Process a single generation request.

        The event→UI mapping lives in ``ui/generation_presenter.py``.
        """
        await process_generation(self, user_input, user_msg, attached)

    def _background_waiting(self) -> bool:
        waiting = getattr(self.agent, "background_waiting", None)
        return bool(callable(waiting) and waiting())

    def on_background_done(self) -> None:
        """A background command ended (``Harness.on_background_done``). Idle,
        a turn starts to take its note (the input's draft is left alone);
        otherwise the running turn takes it between two requests, or the
        worker starts one after it."""
        self.refresh_status_bar()                       # {shells}
        if not self.is_generating() and self.message_queue.empty():
            self._ensure_worker()
            self.message_queue.put_nowait((None, None, []))

    def _kill_background(self) -> None:
        kill = getattr(self.agent, "kill_background", None)
        if callable(kill):
            kill()

    def notify_turn_end(self) -> None:
        """Ring the terminal (``ui.turn_end_notify``): a turn ended on its own
        and nothing queued follows it. A stopped turn rings nothing."""
        kind = getattr(settings.config, "ui_turn_end_notify", "")
        sequence = {"bell": "\a", "osc9": "\x1b]9;moka: turn done\x07"}.get(kind)
        if sequence:
            sys.stdout.write(sequence)
            sys.stdout.flush()

    async def agent_worker(self):
        """Process queued requests for the conversation."""
        import logging
        logger = logging.getLogger("tui")

        while not self.shutdown_event.is_set():
            try:
                # Race the queue against shutdown so Ctrl+C exits promptly even
                # while idle (otherwise this task blocks the TaskGroup forever).
                get_task = asyncio.create_task(self.message_queue.get())
                shutdown_task = asyncio.create_task(self.shutdown_event.wait())
                done, pending = await asyncio.wait(
                    (get_task, shutdown_task),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                if shutdown_task in done:
                    self.stop_generation(quitting=True)
                    return
                user_input, user_msg, attached = get_task.result()
                if getattr(user_msg, "cancelled", False):
                    continue    # unqueued (edited or cancelled) while it waited
                if getattr(user_msg, "is_queued", False):
                    user_msg.set_queued(None)
                    self._renumber_queued()

                self._active_user_msg = user_msg
                self._stop_requested = False
                self.current_generation_task = asyncio.create_task(
                    self._process_generation(user_input, user_msg, attached)
                )
                try:
                    await self.current_generation_task
                    if self.message_queue.empty() and self._background_waiting():
                        # A background command ended as the turn finished.
                        self.message_queue.put_nowait((None, None, []))
                    if self.message_queue.empty():
                        self.notify_turn_end()
                except asyncio.CancelledError:
                    # /stop cancels the generation, which surfaces here too;
                    # keep serving the queue. Anything else (shutdown) cancels
                    # the worker itself.
                    if not self._stop_requested:
                        raise
            except asyncio.CancelledError:
                self.stop_generation(quitting=True)
                return
            except Exception as error:
                logger.error("Conversation generation failed: %s", error, exc_info=True)
                self.chat_history_panel.add_message(str(error), msg_type=SysMsgError())
            finally:
                self.current_generation_task = None
                self._active_user_msg = None
                self.save_session()

    async def command_worker(self):
        """Dispatch queued slash commands independently of generation workers."""
        import logging
        logger = logging.getLogger("tui")

        while not self.shutdown_event.is_set():
            command_task = asyncio.create_task(self.command_queue.get())
            shutdown_task = asyncio.create_task(self.shutdown_event.wait())
            try:
                done, pending = await asyncio.wait(
                    (command_task, shutdown_task),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                if shutdown_task in done:
                    return
                command = command_task.result()
                logger.debug("Processing command: %s", command)
                await handle_command(self, command)
            except asyncio.CancelledError:
                return
            except Exception:
                logger.error("Command failed", exc_info=True)

    def stop_generation(self, quitting: bool = False):
        """Stop the current generation task if active. ``quitting``: moka
        exits, so a call waiting for approval stays unanswered in the saved
        session and is asked again when it is resumed (``resume_turn``)."""
        if quitting:
            self.agent.keep_pending = True
        if self.current_generation_task and not self.current_generation_task.done():
            self._stop_requested = True
            self.current_generation_task.cancel()
            return True
        return False

    def resume_turn(self) -> None:
        """A loaded conversation ends in calls without a result (moka quit
        while one waited for approval): the turn carries on
        (``Harness.resume``), asking again. Their restored lines are still in
        ``active_tool_messages`` (``generation_presenter.Replay``), so the live
        writer takes them over."""
        self._ensure_worker()
        self.message_queue.put_nowait((None, None, []))

    def _ensure_worker(self) -> None:
        if self.worker_task is None or self.worker_task.done():
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                return
            self.worker_task = asyncio.create_task(self.agent_worker())

    def _workspace(self) -> str:
        return getattr(self.agent, "workspace", None) or os.getcwd()

    def _prompt_names(self) -> list:
        return list(prompts.list_prompts(self._workspace()))

    def _prompt_descriptions(self) -> dict:
        return {name: f"{prompt.description} [{prompt.scope}]"
                for name, prompt in prompts.list_prompts(self._workspace()).items()}

    def _prompt_params(self, name: str) -> list:
        prompt = prompts.list_prompts(self._workspace()).get(name)
        return prompt.params if prompt else []

    def _enqueue_message(self, text: str, message: Message, attached=()) -> None:
        """Queue a message (with its image references) and apply queued presentation."""
        message.queued_input = (text, list(attached))     # what [s] steer sends
        if self.is_generating() and message is not self._active_user_msg:
            message.set_queued(1)
            self._renumber_queued()

        self._ensure_worker()
        self.message_queue.put_nowait((text, message, list(attached)))

    def _renumber_queued(self) -> None:
        """Number the waiting messages in the order they will be sent (steered
        ones first)."""
        waiting = [m for m in self.chat_history_panel.messages if getattr(m, "is_queued", False)]
        waiting.sort(key=lambda m: not m.steering)
        for position, message in enumerate(waiting, start=1):
            message.set_queued(position)

    def on_command_submit(self, text: str):
        """Handle execution of commands."""
        self.command_queue.put_nowait(text)
        
    def show_debug(self) -> None:
        """``/debug``: the log (what the program logged this run) full screen,
        opened at its end; ``c`` copies all of it, Esc closes."""
        from moka_code.ui.tui.layout_utils import strip_ansi, wrap_text

        lines = [strip_ansi(line).rstrip() for line in self.debug_panel.lines]
        width = max(20, (self.compositor.width if self.compositor else 80) - 2)
        shown = "\n".join(wrap_text(line, width, first_line_padding=False) for line in lines) \
            if lines else "nothing logged yet"
        self.show_popup("debug", shown, content_padding=0, fill=True, tail=True,
                        copy_text="\n".join(lines) if lines else None)

    def toggle_activity(self):
        """Toggle the activity overlay (non-conversation output)."""
        self.activity_popup.set_compositor(self.compositor)
        self.activity_popup.toggle()

    def activity(self, text: str, level: str = "info"):
        """Append output to the activity surface (persistent, not a message)."""
        self.activity_panel.log_many(str(text).splitlines() or [""])
        if self.compositor:
            self.compositor.request_render()

    def notify(self, text: str, level: str = "info", duration: float = 4.0):
        """Show a transient notice on the hint row, above the input (the status
        bar keeps its fields)."""
        color = {"error": theme.ERROR, "warning": theme.WARNING}.get(level, theme.DEFAULT)
        first_line = str(text).splitlines()[0] if str(text).splitlines() else ""
        self.flash_hint(first_line, duration, color)

    def _on_activity(self, text: str, level: str = "info"):
        """Sink for routed SysMsg-family notices: always the activity overlay;
        errors, warnings and successes then go on the notice band (an error or
        warning until its ``✕``, a success for a few seconds); the rest, and a
        ``Usage:`` reply to a mistyped command, flash on the hint row."""
        self.activity(text, level)
        if level in ("error", "warning", "success") and not str(text).startswith("Usage:"):
            self.notice_feed.post(level, text)
            self.redraw_band()
        else:
            self.notify(text, level)

    def redraw_band(self) -> None:
        draw_band(self)
        self._band_drawn_at = time.monotonic()
        if self.compositor:
            self.compositor.request_render()

    def start_job(self, label: str):
        """A background job's band line (spinner, clock, ``job.last``) until
        ``end_job``."""
        job = self.notice_feed.start(label)
        self.redraw_band()
        return job

    def end_job(self, job) -> None:
        self.notice_feed.finish(job)
        self.redraw_band()

    def flash_hint(self, text: str, duration: float = 1.5, color=None):
        """Temporarily replace the mode-line hint (e.g. "copied ✓"); the row
        shows even when it is otherwise collapsed."""
        self._hint_flash = (text, color)
        self._hint_flash_until = time.monotonic() + duration
        self._update_action_strip()

    def _handle_message_action(self, message, action: MsgAction):
        handlers = {
            MsgAction.COPY: self.handle_copy_action,
            MsgAction.PROMPT: self.handle_prompt_action,
            MsgAction.EXPAND: self.handle_fold_action,
            MsgAction.COLLAPSE: self.handle_fold_action,
            MsgAction.KILL: self.handle_kill_action,
            MsgAction.EDIT: self.handle_edit_action,
            MsgAction.CANCEL: self.handle_cancel_queued_action,
            MsgAction.STEER: self.handle_steer_action,
        }
        handler = handlers.get(action)
        if handler:
            handler(message)

    def focus_message(self, message) -> bool:
        """Select ``message`` in the transcript and scroll to it; False when
        it is no longer there."""
        panel = self.chat_history_panel
        if message not in panel.messages:
            return False
        index = panel.messages.index(message)
        self._set_app_focus("history")
        panel.set_focused_message(index)
        panel._scroll_to_show_message(index, prefer_top=True)
        self._update_action_strip()
        return True

    def _selected_message(self):
        """The currently selected message, or None."""
        index = self.chat_history_panel.focused_message_index
        messages = self.chat_history_panel.messages
        if index is None or not (0 <= index < len(messages)):
            return None
        return messages[index]

    def _prune_pasted_images(self):
        """Forget attachment data whose ``[image #N]`` marker is gone.

        Deleting a marker from the input must also drop the pending image; the
        marker is the only thing that may attach it on submit.
        """
        pasted = getattr(self, "_pasted_images", None)
        if not pasted:
            return
        text = self.input_component.text
        active = {int(n) for n in images.MARKER_RE.findall(text)}
        if active != set(pasted):
            self._pasted_images = {n: image for n, image in pasted.items() if n in active}

    def _sync_banner_slack(self) -> None:
        """The banner centers as if the action line were open, so it stays
        put when focus opens or closes it."""
        expanded_height = 2 if self.action_bar.top_pad else 1
        self.chat_history_panel.banner_slack = (
            expanded_height - self.action_bar.get_preferred_height(0))

    def _update_action_strip(self):
        """Show/hide the action line (mounted right above the input).

        It shows the selected message's actions, or, when the input is focused
        and empty, the available input prefixes as hints.
        """
        self._prune_pasted_images()
        message = self._selected_message()

        if message is not None:
            actions = list(message.get_active_actions())
            self.action_bar.set_actions([
                ActionItem(action.key, action.label,
                           callback=lambda a=action, m=message: self._handle_message_action(m, a))
                for action in actions
            ])
            panel = self.chat_history_panel
            self.action_bar.set_prefix(panel.segment_label())
            if panel.inside_group:
                hint = "↑↓ part · ← back"
            elif message.group is not None:
                hint = "↑↓ move · → parts · esc back"
            else:
                hint = self._mode_hint_default
            self.action_bar.set_hint(hint)
            self.action_bar.set_focused(False)
            self.action_bar.set_expanded(True)
        elif self._last_focus_id == "status":
            self.action_bar.set_actions([])
            self.action_bar.set_prefix("")
            self.action_bar.set_hint("←→ field · [ENTER] open · [ESC] back")
            self.action_bar.set_focused(False)
            self.action_bar.set_expanded(True)
        elif self._last_focus_id == "input":
            # Subtle right-aligned reminder of the input prefixes and the
            # history-move keys. ``@`` works mid-text; ``/``/``!`` are
            # line-start prefixes. An open ``ask`` form shows its keys instead.
            self.action_bar.set_actions([])
            self.action_bar.set_prefix("")
            self.action_bar.set_hint(
                "[ENTER] save · [ESC] cancel" if self._text_prompt is not None
                else "[ENTER] send (changes not undone) · [ESC] cancel"
                if self._editing is not None
                else self.question_form.hint(bool(self.input_component.buffer.text.strip()))
                if self.question_form is not None
                else "[/] command  [@] file  [!] prompt  [↑↓] move")
            self.action_bar.set_focused(False)
            self.action_bar.set_expanded(True)
        else:
            self.action_bar.set_focused(False)
            self.action_bar.set_expanded(False)

        # The input's alternative mode sits on the same row, opposite the key
        # hints, in the input's own color (the provider used by its bars), so
        # it reads as a mode of that field. It belongs to the input only: a
        # selected message or the status bar has its own context.
        label = (self._input_mode_label()
                 if message is None and self._last_focus_id == "input" else "")
        self.action_bar.set_label(label, color=self._input_box_fg if label else None)

        if self._hint_flash_until:
            self.action_bar.set_hint(*self._hint_flash)
            self.action_bar.set_expanded(True)

        self._sync_banner_slack()

        if self.compositor:
            self.compositor._full_redraw = True
            self.compositor.request_render()

    def show_popup(self, title: str, content: str, content_padding: int = 1, **options):
        """Show a popup overlay with the given title and content (``options``:
        ``Popup.show``'s ``fill``, ``tail``, ``copy_text``)."""
        self.popup.set_compositor(self.compositor)
        if self.modal_host is None:
            self.popup.show(title, content, content_padding=content_padding, **options)
            return
        self.popup_screen = PopupScreen(self.popup, title, content,
                                        content_padding=content_padding, **options)
        self.modal_host.present_screen(self.popup_screen)

    def show_search_modal(self, title, items, descriptions=None, footers=None,
                          on_accept=None, on_cancel=None, on_highlight=None,
                          initial_index=0, ordered=False, actions=None):
        """Present a centered, type-to-filter selection overlay.

        ``on_highlight`` fires with the selected item whenever the highlight
        moves (preview hook). Items are sorted unless ``ordered``. ``actions``
        (``search_modal.PickerAction``) are Ctrl+key actions on the highlighted
        item, shown above the list. Returns the modal (so callers can ``refresh`` it)
        or None when there is no compositor (headless).
        """
        from moka_code.ui.tui.components.search_modal import SearchModal

        if self.compositor is None:
            return None
        modal = SearchModal(compositor=self.compositor, title=title)
        # Anchor above the input, full-width, like the / and @ menus.
        modal.auto_center = False
        modal.fill_width = True
        modal.anchor = lambda: self.input_component.place_menu_above_input(modal)
        modal.open(items, descriptions=descriptions, footers=footers,
                   on_accept=on_accept, on_cancel=on_cancel,
                   on_highlight=on_highlight, initial_index=initial_index,
                   ordered=ordered, actions=actions)
        return modal

    def new_session(self) -> None:
        """Start a new saved session (at startup, /clear, /import)."""
        from moka_code.harness import sessions

        self.session_path = sessions.new_path(getattr(self.agent, "workspace", "."))
        self.session_title = None

    def prompt_text(self, placeholder: str, initial: str, on_done, *,
                    label: str) -> None:
        """Take one line from the input box: it shows ``initial``, Enter calls
        ``on_done(text)``, Esc cancels; the draft that was there comes back
        either way. ``label`` names the mode on the action line."""
        if self._text_prompt is not None:
            self._end_text_prompt(submit=False)
        self._text_prompt = (on_done, self.input_component.buffer.snapshot(), label)
        self.input_component.placeholder = placeholder
        self.input_component.update(initial)
        self.chat_history_panel.clear_focus()
        self._set_app_focus("input")

    def _end_text_prompt(self, submit: bool) -> None:
        on_done, draft, _label = self._text_prompt
        self._text_prompt = None
        text = self.input_component.buffer.expanded_text()
        self.input_component.placeholder = ""
        self.input_component.restore(draft)
        self._update_action_strip()
        if submit:
            on_done(text)

    def save_session(self, prune: bool = True) -> None:
        """Save the conversation to its session file (``context.sessions``
        most recent kept per project, pruned when ``prune``; 0 = never saved;
        never in private mode). Best effort: a failed save is logged, never
        raised into the UI."""
        from moka_code.harness import sessions

        keep = settings.config.context_sessions
        saved = getattr(self.agent, "saved_history", None)
        history = (saved() if callable(saved) else getattr(self.agent, "history", None)) or []
        # Notices alone (a sandbox or role at startup) are no conversation:
        # saving them would push a real session out of the ``keep`` most recent.
        if (keep <= 0 or self.session_path is None
                or not any(e.get("role") in ("user", "assistant") for e in history)
                or getattr(self.agent, "private", False)):
            return
        workspace = getattr(self.agent, "workspace", ".")
        try:
            role = getattr(getattr(self.agent, "role", None), "name", "agent")
            model = getattr(getattr(self.agent, "endpoint", None), "selected_model", None)
            sessions.write(self.session_path, role, history, model, self.session_title)
            if prune:
                sessions.prune(workspace, keep)
        except Exception:
            logging.getLogger("tui").warning("Could not save the session", exc_info=True)

    def paste_clipboard(self) -> None:
        """Ctrl+V: paste the clipboard into the input.

        Text is inserted like a terminal paste. An image is saved to the image
        cache and inserted as an ``[image #N]`` marker; it is attached when the
        message is sent (see ``harness.images.collect``).
        """
        content = read_clipboard()
        if content is None:
            self.notify("Clipboard is empty (or no wl-paste/xclip/xsel).", "warning")
            return
        if isinstance(content, bytes):
            try:
                image = images.store(content, images.max_bytes())
            except images.ImageError as exc:
                self.notify(f"Can't paste the image: {exc}", "warning")
                return
            n = max(self._pasted_images, default=0) + 1
            self._pasted_images[n] = image
            self.input_component.handle_input(
                PasteEvent(f"[image #{n}]", kind="image"))
            return
        self.input_component.handle_input(PasteEvent(content))

    def _collect_images(self, text: str):
        """The images *text* attaches, or ``None`` when the message is refused
        (the reason is shown and the text stays in the input)."""
        attached = images.collect(text, self._pasted_images)
        endpoint = getattr(self.agent, "endpoint", None)
        accepts = getattr(endpoint, "accepts_images", lambda: None)()
        if attached and accepts is False:
            model = getattr(endpoint, "selected_model", None) or "This model"
            self.chat_history_panel.add_message(
                f"{model} can't read images. Remove the image, or pick a vision model with /model.",
                msg_type=SysMsgWarning())
            return None
        return attached

    def on_user_submit(self, text: str):
        """Handle user input submission.

        Returns False when the message is refused, which keeps it in the input.
        """
        clean_text = text.strip()
        if not clean_text:
            return  # Ignore empty or whitespace-only input

        if clean_text.startswith('/'):
            self.on_command_submit(unmention(clean_text))
            return

        if getattr(self.agent, "sandbox_required", lambda: False)():
            # The notice band says why and how to fix it.
            self.flash_hint("can't send: this role requires a sandbox", 3.0, theme.ERROR)
            return False

        # ``!name args`` expands a prompt file; the expansion is what is sent,
        # shown folded to the call; the typed call is what [e] edit puts back.
        typed, expansion = text, None
        try:
            expansion = prompts.expand(text, self._workspace(), clean_args=unmention)
        except prompts.PromptError as error:
            self.chat_history_panel.add_message(str(error), msg_type=SysMsgError(), title="prompt")
            return False
        if expansion is not None:
            text = expansion.text

        self._ensure_worker()

        if clean_text.lower() in ["exit", "quit", "q"]:
            if self.compositor:
                self.compositor.running = False
        else:
            import logging
            logger = logging.getLogger("tui")
            logger.info(f"User submitted: {text[:50]}...")

            attached = self._collect_images(text)
            if attached is None:
                return False
            self._pasted_images = {}
            # Sending an edit is when what follows the edited message goes.
            self.commit_edit()

            # Create user message and queue it
            user_msg = self.chat_history_panel.add_user_message(
                text, attached, queued=self.is_generating(), prompt=expansion)
            user_msg.draft = (typed, list(attached))    # what [e] puts back in the input

            self._enqueue_message(text if expansion is not None else unmention(text),
                                  user_msg, attached)
            
            # Enable auto-scroll to show the new message
            self.chat_history_panel.auto_scroll = True

    def _update_focus_states(self):
        """Update focus states of components based on _last_focus_id."""
        # Default to input focus if nothing is focused
        if self._last_focus_id is None:
            self._last_focus_id = "input"

        self._focus_scope.manager.focus(_FOCUS_IDS.index(self._last_focus_id))

    def _set_input_focus(self, focused: bool):
        self.input_component.set_focused(focused)
        self.input_box.set_focused(focused)

    def _set_history_focus(self, focused: bool):
        self.chat_history_panel.set_keyboard_focus(focused)

    def _set_status_focus(self, focused: bool):
        """Keyboard focus on the status bar: one picker value drawn inverted."""
        fields = self._status_fields()
        if not focused or not fields:
            self.status_bar.set_focused_value(None)
        elif self.status_bar.focused_value not in fields:
            self.status_bar.set_focused_value(fields[0])

    def _status_fields(self) -> list[str]:
        """The status bar values with a picker, as shown left to right."""
        return [name for name in self.status_bar.shown_values() if name in STATUS_PICKERS]

    def _handle_status_input(self, event) -> bool:
        """←/→ pick a value, Enter opens its picker, ↑/Esc go back to the input;
        any other key goes to the input."""
        if not isinstance(event, (str, KeyEvent)):
            return False
        key = event.key if isinstance(event, KeyEvent) else event
        fields = self._status_fields()
        current = self.status_bar.focused_value
        if key in ('\x1b[C', '\x1b[D') and fields:
            index = fields.index(current) if current in fields else 0
            index = max(0, min(len(fields) - 1, index + (1 if key == '\x1b[C' else -1)))
            self.status_bar.set_focused_value(fields[index])
            return True
        self._set_app_focus("input")
        if key in ('\r', '\n'):
            if current in fields:
                self.on_command_submit(STATUS_PICKERS[current])
            return True
        if key in ('\x1b', '\x1b[A'):
            return True
        return self.input_component.handle_input(event)

    def _set_app_focus(self, focus_id: str):
        if focus_id not in _FOCUS_IDS:
            raise ValueError(f"Unknown application focus target: {focus_id}")
        self._last_focus_id = focus_id
        self._focus_scope.manager.focus(_FOCUS_IDS.index(focus_id))
        self._update_focus_states()
        self._update_action_strip()

    def handle_global_input(self, event: Any) -> bool:
        """Handle focus logging and input dispatch with navigation between input and history."""
        
        # Advance the status-bar spinner while .local resolution or model
        # name discovery is pending. The input cursor blink is driven by the
        # input component's own handle_input(TickEvent) path.
        if isinstance(event, TickEvent):
            from moka_code.harness.endpoint import is_local_resolution_pending
            agent = self.agent
            endpoint = getattr(agent, "endpoint", None)
            if endpoint is not None and (
                is_local_resolution_pending(endpoint._original_base_url)
                or getattr(endpoint, "_connection_state", None) == "checking"
            ):
                self._status_spinner_frame += 1
                self.refresh_status_bar()
            # Restore the mode line after a transient flash (e.g. "copied").
            if self._hint_flash_until and time.monotonic() >= self._hint_flash_until:
                self._hint_flash_until = 0.0
                self._update_action_strip()
            # A job's spinner and clock, a success's end: redraw the band ~10x/s.
            if self.notice_feed.live() and time.monotonic() - self._band_drawn_at >= 0.1:
                self.redraw_band()
            return False

        # Handle keyboard navigation between input and history
        if isinstance(event, (str, KeyEvent)):
            key = event.key if isinstance(event, KeyEvent) else event

            # Terminal window focus reports: drop the visible focus while the
            # window is in the background, restore it when it comes back.
            if key in ('\x1b[I', '\x1b[O'):
                window_focused = key == '\x1b[I'
                if self._last_focus_id == "input":
                    self._set_input_focus(window_focused)
                elif self._last_focus_id == "history":
                    self._set_history_focus(window_focused)
                if self.compositor:
                    self.compositor.request_render()
                return True

            if key == '\x16' and self._last_focus_id == "input":  # Ctrl+V
                self.paste_clipboard()
                return True

            if self._last_focus_id == "input" and self.input_component.has_active_completion():
                if key in ('\x1b', '\x1b[A', '\x1b[B', '\t', '\r', '\n'):
                    return self.input_component.handle_input(event)

            # A ``prompt_text`` line ends on Enter (kept) or Esc (cancelled).
            if (self._text_prompt is not None and self._last_focus_id == "input"
                    and key in ('\r', '\n', '\x1b')):
                self._end_text_prompt(submit=key != '\x1b')
                return True

            # Esc from the input leaves an edit of a sent message: nothing cut.
            if key == '\x1b' and self._editing is not None and self._last_focus_id == "input":
                self.cancel_edit()
                return True

            # An open ``ask`` form takes its keys from the input.
            if (self.question_form is not None and self._last_focus_id == "input"
                    and question_form.handle_key(self, key)):
                return True

            # Tab cycles roles and Shift+Tab sandboxes, through the commands so
            # their busy checks and messages apply; the draft (an edit of a
            # sent message too) stays. An open completion menu took Tab above.
            if key == '\t':
                self.on_command_submit(next_role_command(self))
                return True
            if key == '\x1b[Z':
                command = next_sandbox_command(self)
                if command:
                    self.on_command_submit(command)
                else:
                    self.flash_hint("no sandbox defined (/sandbox create)")
                return True

            # ESC while a response is generating is /stop.
            if key == '\x1b' and self.is_generating() and not (
                    self._last_focus_id == "input" and self.input_component.has_active_completion()):
                self.stop_generation()
                return True

            # ESC while the input is focused (and nothing is being completed)
            # does not leave the input.
            if key == '\x1b' and self._last_focus_id == "input":
                return True

            # In history, ESC peels one layer first (mouse selection, split
            # segment, selected message). Once nothing is focused there, ESC
            # returns to the input.
            if key == '\x1b' and self._last_focus_id == "history":
                panel = self.chat_history_panel
                if (panel.selection.has_selection or panel.inside_group
                        or panel.focused_message_index is not None):
                    return False        # ChatHistoryPanel handles this layer
                self._set_app_focus("input")
                return True

            # Enter on a message that folds (thought, tool output, !prompt)
            # toggles it, like ``o``.
            if (key == '\r' and self._last_focus_id == "history"
                    and self.chat_history_panel.toggle_focused()):
                return True

            # Shortcuts to focus input: 'i' or Enter (when not already in input)
            if (key == 'i' or key == '\r') and self._last_focus_id == "history":
                self.chat_history_panel.clear_focus()
                self._set_app_focus("input")
                return True
            
            if key == '\x1b[A':  # Up arrow
                # If input has focus and cursor is on first line, move to history
                if self._last_focus_id == "input" and self.input_component.is_cursor_on_first_line():
                    # Focus the last message (or the first message if list is empty)
                    if self.chat_history_panel.messages:
                        self.chat_history_panel.set_focused_message(len(self.chat_history_panel.messages) - 1)
                        self._set_app_focus("history")
                        return True
                # Otherwise, let the event pass through to the active component
            
            elif key == '\x1b[B':  # Down arrow
                # From the input's last line: down to the status bar.
                if (self._last_focus_id == "input" and self.input_component.is_cursor_on_last_line()
                        and self._status_fields()):
                    self._set_app_focus("status")
                    return True
                # In history, at the last message: back to the input.
                if self._last_focus_id == "history" and self.chat_history_panel.focused_message_index is not None:
                    if self.chat_history_panel.at_last_message():
                        # At the bottom of history, switch to input
                        self.chat_history_panel.clear_focus()
                        self._set_app_focus("input")
                        return True
                # Otherwise: if in input, let DOWN work normally for cursor movement
                # If in history (not at bottom), let it navigate messages normally

            elif key in ('\x1b[5;5~', '\x1b[6;5~'):  # Ctrl+PgUp/PgDn: start/end, any focus
                panel = self.chat_history_panel
                (panel.scroll_to_start if key == '\x1b[5;5~' else panel.scroll_to_end)()
                return True

            elif key == '\x1b[5~':  # PgUp: from the input, the last user message
                if self._last_focus_id == "input":
                    if self.chat_history_panel.move_focus_to_user(-1):
                        self._set_app_focus("history")
                    return True

            elif key == '\x1b[6~':  # PgDn: past the last user message, the input
                panel = self.chat_history_panel
                if self._last_focus_id == "history" and panel.focused_message_index is not None:
                    if not panel.move_focus_to_user(1):
                        panel.clear_focus()
                        self._set_app_focus("input")
                    return True
        
        # Handle mouse click focus changes
        if isinstance(event, MouseEvent):
            # Clicks on the notice band (its ``✕`` hides a notice).
            if self.notice_band.handle_input(event):
                return True
            # The transcript's new-content pill (focus stays where it is).
            if self.chat_history_panel.click_pill(event):
                return True
            # Clicks on the action line dispatch actions.
            if self.action_bar.expanded and (
                self.action_bar.x <= event.x < self.action_bar.x + self.action_bar.width
                and self.action_bar.y <= event.y < self.action_bar.y + self.action_bar.height
            ):
                return self.action_bar.handle_input(event)

            # Ignore wheel scroll events for focus purposes — they shouldn't
            # change focus, only scroll the panel under the cursor.
            if event.pressed and event.button not in (64, 65):
                # A click on the status value that already has focus opens it.
                focused_value = (self.status_bar.focused_value
                                 if self._last_focus_id == "status" else None)
                clicked_focus = self._focus_scope.focus_at(event.x, event.y)
                # Clicking the input box (including its top/bottom bars) or the
                # status bar should always return focus to the input field.
                in_input_box = (
                    self.input_box.x <= event.x < self.input_box.x + self.input_box.width
                    and self.input_box.y <= event.y < self.input_box.y + self.input_box.height
                )
                if not clicked_focus and in_input_box:
                    # Clicking the input box (bars or field) focuses input.
                    self._set_app_focus("input")
                    self.chat_history_panel.clear_focus()
                    return True
                elif clicked_focus:
                    target_id = _FOCUS_IDS[self._focus_scope.focused_index]
                    if target_id == "status":
                        clicked = self.status_bar.value_at(event.x)
                        if clicked is not None and clicked == focused_value:
                            return self._handle_status_input("\r")
                        if clicked in STATUS_PICKERS:
                            self.status_bar.set_focused_value(clicked)
                    if target_id == "input":
                    # Clear focused message when clicking input
                        self.chat_history_panel.clear_focus()
                    
                    if target_id != self._last_focus_id:
                    # Log focus change
                        import logging
                        logger = logging.getLogger("harness")
                        logger.info(f"[UI] Focus changed to: {target_id}")
                        self._set_app_focus(target_id)
            
        # Normal events are dispatched by EventRouter to the active focus target.
        return False


    def render(self, _force_full=False):
        if not self.compositor or self.compositor.width == 0 or self.compositor.height == 0:
            return

        self.compositor.buffer.clear()
        self.root.set_layout(0, 0, self.compositor.width, self.compositor.height)
        self.root.render(self.compositor.buffer)
        
        # Use Buffer's built-in render method
        output = self.compositor.buffer.render()
        sys.stdout.write(output)
        sys.stdout.flush()

    async def run(self):
        """Run the TUI application."""
        import logging
        logger = logging.getLogger("tui")
        logger.info("Starting moka TUI application")
        
        # Start the harness services if available
        if hasattr(self.agent, 'start'):
            self.agent.start()
            logger.info("Agent started")
        
        # Discover every configured server's models in the background (the
        # active one first, then its connection check), whether or not a
        # model is selected yet.
        endpoint = getattr(self.agent, "endpoint", None)
        if endpoint is not None:
            from moka_code.harness.endpoint import prewarm_local_resolution
            prewarm_local_resolution(endpoint._original_base_url)

        async def _prewarm_and_refresh():
            from moka_code import settings
            from moka_code.harness.endpoint import refresh_catalog

            if endpoint is not None:
                await refresh_catalog([endpoint.name])
                self.refresh_status_bar()
                await endpoint.prewarm_connection()
            await refresh_catalog([n for n in settings.config.servers
                                   if endpoint is None or n != endpoint.name])
            auto_select(self)
            self.refresh_status_bar()

        asyncio.ensure_future(_prewarm_and_refresh())

        chat_screen = ChatScreen(
            self.chat_history_panel,
            self.input_box,
            self._focus_scope,
            self.status_bar,
            self.action_bar,
            self.notice_band,
            reserved_rows=lambda: question_form.reserved_rows(self),
        )
        self.root = chat_screen.root  # Store root for global handler
        # Read fps at construction time (not import time) so config changes apply.
        self.compositor = Compositor(self.root, fps=settings.config.ui_target_fps,
                                     shutdown_event=self.shutdown_event)
        self.apply_layout_settings()
        self.modal_host = ModalHost(self.compositor)
        self._focus_scope.enter()

        self.reset_stream_revealer()
        # Always registered: ``stream_smoothing`` may be turned on by /reload,
        # and the callback does nothing while it is off.
        self.compositor.add_frame_callback(self._on_frame)
        
        self.compositor.event_router.set_interceptor(self.handle_global_input)
        self.compositor.event_router.set_focus_scope(self._focus_scope)

        # Set compositor for all panels
        self.chat_history_panel.set_compositor(self.compositor)
        self.input_component.set_compositor(self.compositor)
        
        self.chat_history_panel.on_action = self._handle_message_action
        
        # Set initial focus states
        self._update_focus_states()
        self._update_action_strip()
        self.refresh_status_bar()
        if self._resume_on_start:
            self.on_command_submit("/session")

        # Start background server status check (non-blocking). No status
        # message is added to the conversation — the status bar reflects it.
        async def background_startup_check():
            status = await self.agent.get_status()
            self.refresh_status_bar()
            logger.info(f"Server status online: {status['online']}")

        async def idle_probe():
            """Every minute with nothing pending on the LLM side, reprobe the
            current server (every server when none is selected) so the status
            follows a server that went down or came up."""
            from moka_code.ui.commands.base import reprobe

            while True:
                try:
                    await asyncio.wait_for(self.shutdown_event.wait(), IDLE_PROBE_SECONDS)
                    return
                except asyncio.TimeoutError:
                    pass
                endpoint = getattr(self.agent, "endpoint", None)
                if self.is_generating() or getattr(endpoint, "_in_flight", 0):
                    continue
                # Not awaited: a slow server must not hold the exit.
                asyncio.ensure_future(
                    reprobe(self, [endpoint.name] if endpoint is not None else None))

        async def shutdown_watcher():
            """Cancel an in-flight generation once Ctrl+C requests shutdown."""
            await self.shutdown_event.wait()
            self.stop_generation(quitting=True)
            self._kill_background()

        # Run all tasks
        try:
            async with asyncio.TaskGroup() as tg:
                startup_task = tg.create_task(background_startup_check())

                async def ui_loop():
                    await self.compositor.run()
                    # However the UI stopped (/exit, "exit", Ctrl+C), the rest
                    # stops too: the workers wait for the shutdown event, and a
                    # status probe of a slow server must not hold the exit.
                    self.shutdown_event.set()
                    startup_task.cancel()

                tg.create_task(ui_loop())
                tg.create_task(self.command_worker())
                # Recorded so ``_ensure_worker`` never starts a second worker:
                # two workers on one queue ran generations concurrently.
                self.worker_task = tg.create_task(self.agent_worker())
                tg.create_task(shutdown_watcher())
                tg.create_task(idle_probe())
        except Exception:
            # On exception, cleanup without clearing screen to preserve traceback
            if self.compositor and self.compositor.terminal:
                self.compositor.terminal.cleanup(clear_screen=False)
            
            # Clean shutdown
            if hasattr(self.agent, 'stop'):
                self.agent.stop()
            
            # Re-raise to display traceback
            raise
        finally:
            self._kill_background()
            # Normal exit cleanup (clear screen OK)
            if self.compositor and self.compositor.terminal:
                self.compositor.terminal.cleanup(clear_screen=True)
            self.save_session()
            
            # Clean shutdown
            if hasattr(self.agent, 'stop'):
                self.agent.stop()