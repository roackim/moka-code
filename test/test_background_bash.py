"""``bash`` with ``background: true`` (2026-12-02): the call returns at once,
the command's output is kept, and a note joins the conversation when it ends:
between two requests of a running turn, or in a turn of its own when idle."""

import asyncio
import json
import os
import time
from unittest.mock import patch

from moka_code.harness import events
from moka_code.harness.endpoint import Chunk, ToolCallPiece
from moka_code.harness.harness import Harness
from moka_code.harness.providers import LlamaCpp
from moka_code.harness.roles import Role


def _calls(*calls):
    return Chunk(tool_calls=[ToolCallPiece(index=i, id=call_id, name=name, arguments=json.dumps(args))
                             for i, (call_id, name, args) in enumerate(calls)])


def _harness(tmp_path, replies, timeout=300):
    """A harness whose model answers ``replies[n]`` to its n-th request."""
    with patch("moka_code.harness.harness.get_active_endpoint", return_value=LlamaCpp(name="t")):
        harness = Harness(workspace_path=str(tmp_path))
    harness.set_role(Role(name="t", tools={"bash": "yes"}, tool_timeout=timeout))
    requests = []

    async def completion(messages, tools=None):
        requests.append(messages)
        yield replies[min(len(requests), len(replies)) - 1]

    harness.endpoint.stream = completion
    return harness, requests


async def _collect(stream):
    return [event async for event in stream]


def _notes(harness):
    return [m for m in harness.history if m.get("source") == "background"]


def test_an_idle_conversation_gets_the_note_in_a_turn_of_its_own(tmp_path):
    harness, requests = _harness(tmp_path, [
        _calls(("c1", "bash", {"command": "sleep 0.3; echo built", "background": True})),
        Chunk(text="started it"),
        Chunk(text="the build is done"),
    ])
    woken = []
    harness.on_background_done = lambda: woken.append(True)

    async def scenario():
        started = time.monotonic()
        first = await _collect(harness.chat("build"))
        assert time.monotonic() - started < 0.3                 # did not wait for it
        [job] = harness.running_tools()
        assert job.job == "bg1" and job.id == "c1"
        for _ in range(100):
            if woken:
                break
            await asyncio.sleep(0.05)
        assert woken and harness.background_waiting()
        return first, await _collect(harness.resume())

    first, second = asyncio.run(scenario())

    [result] = [e for e in first if isinstance(e, events.ToolResult)]
    assert result.output.startswith("Started in the background as bg1.")
    assert "300s" in result.output                              # the tool time limit
    [note] = _notes(harness)
    assert "Background command bg1 (sleep 0.3; echo built) exited with code 0" in note["content"]
    assert "built" in note["content"]
    assert note["label"].startswith("bg1 exited with code 0 after")
    [done] = [e for e in second if isinstance(e, events.BackgroundDone)]
    assert done.message_id == note["id"]
    assert requests[-1][-1]["content"] == note["content"]       # the model saw it
    assert harness.running_tools() == [] and not harness.background_waiting()


def test_a_running_turn_takes_the_note_between_two_requests(tmp_path):
    harness, requests = _harness(tmp_path, [
        _calls(("c1", "bash", {"command": "echo fast", "background": True}),
               ("c2", "bash", {"command": "sleep 0.5"})),
        Chunk(text="done"),
    ])

    events_ = asyncio.run(_collect(harness.chat("go")))

    assert len(requests) == 2
    roles = [m["role"] for m in requests[1]]
    assert roles[-3:] == ["tool", "tool", "user"]               # the note follows the results
    assert "exited with code 0" in requests[1][-1]["content"]
    assert any(isinstance(e, events.BackgroundDone) for e in events_)


def test_killing_a_background_command_says_so_with_its_output(tmp_path):
    harness, requests = _harness(tmp_path, [
        _calls(("c1", "bash", {"command": "echo $$ > pid; echo serving; exec sleep 30",
                               "background": True})),
        Chunk(text="ok"),
    ])

    async def scenario():
        await _collect(harness.chat("serve"))
        for _ in range(100):
            if (tmp_path / "pid").exists():
                break
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.1)
        assert harness.cancel_tool("c1") is True
        assert harness.cancel_tool("c1") is False
        for _ in range(100):
            if harness.background_waiting():
                break
            await asyncio.sleep(0.05)

    asyncio.run(scenario())

    [label, text] = harness._background_notes[0]
    assert "was killed by the user" in text and "serving" in text
    pid = int((tmp_path / "pid").read_text())
    try:
        os.kill(pid, 0)
        alive = True
    except ProcessLookupError:
        alive = False
    assert not alive


def test_the_tool_time_limit_ends_it_with_the_output_so_far(tmp_path):
    harness, _ = _harness(tmp_path, [
        _calls(("c1", "bash", {"command": "echo early; sleep 30", "background": True})),
        Chunk(text="ok"),
    ], timeout=0.5)

    async def scenario():
        await _collect(harness.chat("go"))
        for _ in range(100):
            if harness.background_waiting():
                return
            await asyncio.sleep(0.05)

    asyncio.run(scenario())

    [(label, text)] = harness._background_notes
    assert "timed out after 0.5s" in text and "early" in text


