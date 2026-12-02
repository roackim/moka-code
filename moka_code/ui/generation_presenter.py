"""Maps harness generation events onto transcript messages.

``TranscriptWriter`` turns harness events into transcript messages. It is the
one place the transcript of a turn is drawn: live, ``process_generation`` feeds
it one ``agent.chat()`` stream; on resume / import, ``Replay`` feeds it the
events ``sessions.turn_events`` rebuilds from history, so a resumed
conversation looks as it did live.

Streamed text (Token/Reasoning) is routed through the app's revealer when
smoothing is enabled: the message stores the canonical arrived text via
``ingest`` while the revealer paces how much of it is rendered. Hard boundaries
(tool calls, permission requests, errors, reasoning↔content switches) flush the
revealer synchronously before the next block so ordering always wins.
"""
from __future__ import annotations

import asyncio
import json
import logging

from moka_code.harness import ask, events, sessions
from moka_code.ui import question_form
from moka_code.ui.chat_message import Message, thought_worth_showing
from moka_code.ui.tui.msg_types import (
    AssistantMsg,
    BackgroundMsg,
    QuestionMsg,
    SysMsg,
    SysMsgError,
    ThinkingMsg,
    ToolCallMsg,
)

logger = logging.getLogger("tui")

# A tool line's status per result outcome; any other outcome is an error.
_TOOL_STATUS = {"completed": "completed", "denied": "denied", "cancelled": "cancelled",
                "stopped": "cancelled", "unknown": "unknown"}


