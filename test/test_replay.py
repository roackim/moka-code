"""``moka replay``: a conversation file as the events a live run sends."""

import json
import subprocess
import sys

from moka_code import headless
from moka_code.harness import compaction, events, replay


def _types(history):
    return [type(event).__name__ for event in replay.history_events(history)]


def _call(call_id, name, args):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


def test_a_turn_is_its_message_its_reply_and_its_end_then_the_estimate():
    history = [
        {"id": "u1", "role": "user", "content": "hello"},
        {"id": "a1", "role": "assistant", "content": "hi", "reasoning": "think", "thought_seconds": 2.0},
    ]
    out = list(replay.history_events(history))
    assert [type(e).__name__ for e in out] == [
        "UserMessage", "Start", "Start", "Reasoning", "Token", "TurnEnded", "ContextEstimate"]
    assert out[0] == events.UserMessage(message_id="u1", text="hello", images=[])
    assert out[1] == events.Start(message_id="u1", role="user")
    assert out[-1].tokens == compaction.estimate_tokens(history)


def test_a_tool_call_is_announced_auto_approved_and_answered():
    history = [
        {"id": "u1", "role": "user", "content": "go"},
        {"id": "a1", "role": "assistant", "content": "", "tool_calls": [_call("c1", "bash", {"command": "ls"}),
                                                                         _call("c2", "bash", {"command": "pwd"})]},
        {"role": "tool", "tool_call_id": "c1", "content": "a b", "outcome": "completed", "output": "a b"},
    ]
    out = [e for e in replay.history_events(history) if not isinstance(e, events.ContextEstimate)]
    assert _types(history)[2:-2] == ["Start", "ToolCall", "PermissionRequest", "ToolResult", "ToolCall"]
    result = next(e for e in out if isinstance(e, events.ToolResult))
    assert (result.outcome, result.output) == ("completed", "a b")
    assert next(e for e in out if isinstance(e, events.PermissionRequest)).auto is True


def test_adjacent_asks_are_one_form_as_live():
    ask_args = {"question": "Which?", "options": ["a", "b"]}
    history = [
        {"id": "u1", "role": "user", "content": "go"},
        {"id": "a1", "role": "assistant", "content": "", "tool_calls": [_call("q1", "ask", ask_args),
                                                                         _call("q2", "ask", ask_args)]},
        {"role": "tool", "tool_call_id": "q1", "content": "a", "outcome": "completed",
         "answer": {"choices": ["a"], "text": ""}},
        {"role": "tool", "tool_call_id": "q2", "content": "b", "outcome": "completed",
         "answer": {"choices": ["b"], "text": ""}},
    ]
    assert _types(history)[3:-2] == ["ToolCall", "Questions", "ToolResult", "ToolCall", "ToolResult"]
    form = next(e for e in replay.history_events(history) if isinstance(e, events.Questions))
    assert [q.id for q in form.items] == ["q1", "q2"]


def test_a_reads_image_goes_back_to_its_read_with_its_bytes():
    history = [
        {"id": "u1", "role": "user", "content": "look"},
        {"id": "a1", "role": "assistant", "content": "", "tool_calls": [_call("c1", "read", {"path": "a.png"})]},
        {"role": "tool", "tool_call_id": "c1", "content": "x", "outcome": "completed",
         "output": "[image: a.png, 2×2 — attached]"},
        {"id": "t1", "role": "user", "source": "tool", "content": "[images returned by read: a.png]",
         "images": [{"n": 1, "name": "a.png", "mime": "image/png", "width": 2, "height": 2, "data": "QUJD"}]},
    ]
    result = next(e for e in replay.history_events(history) if isinstance(e, events.ToolResult))
    assert result.image["data"] == "QUJD" and result.image["name"] == "a.png"
    # Not a user message of its own.
    assert _types(history).count("UserMessage") == 1