def test_on_exit_background_commands_are_killed_without_notes(tmp_path):
    harness, _ = _harness(tmp_path, [
        _calls(("c1", "bash", {"command": "sleep 30", "background": True})),
        Chunk(text="ok"),
    ])

    async def scenario():
        await _collect(harness.chat("go"))
        [job] = harness.running_tools()
        harness.kill_background()
        await asyncio.gather(job.task, return_exceptions=True)

    asyncio.run(scenario())

    assert harness.running_tools() == [] and not harness.background_waiting()


def test_the_ui_starts_the_turn_when_idle_and_shows_the_note(tmp_path, monkeypatch):
    """Idle, the ended command queues a turn (``(None, None, [])``, as a
    resume); its line comes before the answer, and a restored session shows it
    the same way."""
    from moka_code import settings
    from moka_code.ui.app import chatTUI
    from moka_code.ui.commands.conversation import _rebuild_ui_from_history

    monkeypatch.setattr(settings.config, "ui_stream_smoothing", False)
    harness, _ = _harness(tmp_path, [
        _calls(("c1", "bash", {"command": "echo built", "background": True})),
        Chunk(text="started it"),
        Chunk(text="the build is done"),
    ])
    ui = chatTUI(harness)
    monkeypatch.setattr(ui, "_ensure_worker", lambda: None)

    async def scenario():
        await ui._process_generation("go", ui.chat_history_panel.add_message("go"))
        for _ in range(100):
            if not ui.message_queue.empty():
                break
            await asyncio.sleep(0.05)
        assert ui.message_queue.get_nowait() == (None, None, [])
        await ui._process_generation(None, None)

    asyncio.run(scenario())

    texts = [m.base_text for m in ui.chat_history_panel.messages]
    [note] = [i for i, t in enumerate(texts) if t.startswith("bg1 exited with code 0")]
    assert texts.index("the build is done") > note

    restored = chatTUI(harness)
    _rebuild_ui_from_history(restored, harness.history)
    assert any(m.base_text.startswith("bg1 exited with code 0")
               for m in restored.chat_history_panel.messages)


def test_its_output_and_its_end_are_told_as_they_come(tmp_path):
    """``on_background_event``: the output as ``ToolOutput`` with the call's
    id, then ``BackgroundEnded`` at once, before any turn takes the note."""
    harness, _ = _harness(tmp_path, [
        _calls(("c1", "bash", {"command": "echo one; sleep 0.2; echo two; exit 3", "background": True})),
        Chunk(text="started"),
    ])
    told = []
    harness.on_background_event = told.append

    async def scenario():
        await _collect(harness.chat("go"))
        for _ in range(100):
            if any(isinstance(e, events.BackgroundEnded) for e in told):
                break
            await asyncio.sleep(0.05)

    asyncio.run(scenario())

    output = "".join(e.data for e in told if isinstance(e, events.ToolOutput))
    assert all(e.id == "c1" for e in told if isinstance(e, events.ToolOutput))
    assert "one" in output and "two" in output
    [ended] = [e for e in told if isinstance(e, events.BackgroundEnded)]
    assert told[-1] is ended                                    # the output came first
    assert (ended.id, ended.job, ended.outcome, ended.code) == ("c1", "bg1", "done", 3)
    assert ended.how.startswith("exited with code 3 after") and ended.seconds >= 0.2
    assert harness.background_waiting()                         # the note still waits for a turn


def test_a_killed_one_ends_as_killed(tmp_path):
    harness, _ = _harness(tmp_path, [
        _calls(("c1", "bash", {"command": "exec sleep 30", "background": True})),
        Chunk(text="ok"),
    ])
    told = []
    harness.on_background_event = told.append

    async def scenario():
        await _collect(harness.chat("go"))
        await asyncio.sleep(0.1)
        assert harness.cancel_tool("c1")
        for _ in range(100):
            if told:
                break
            await asyncio.sleep(0.05)

    asyncio.run(scenario())

    [ended] = [e for e in told if isinstance(e, events.BackgroundEnded)]
    assert ended.outcome == "killed" and ended.code is None


def test_the_models_own_timeout_wins_and_none_means_no_limit(tmp_path):
    """``timeout`` in the call is the command's limit; without it, the role's
    (none by default)."""
    harness, _ = _harness(tmp_path, [
        _calls(("c1", "bash", {"command": "echo early; sleep 30", "background": True, "timeout": 0.5}),
               ("c2", "bash", {"command": "sleep 30", "background": True})),
        Chunk(text="ok"),
    ], timeout=0)

    async def scenario():
        first = await _collect(harness.chat("go"))
        for _ in range(100):
            if harness.background_waiting():
                break
            await asyncio.sleep(0.05)
        running = [job.id for job in harness.running_tools()]
        notes = list(harness._background_notes)
        harness.kill_background()
        return first, running, notes

    first, running, notes = asyncio.run(scenario())

    results = {e.id: e.output for e in first if isinstance(e, events.ToolResult)}
    assert "killed after 0.5s (its timeout)" in results["c1"]
    assert "killed after" not in results["c2"]                  # no limit
    [(label, text)] = notes
    assert label.startswith("bg1") and "timed out after 0.5s" in text
    assert running == ["c2"]                                    # still running, no limit


def test_a_foreground_command_takes_the_models_timeout(tmp_path):
    harness, _ = _harness(tmp_path, [
        _calls(("c1", "bash", {"command": "sleep 30", "timeout": 0.5})),
        Chunk(text="ok"),
    ], timeout=0)

    events_ = asyncio.run(_collect(harness.chat("go")))

    [result] = [e for e in events_ if isinstance(e, events.ToolResult)]
    assert "timed out after 0.5s" in result.output