class TranscriptWriter:
    """Draws one turn's events as transcript messages (see the module doc)."""

    def __init__(self, app, user_msg=None, smoothing: bool = False):
        self.app = app
        self.chat = app.chat_history_panel
        self.user_msg = user_msg
        self.smoothing = smoothing
        # The wait-phase message: "processing" while context is ingested, then
        # in flight. It settles into a collapsed "thought for Xs" summary above
        # the answer when the model reasoned, and is removed when it did not.
        self.current_msg = None
        self.current_msg_type = None
        # The assistant text message for the current model response. Content
        # may resume after a tool-call delta (providers interleave them), so all
        # of a response's content must land in this one message rather than
        # being sliced around the tool line. Reset at each ``Start(assistant)``.
        self.response_text_msg = None
        # Every answer message of this turn, split into prose / code / table
        # segments once complete (see ``ChatHistoryPanel.split_answer``).
        self.answer_msgs = []
        self.current_harness_ids = []
        self.status_is_processing = False
        # ``ask`` calls being streamed: no draft line, the record is theirs.
        self.ask_drafts: set = set()
        # The record of the current run of ``ask`` calls (one message, a
        # ``question → answer`` line per call) and the questions asked but not
        # answered yet, by call id (``stopped`` if the turn ends first).
        self.ask_record = None
        self.ask_lines: list = []
        self.asked: dict = {}
        self._handlers = {
            events.Steered: self.on_steered,
            events.BackgroundDone: self.on_background_done,
            events.Start: self.on_start,
            events.Reasoning: self.on_reasoning,
            events.Token: self.on_token,
            events.ToolCallDraft: self.on_tool_call_draft,
            events.ToolCall: self.on_tool_call,
            events.Questions: self.on_questions,
            events.PermissionRequest: self.on_permission_request,
            events.ToolStarted: self.on_tool_started,
            events.ToolOutput: self.on_tool_output,
            events.ToolResult: self.on_tool_result,
            events.Usage: self.on_usage,
            events.Notice: self.on_notice,
            events.CompactionStarted: self.on_compaction,
            events.CompactionText: self.on_compaction,
            events.Compacted: self.on_compaction,
            events.CompactionFailed: self.on_compaction,
            events.Error: self.on_error,
        }

    def handle(self, event) -> None:
        handler = self._handlers.get(type(event))
        if handler is not None:
            handler(event)

    # -- text ---------------------------------------------------------------

    def begin_text_message(self, msg: Message) -> None:
        if self.smoothing:
            self.app.start_stream_message(msg)

    def emit_text(self, text: str) -> None:
        if self.smoothing:
            self.current_msg.ingest(text)
            self.app.stream_ingest(text)
        else:
            self.current_msg.append(text)

    def flush_text(self) -> None:
        if self.smoothing:
            self.app.flush_stream()

    def open_placeholder(self) -> None:
        """Context ingestion happens before the first harness event, so the
        wait-phase message opens first: otherwise the UI looks frozen."""
        self.current_msg = self.chat.add_message("", msg_type=ThinkingMsg())
        self.current_msg.set_collapsed(True)
        self.current_msg.begin_phase("processing")
        self.current_msg_type = ThinkingMsg
        self.status_is_processing = True
        self.begin_text_message(self.current_msg)

    def _open_thinking(self) -> None:
        self.end_status_message()
        self.current_msg = self.chat.add_message(
            "", msg_type=ThinkingMsg(), harness_message_ids=self.current_harness_ids)
        # Thinking folds to a single line by default; expand on focus.
        self.current_msg.set_collapsed(True)
        self.current_msg_type = ThinkingMsg
        self.begin_text_message(self.current_msg)

    def end_status_message(self) -> None:
        """Finalize the current text/status message at a hard boundary.

        A wait-phase message whose reasoning is too short to earn a line
        (``ui.thought_min_tokens``) was only a "waiting" indicator: it is
        removed rather than left as a near-empty "thought" line.
        """
        # Drain the revealer first, unconditionally: pending streamed text must
        # be released before the boundary even when the current message was
        # already handed off (otherwise its last chunk surfaces only later).
        self.flush_text()
        if self.current_msg is None:
            return
        if (isinstance(self.current_msg.type, ThinkingMsg)
                and not thought_worth_showing(self.current_msg.base_text)):
            self.chat.remove_message(self.current_msg)
        else:
            self.current_msg.finalize()
        self.current_msg = None
        self.current_msg_type = None

    def _end_text(self) -> None:
        """Before a tool line or a record: release and close the text above."""
        self.flush_text()
        if self.current_msg_type in (ThinkingMsg, AssistantMsg) and self.current_msg:
            self.end_status_message()

    # -- events -------------------------------------------------------------

    def on_steered(self, event: events.Steered) -> None:
        self.app.on_steered(event.key, event.message_id)

    def on_background_done(self, event: events.BackgroundDone) -> None:
        note = self.chat.add_message(event.label, msg_type=BackgroundMsg(),
                                     harness_message_ids=[event.message_id])
        if self.status_is_processing and self.current_msg in self.chat.messages:
            # Above the wait line, which becomes the request it starts.
            self.chat.move_message(note, self.chat.messages.index(self.current_msg))
        self.app.refresh_status_bar()            # {shells}

    def on_start(self, event: events.Start) -> None:
        self.current_harness_ids = [event.message_id]
        logger.debug(f"Start: {event.role} with ID {event.message_id}")
        if event.role == "user":
            # Link the user message that was passed through the queue.
            if self.user_msg is not None and not self.user_msg.harness_message_ids:
                self.user_msg.harness_message_ids = [event.message_id]
            return
        # A new assistant response begins: its content is a fresh message
        # even if the previous response was split by tools.
        self.response_text_msg = None
        self._end_ask_run()
        if self.status_is_processing and self.current_msg_type is ThinkingMsg:
            # Context is ingested and the request is in flight.
            self.status_is_processing = False
            self.current_msg.harness_message_ids = self.current_harness_ids
            self.current_msg.begin_phase("thinking")
        else:
            # A later response (after tool calls) opens a fresh one.
            self._open_thinking()
            self.current_msg.begin_phase("thinking")

    def on_reasoning(self, event: events.Reasoning) -> None:
        if self.current_msg_type != ThinkingMsg:
            self._open_thinking()
        self.current_msg.begin_phase("thinking")
        if event.seconds is not None:
            self.current_msg.set_phase_seconds(event.seconds)
        self.emit_text(event.text)

    def on_token(self, event: events.Token) -> None:
        # All content of one assistant response belongs to a single message.
        # If content resumes after a tool-call draft opened (providers
        # interleave content and tool-call deltas), append to that response's
        # message rather than slicing a second one out below the tool line.
        if self.current_msg_type != AssistantMsg:
            if self.response_text_msg is None:
                self.end_status_message()
                self.response_text_msg = self.chat.add_message(
                    "", msg_type=AssistantMsg(), harness_message_ids=self.current_harness_ids)
                self.answer_msgs.append(self.response_text_msg)
            self.current_msg = self.response_text_msg
            self.current_msg_type = AssistantMsg
            self.begin_text_message(self.current_msg)
        self.emit_text(event.text)

    def _tool_line(self, tool_id: str) -> Message:
        """The line of call ``tool_id``, opened if it has none yet."""
        msg = self.app.active_tool_messages.get(tool_id)
        if not msg:
            msg = self.chat.add_message(
                "", msg_type=ToolCallMsg(), harness_message_ids=self.current_harness_ids)
            self.app.active_tool_messages[tool_id] = msg
        return msg

    def on_tool_call_draft(self, event: events.ToolCallDraft) -> None:
        if event.name == ask.NAME or event.id in self.ask_drafts:
            self.ask_drafts.add(event.id)       # later pieces may come without the name
            return
        # A tool call's arguments are still streaming: open (or refresh) the
        # tool line itself, which grows live (e.g. ``+12 lines``) instead of
        # hanging on the thinking message. The text above is finalized now;
        # content resuming after the draft still goes back into
        # ``response_text_msg`` (this line never takes over ``current_msg``).
        self.end_status_message()
        self._end_ask_run()
        msg = self._tool_line(event.id)
        msg.tool_name = event.name or msg.tool_name
        msg.tool_args = event.args
        msg.set_tool_status("drafting")
        msg.rebuild_tool_display()

    def on_tool_call(self, event: events.ToolCall) -> None:
        # Drain any pending streamed text before the call (ordering beats
        # smoothing), even if the text message was already handed off.
        if event.name == ask.NAME:
            # No tool line: the record (``on_tool_result``) is an ask's.
            self._end_text()
            question = _question(event.id, event.args)
            if question is not None:
                self.asked[event.id] = question
            return
        preserve_active_text_stream = self.current_msg_type in (ThinkingMsg, AssistantMsg)
        self._end_text()
        self._end_ask_run()
        msg = self._tool_line(event.id)
        msg.tool_name = event.name or msg.tool_name
        msg.tool_args = event.args
        # Complete, awaiting its permission decision (no clock yet).
        msg.tool_status = None
        msg.rebuild_tool_display()
        if not preserve_active_text_stream:
            self.current_msg = msg
            self.current_msg_type = type(msg.type)

    def on_questions(self, event: events.Questions) -> None:
        """The form opens for a run of ``ask`` calls (live only)."""
        self._end_text()
        for question in event.items:
            self.asked.setdefault(question.id, question)
        question_form.open_form(self.app, event.items)

    def on_permission_request(self, event: events.PermissionRequest) -> None:
        self._end_text()
        msg = self._tool_line(event.id)
        msg.tool_name = event.name
        msg.tool_args = event.args
        msg.tool_diff = event.diff or None
        msg.tool_rule = event.rule
        # Decided by the role: it runs. Else the user decides in the form
        # above the input; the line waits unfolded.
        msg.set_tool_status("running" if event.auto else "asking")
        msg.rebuild_tool_display()
        if not event.auto:
            question_form.open_permission(self.app, msg, event.rule)
        self.current_msg = msg
        self.current_msg_type = type(msg.type)

    def on_tool_started(self, event: events.ToolStarted) -> None:
        self.app.refresh_status_bar()           # {shells}

    def on_tool_output(self, event: events.ToolOutput) -> None:
        # Interim output from a running tool (bash streaming): the last lines
        # show under the running line; the activity surface keeps the full log.
        msg = self.app.active_tool_messages.get(event.id)
        if msg is not None:
            msg.append_live_output(event.data)
        text = event.data.rstrip("\n")
        if text:        # one event may carry many lines (merged output)
            tag = f"[{event.name}:{event.stream}]"
            self.app.activity("\n".join(f"{tag} {line}" for line in text.split("\n")))

    def on_tool_result(self, event: events.ToolResult) -> None:
        if event.name == ask.NAME:
            self._ask_result(event)
            return
        msg = self.app.active_tool_messages.pop(event.id, None)
        if msg:
            msg.tool_name = event.name
            # The outcome (denied / error reason / exit code) is on the
            # collapsed line; the full output stays behind ``o``.
            msg.tool_output = event.output
            msg.tool_rule = event.rule
            msg.tool_message = event.message
            msg.set_tool_status(_TOOL_STATUS.get(event.outcome, "error"))
            msg.finalize()
        self.app.refresh_status_bar()           # {shells}

    def on_usage(self, event: events.Usage) -> None:
        # Usage arrived: the status bar's context and cost follow it.
        self.app.refresh_status_bar()

    def on_notice(self, event: events.Notice) -> None:
        self.chat.add_message(
            event.message, msg_type=SysMsgError() if event.level == "error" else SysMsg(),
            title="compact")

    def on_compaction(self, event) -> None:
        if (isinstance(event, events.CompactionStarted)
                and self.current_msg_type is ThinkingMsg and self.current_msg is not None
                and not self.current_msg.base_text.strip()):
            # The request waits for the compaction: its empty "waiting" line
            # goes, and the request opens a fresh one after it.
            self.chat.remove_message(self.current_msg)
            self.current_msg = None
            self.current_msg_type = None
            self.status_is_processing = False
        self.chat.on_compaction(event, self.app.agent.history)
        if isinstance(event, events.Compacted):
            self.app.refresh_status_bar()

    def on_error(self, event: events.Error) -> None:
        self.end_status_message()
        if self.smoothing:
            self.app.disengage_stream()
        self.chat.add_message(event.message, msg_type=SysMsgError())

    # -- ask records --------------------------------------------------------

    def _ask_result(self, event: events.ToolResult) -> None:
        if event.outcome == "error":    # the model gets the error and may ask again
            self.app.notify(f"ask: {event.output}", "warning")
            return
        question = self.asked.pop(event.id, None)
        if question is not None:
            self._ask_line(question, *_ask_answer(event))

    def _ask_line(self, question: events.Question, answer: str, answered: bool) -> None:
        """Add a ``question → answer`` line to the run's record."""
        if self.ask_record is None:
            self.ask_record = self.chat.add_message(
                "", msg_type=QuestionMsg(), harness_message_ids=self.current_harness_ids)
            self.ask_lines = []
        self.ask_lines.append(question_form.record_line(question.question, answer, answered))
        self.ask_record.replace_text("\n".join(line for line, _spans in self.ask_lines))
        self.ask_record.set_line_spans(self.ask_lines)

    def _end_ask_run(self) -> None:
        self.ask_record = None
        self.ask_lines = []

    # -- end ----------------------------------------------------------------

    def finish(self) -> None:
        """The turn is over: an ``ask`` still unanswered reads ``stopped``;
        complete answers split now (one still revealing splits when the frame
        callback finalizes it, ``chatTUI._finalize_stream``)."""
        for question in self.asked.values():
            self._ask_line(question, "stopped", False)
        self.asked.clear()
        for answer in self.answer_msgs:
            if answer.finalized:
                self.chat.split_answer(answer)

    def finalize_active_tools(self, status: str) -> None:
        """Close any tool message left in flight when generation ends.

        A dropped stream or a cancel can end a generation between a tool draft
        and its result; without this the line would stay live forever.
        """
        for tool_id in list(self.app.active_tool_messages):
            msg = self.app.active_tool_messages.pop(tool_id, None)
            if msg is None:
                continue
            if msg.tool_state() in ("drafting", "asking", "running"):
                msg.set_tool_status(status)
            msg.finalize()


