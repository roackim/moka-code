"""A conversation resumed from its history is drawn as it was live: both go
through ``TranscriptWriter``, and the harness keeps what the transcript needs
(outcomes, the edit diff, ask answers, thought durations) beside what the
model reads (2026-11-30)."""

import asyncio
import json
from unittest.mock import patch

from moka_code import settings
from moka_code.harness.endpoint import Chunk, ToolCallPiece
from moka_code.harness.harness import Harness
from moka_code.harness.providers import LlamaCpp
from moka_code.harness.roles import Role
from moka_code.ui.app import chatTUI
from moka_code.ui.commands.conversation import _rebuild_ui_from_history
from moka_code.ui.tui.layout_utils import strip_ansi
from moka_code.ui.tui.msg_types import QuestionMsg, ThinkingMsg, ToolCallMsg

CALLS = [
    ("c1", "read", {"path": "notes.txt"}),                                  # completed
    ("c2", "read", '{"path": '),                                            # error (cut off)
    ("c3", "bash", {"command": "rm -rf build"}),                            # denied (role: no)
    ("c4", "edit", {"path": "notes.txt", "search": "two", "replace": "2"}),   # completed, diff
    ("c5", "ask", {"question": "Which?", "options": ["A", "B"]}),           # answered
]


def _harness(tmp_path):
    (tmp_path / "notes.txt").write_text("one\ntwo\nthree\n")
    with patch("moka_code.harness.harness.get_active_endpoint",
               return_value=LlamaCpp(name="t")):
        harness = Harness(workspace_path=str(tmp_path))
    harness.set_role(Role(name="t", tools={"read": "yes", "edit": "yes", "ask": "yes",
                                           "bash": "no"}))
    requests = []

    async def completion(messages, tools=None):
        requests.append(messages)
        if len(requests) == 1:
            yield Chunk(reasoning="let me look around first")
            yield Chunk(tool_calls=[
                ToolCallPiece(index=i, id=cid, name=name,
                              arguments=args if isinstance(args, str) else json.dumps(args))
                for i, (cid, name, args) in enumerate(CALLS)])
        else:
            yield Chunk(text="Done: **notes** updated.")

    harness.endpoint.stream = completion
    return harness


def _transcript(ui):
    """What a conversation looks like: each line's kind, text and tool state."""
    rows = []
    for m in ui.chat_history_panel.messages:
        if isinstance(m.type, ToolCallMsg):
            rows.append(("tool", m.tool_name, m.tool_state(), strip_ansi(m.base_text),
                         m.tool_diff))
        elif isinstance(m.type, (ThinkingMsg, QuestionMsg)) or m.group is not None:
            rows.append((type(m.type).__name__, m.base_text))
    return rows


def test_a_resumed_conversation_is_drawn_as_it_was_live(tmp_path, monkeypatch):
    monkeypatch.setattr(settings.config, "ui_stream_smoothing", False)
    monkeypatch.setattr(settings.config, "ui_thought_min_tokens", 0)
    harness = _harness(tmp_path)
    live = chatTUI(harness)

    async def scenario():
        task = asyncio.create_task(
            live._process_generation("go", live.chat_history_panel.add_message("go")))
        for _ in range(100):
            await asyncio.sleep(0.02)
            if live.question_form is not None:
                break
        live.handle_global_input("\r")                  # picks A
        await asyncio.wait_for(task, 5)

    asyncio.run(scenario())

    # What the transcript needs is kept beside what the model reads.
    results = {m["tool_call_id"]: m for m in harness.history if m.get("role") == "tool"}
    assert {cid: m["outcome"] for cid, m in results.items()} == {
        "c1": "completed", "c2": "error", "c3": "denied", "c4": "completed", "c5": "completed"}
    assert results["c4"]["diff"] and results["c5"]["answer"] == {"choices": ["A"], "text": ""}
    assert results["c3"]["content"] == '[TOOL DENIED] The tool "bash" is disabled for this role.'
    assert results["c2"]["output"].startswith("Invalid JSON")   # the transcript's, not the model's
    [thought] = [m for m in harness.history if m.get("reasoning")]
    assert isinstance(thought["thought_seconds"], float)
    request = harness._request_messages()
    assert not any(key in m for m in request
                   for key in ("outcome", "diff", "answer", "output", "thought_seconds"))

    resumed = chatTUI(harness)
    _rebuild_ui_from_history(resumed, harness.history)

    expected = _transcript(live)
    assert [row[:3] for row in expected if row[0] == "tool"] == [
        ("tool", "read", "completed"), ("tool", "read", "error"),
        ("tool", "bash", "denied"), ("tool", "edit", "completed")]
    assert _transcript(resumed) == expected
    [replayed] = [m for m in resumed.chat_history_panel.messages if isinstance(m.type, ThinkingMsg)]
    assert replayed.phase_seconds == thought["thought_seconds"]


class _Agent:
    endpoint = None
    workspace = "."
    role = None

    def list_files_and_folders(self):
        return []


def test_a_session_saved_before_outcomes_shows_its_calls_neutral():
    """No outcome stored (an older session): the line is neutral, neither a
    success nor a failure, and the text the model got is not parsed."""
    ui = chatTUI(_Agent())
    _rebuild_ui_from_history(ui, [
        {"id": "u", "role": "user", "content": "go"},
        {"id": "a", "role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "function": {"name": "bash", "arguments": '{"command": "ls"}'}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "[TOOL DENIED] The 'bash' tool call…"},
    ])
    [line] = [m for m in ui.chat_history_panel.messages if m.is_tool_message()]
    assert line.tool_state() == "unknown"
    assert strip_ansi(line.base_text) == "bash ls"


def test_a_call_waiting_for_approval_is_resumed_on_its_own_line():
    """Quit while a call waited for approval, with an ``ask`` after it: on
    resume the call keeps one line (the live writer takes it over) and the
    ask is not drawn until it is asked again (it was drawn twice)."""
    ui = chatTUI(_Agent())
    _rebuild_ui_from_history(ui, [
        {"id": "u", "role": "user", "content": "go"},
        {"id": "a", "role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "function": {"name": "bash", "arguments": '{"command": "ls"}'}},
            {"id": "c2", "function": {"name": "ask", "arguments": '{"question": "Q?"}'}}]},
    ])
    messages = ui.chat_history_panel.messages
    assert not any(isinstance(m.type, QuestionMsg) for m in messages)
    [line] = [m for m in messages if m.is_tool_message()]
    assert ui.active_tool_messages == {"c1": line}