def test_a_user_messages_images_keep_their_bytes():
    history = [{"id": "u1", "role": "user", "content": "see [image #1]",
                "images": [{"n": 1, "name": "p.png", "mime": "image/png", "data": "QUJD", "width": 1, "height": 1}]}]
    message = next(replay.history_events(history))
    assert message.images == [{"n": 1, "name": "p.png", "mime": "image/png", "data": "QUJD"}]


def test_a_compaction_comes_after_the_entry_it_ended_on_and_the_estimate_starts_there():
    marker = {"id": "m1", "role": "assistant",
              "content": f"{compaction.COMPACTION_MARKER_PREFIX}\ncompacted_messages=2\n\nThe summary.",
              "compaction": {"before": 900, "after": 100, "until": "a2"}}
    history = [
        {"id": "u1", "role": "user", "content": "old " * 100},
        {"id": "a1", "role": "assistant", "content": "old reply"},
        marker,
        {"id": "u2", "role": "user", "content": "kept"},
        {"id": "a2", "role": "assistant", "content": "kept reply"},
    ]
    out = list(replay.history_events(history))
    names = [type(e).__name__ for e in out]
    assert names[-5:] == ["CompactionStarted", "CompactionText", "Compacted", "TurnEnded", "ContextEstimate"]
    assert out[names.index("CompactionText")].text == "The summary."
    assert out[names.index("Compacted")] == events.Compacted(marker_id="m1", tokens=100)
    assert out[-1].tokens == compaction.estimate_tokens(history[2:])


def test_the_estimate_counts_images_and_writes_json_as_moka_sends_it():
    """The drift mokaccino's own reader had: images not counted, tool calls
    measured with JSON.stringify's separators."""
    call = _call("c1", "bash", {"command": "ls"})
    history = [{"id": "u1", "role": "user", "content": "x",
                "images": [{"n": 1, "name": "p.png", "width": 280, "height": 280}]},
               {"id": "a1", "role": "assistant", "content": "", "tool_calls": [call]}]
    assert replay.estimate(history) == compaction.estimate_tokens(history)
    assert replay.estimate(history) > (1 + len(json.dumps([call], separators=(",", ":")))) // 3


def test_notices_and_background_notes_are_shown():
    history = [
        {"id": "u1", "role": "user", "content": "go"},
        {"id": "s1", "role": "system", "content": "Role changed."},
        {"id": "b1", "role": "user", "source": "background", "label": "make ended", "content": "..."},
    ]
    out = list(replay.history_events(history))
    assert events.Notice(message="Role changed.", level="info") in out
    assert events.BackgroundDone(message_id="b1", label="make ended") in out


def test_moka_replay_prints_json_lines_and_refuses_what_is_not_a_conversation(tmp_path):
    good = tmp_path / "c.json"
    good.write_text(json.dumps({"role": "chat", "history": [{"id": "u1", "role": "user", "content": "hi"}]}))
    bad = tmp_path / "bad.json"
    bad.write_text('{"history": 3}')

    def run(path):
        return subprocess.run([sys.executable, "-m", "moka_code.main", "replay", str(path)],
                              capture_output=True, text=True)

    done = run(good)
    lines = [json.loads(line) for line in done.stdout.splitlines()]
    assert done.returncode == 0
    assert [line["type"] for line in lines] == ["UserMessage", "Start", "TurnEnded", "ContextEstimate"]
    assert all(line["v"] == events.SCHEMA_VERSION for line in lines)
    assert run(bad).returncode == 2
    assert run(tmp_path / "none.json").returncode == 3


def test_schema_says_what_the_config_takes():
    from moka_code import projects, sandbox
    from moka_code.harness import images, tools
    from moka_code.harness.providers import REGISTRY

    found = headless.schema()
    assert [s["type"] for s in found["servers"]] == list(REGISTRY)
    assert found["tools"] == tools.registered_tool_names()
    assert found["sandbox"] == {"types": list(projects.SANDBOX_TYPES), "name": projects._NAME_RE.pattern,
                                "image": sandbox.DEFAULT_IMAGE}
    assert found["images"] == list(images.MIME_TYPES)
    assert found["context"]["compact_at"] == 0.8
    json.dumps(found)