def _question(call_id: str, args: str):
    """The question of an ``ask`` call, or None when its arguments are invalid."""
    try:
        question = ask.parse(call_id, json.loads(args or "{}"))
    except (json.JSONDecodeError, TypeError):
        return None
    return question if isinstance(question, events.Question) else None


def _ask_answer(event: events.ToolResult) -> tuple:
    """``(answer, answered)`` of an ``ask`` result for its record line."""
    if event.outcome == "completed":
        return question_form.answer_summary(event.answer), True
    words = {"cancelled": "dismissed", "stopped": "stopped"}
    return words.get(event.outcome, "—"), False


class Replay:
    """Draws a loaded history's assistant entries through ``TranscriptWriter``
    (the caller adds the rest in order). A call left without a result stays
    in ``app.active_tool_messages``: ``Harness.resume`` asks again and the
    live writer takes that line over."""

    def __init__(self, app, history):
        app.active_tool_messages.clear()        # a new conversation's
        self.writer = TranscriptWriter(app)
        self.results = sessions.tool_results(history)

    def assistant(self, entry) -> None:
        for event in sessions.turn_events(entry, self.results):
            self.writer.handle(event)

    def boundary(self) -> None:
        """Between two turns (a user message): close the text above."""
        self.writer.end_status_message()

    def finish(self) -> None:
        self.writer.end_status_message()
        self.writer.finish()


async def process_generation(app, user_input, user_msg, attached=()) -> None:
    """Process a single generation request, mapping events to messages.

    ``attached``: image references sent with the user message.
    """
    logger.info(f"Starting generation for user input: {(user_input or '(resumed turn)')[:50]}...")

    chat = app.chat_history_panel
    agent = app.agent
    app.refresh_status_bar()

    if hasattr(app, "reset_stream_revealer"):
        app.reset_stream_revealer()
    smoothing = getattr(app, "stream_revealer", None) is not None
    writer = TranscriptWriter(app, user_msg, smoothing)
    writer.open_placeholder()
    natural_done = False
    aborted_status = "cancelled"

    expansion = getattr(user_msg, "prompt", None)
    # No input: a resumed turn carries on (``chatTUI.resume_turn``).
    stream = agent.resume() if user_input is None else agent.chat(
        user_input, list(attached), prompt=expansion.meta if expansion is not None else None)
    try:
        async for event in stream:
            if isinstance(event, events.Done):
                # Let the revealer drain over its remaining window; the frame
                # callback finalizes once it is empty. The wait-phase message
                # stays and reads "thought for Xs".
                if (writer.current_msg_type is ThinkingMsg
                        and writer.current_msg is not None
                        and not thought_worth_showing(writer.current_msg.base_text)):
                    writer.end_status_message()     # nothing worth a line was reasoned
                elif smoothing and writer.current_msg_type in (ThinkingMsg, AssistantMsg):
                    app.defer_stream_finalize()
                natural_done = True
            else:
                if isinstance(event, events.Error):
                    aborted_status = "error"
                writer.handle(event)

            # Follow the end; auto-focus the input when new messages arrive,
            # unless the user has focused a message.
            if chat.auto_scroll:
                chat.scroll_offset = 0
                if app._last_focus_id != "input" and chat.focused_message_index is None:
                    app._set_app_focus("input")

            # Yield to let the compositor render the update
            await asyncio.sleep(0)

    except asyncio.CancelledError:
        # Close the harness stream now (not at garbage collection) so it can
        # stop its running tool and repair history before the next turn.
        aclose = getattr(stream, "aclose", None)
        if aclose is not None:
            await aclose()
        # A plain SysMsg notice (ANSI codes appended to an answer would show
        # as literal text in its markdown).
        writer.end_status_message()
        if smoothing:
            app.disengage_stream()
        chat.add_message("[Generation stopped]", msg_type=SysMsg())
        raise

    finally:
        # Backstop for torn-down/aborted streams. On a natural Done with
        # smoothing on, the frame callback owns finalization so the reveal can
        # finish animating; otherwise finalize now.
        writer.finalize_active_tools(aborted_status)
        chat.drop_live_compaction()         # stopped while summarizing: nothing changed
        question_form.close_form(app, "stopped")    # an open form ends with its turn
        if not natural_done or not smoothing:
            writer.end_status_message()
            if smoothing:
                app.disengage_stream()
        writer.finish()
