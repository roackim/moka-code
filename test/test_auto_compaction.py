"""Compaction keeps the newest turns word for word, and runs on its own: after
a turn that ends over ``compact_at`` of the window, and inside a running turn
that goes over ``compact_stop_at`` (the turn then resumes)."""

import asyncio
import json
from unittest.mock import patch

from moka_code.harness import events
from moka_code.harness.compaction import COMPACTION_MARKER_PREFIX, cut_index
from moka_code.harness.endpoint import Chunk, ToolCallPiece
from moka_code.harness.harness import Harness
from moka_code.harness.providers import LlamaCpp
from moka_code.harness.roles import Role
from moka_code.harness.usage import TokenUsage

BIG = "x" * 2000          # ~500 tokens


def _turn(n, text=BIG):
    return [{"id": f"u{n}", "role": "user", "content": text},
            {"id": f"a{n}", "role": "assistant", "content": f"answer {n}"}]


# -- where the tail starts ----------------------------------------------------

def test_cut_keeps_the_newest_turns_that_fit():
    history = _turn(1) + _turn(2) + _turn(3)

    assert cut_index(history, keep_tokens=10_000) == 0      # everything fits: nothing to summarize
    assert cut_index(history, keep_tokens=600) == 4         # only turn 3 fits... plus none of 2
    assert cut_index(history, keep_tokens=1) == 4           # the last turn is always kept


def test_cut_only_lands_on_user_messages_and_keeps_notices_with_them():
    history = [
        {"id": "u1", "role": "user", "content": BIG},
        {"id": "a1", "role": "assistant", "content": None,
         "tool_calls": [{"id": "c1", "function": {"name": "bash", "arguments": "{}"}}]},
        {"id": "t1", "role": "tool", "tool_call_id": "c1", "content": "out"},
        {"id": "n1", "role": "system", "content": "[Role changed from a to b]"},
        {"id": "u2", "role": "user", "content": "next"},
    ]

    assert cut_index(history, keep_tokens=1) == 3           # the notice goes with u2


# -- the summary keeps the tail ------------------------------------------------

def _compacting(harness_stub_compaction, turns, window=1000):
    harness = harness_stub_compaction
    harness.endpoint.context_window = lambda: window
    for n in range(1, turns + 1):
        harness.history += _turn(n)
    return harness


def test_compact_summarizes_the_older_turns_and_keeps_the_last(harness_stub_compaction):
    harness = _compacting(harness_stub_compaction, 3)

    result = asyncio.run(harness.compact_history())

    assert result["compacted_messages"] == 4 and result["kept_messages"] == 2
    assert [e["id"] for e in harness.history[:4]] == ["u1", "a1", "u2", "a2"]
    assert harness.history[4]["content"].startswith(COMPACTION_MARKER_PREFIX)
    assert [e["id"] for e in harness._get_effective_history()] == [result["message_id"], "u3", "a3"]
    prompt = harness.endpoint.last_messages[-1]["content"]
    assert "answer 2" in prompt and "answer 3" not in prompt     # only the head is summarized


def test_one_turn_is_summarized_whole_unless_a_turn_is_running(harness_stub_compaction):
    harness = _compacting(harness_stub_compaction, 1)

    refused = asyncio.run(harness.compact_history(whole_if_needed=False))
    assert refused["ok"] is False and len(harness.history) == 2

    result = asyncio.run(harness.compact_history())
    assert result["ok"] and result["kept_messages"] == 0
    assert [e["id"] for e in harness._get_effective_history()] == [result["message_id"]]


def test_a_second_compaction_folds_the_first_summary_in(harness_stub_compaction):
    harness = _compacting(harness_stub_compaction, 3)
    asyncio.run(harness.compact_history())
    harness.history += _turn(4)

    result = asyncio.run(harness.compact_history())

    assert result["compacted_messages"] == 3        # the first summary, u3, a3
    assert harness.endpoint.last_messages[-1]["content"].count("Earlier summary") == 1


# -- the triggers ------------------------------------------------------------------

def _harness(tmp_path, window, stream, tools=None):
    with patch("moka_code.harness.harness.get_active_endpoint", return_value=LlamaCpp(name="t")):
        harness = Harness(workspace_path=str(tmp_path))
    harness.set_role(Role(name="t", tools=tools or {}))
    harness.endpoint.context_window = lambda: window
    harness.endpoint.stream = stream
    harness.history = _turn(1)          # without set_role's notice: not what is tested here
    return harness


def _is_summary(messages):
    return "Summarize the following conversation" in str(messages[-1].get("content"))


def _chat(harness, text="go"):
    async def run():
        return [event async for event in harness.chat(text)]
    return asyncio.run(run())


def test_a_turn_that_ends_over_the_soft_limit_is_compacted_after_it(tmp_path):
    calls = []

    async def stream(messages, tools=None):
        calls.append("summary" if _is_summary(messages) else "turn")
        if _is_summary(messages):
            yield Chunk(text="the summary")
        else:
            yield Chunk(text="done", usage=TokenUsage(prompt_tokens=900, completion_tokens=5))

    harness = _harness(tmp_path, 1000, stream)

    seen = _chat(harness)

    assert calls == ["turn", "summary"]
    # The transcript's live line, not a notice (2026-10-26): started, the
    # summary as it streams, then the folded line.
    kinds = (events.Notice, events.CompactionStarted, events.CompactionText,
             events.Compacted, events.Done)
    assert [type(e) for e in seen if isinstance(e, kinds)] == [
        events.CompactionStarted, events.CompactionText, events.Compacted, events.Done]
    assert next(e for e in seen if isinstance(e, events.CompactionText)).text == "the summary"
    ids = [e["content"] for e in harness.history]
    marker = next(i for i, c in enumerate(ids) if str(c).startswith(COMPACTION_MARKER_PREFIX))
    assert ids[marker + 1] == "go"                      # the marker sits before the kept turn
    compacted = next(e for e in seen if isinstance(e, events.Compacted))
    assert compacted.marker_id == harness.history[marker]["id"]
    meta = harness.history[marker]["compaction"]
    assert meta["until"] == harness.history[-1]["id"]
    assert meta["before"] > meta["after"]
    assert [e["role"] for e in harness._get_effective_history()] == ["assistant", "user", "assistant"]


def test_under_the_soft_limit_nothing_happens(tmp_path):
    async def stream(messages, tools=None):
        yield Chunk(text="done", usage=TokenUsage(prompt_tokens=100, completion_tokens=5))

    harness = _harness(tmp_path, 1000, stream)

    seen = _chat(harness)

    assert not [e for e in seen if isinstance(e, events.Notice)]
    assert not any(e["content"] and str(e["content"]).startswith(COMPACTION_MARKER_PREFIX)
                   for e in harness.history)


def test_an_unknown_window_never_auto_compacts(tmp_path):
    async def stream(messages, tools=None):
        yield Chunk(text="done", usage=TokenUsage(prompt_tokens=10 ** 6))

    harness = _harness(tmp_path, None, stream)

    assert not [e for e in _chat(harness) if isinstance(e, events.Notice)]


def test_a_running_turn_over_the_hard_limit_pauses_compacts_and_resumes(tmp_path):
    calls = []

    async def stream(messages, tools=None):
        if _is_summary(messages):
            calls.append("summary")
            yield Chunk(text="the summary")
        elif not any(m.get("role") == "tool" for m in messages):
            calls.append("tool call")
            yield Chunk(tool_calls=[ToolCallPiece(index=0, id="c1", name="bash",
                                                  arguments=json.dumps({"command": "echo hi"}))],
                        usage=TokenUsage(prompt_tokens=950, completion_tokens=5))
        else:
            calls.append("answer")
            yield Chunk(text="all done", usage=TokenUsage(prompt_tokens=300, completion_tokens=5))

    # The first request (with bash's schema) under the hard limit, the reply's context over it.
    harness = _harness(tmp_path, 1100, stream, tools={"bash": "yes"})

    seen = _chat(harness)

    assert calls == ["tool call", "summary", "answer"]
    assert isinstance(seen[-1], events.Done)
    assert not [e for e in seen if isinstance(e, events.Error)]
    roles = [e["role"] for e in harness._get_effective_history()]
    assert roles == ["assistant", "user", "assistant", "tool", "assistant"]   # summary, then the whole turn


def test_a_running_turn_with_nothing_older_to_summarize_stops(tmp_path):
    async def stream(messages, tools=None):
        yield Chunk(text="never", usage=TokenUsage(prompt_tokens=10))

    harness = _harness(tmp_path, 1000, stream)
    harness.history.clear()
    big = "y" * 4000            # one turn of ~1000 tokens: over the hard limit by itself

    seen = _chat(harness, big)

    assert [type(e) for e in seen if isinstance(e, (events.Error, events.Done))] == [events.Error, events.Done]
    assert any(isinstance(e, events.CompactionFailed) for e in seen)
    assert not any(isinstance(e, events.CompactionStarted) for e in seen)   # nothing to summarize


def test_the_context_is_what_the_server_held_after_the_reply_thinking_included(tmp_path):
    async def stream(messages, tools=None):
        yield Chunk(reasoning="r" * 4000, text="done",
                    usage=TokenUsage(prompt_tokens=100, completion_tokens=1005))

    harness = _harness(tmp_path, 100_000, stream)

    _chat(harness)

    assert harness._last_usage.context_tokens == 1105
    assert harness.context_estimate() == 1105           # the reply is not counted twice


def test_an_image_counts_by_its_size_not_its_base64(tmp_path):
    """2026-10-26: the estimate counted the request's base64 as text, ~10x the
    real cost; an image added after the server's count was not counted at all."""
    from pathlib import Path

    from moka_code.harness import images

    async def stream(messages, tools=None):
        yield Chunk(text="done", usage=TokenUsage(prompt_tokens=100, completion_tokens=5))

    harness = _harness(tmp_path, 100_000, stream)
    harness.history.clear()
    data = Path("img/screenshot.png").read_bytes()
    ref = images.store(data, None, "screenshot.png")
    _mime, width, height = images.probe(data)
    expected = min(-(-(width * height) // 750), 1600)
    harness.history.append({"id": "u1", "role": "user", "content": "", "images": [ref]})
    assert images.tokens(ref) == expected

    without = harness.context_estimate() - images.tokens(ref)
    harness.history.clear()
    harness.history.append({"id": "u1", "role": "user", "content": ""})
    assert harness.context_estimate() == without         # nothing else for the picture

    _chat(harness)
    harness.history.append({"id": "u2", "role": "user", "content": "", "images": [ref]})
    assert harness.context_estimate() == 105 + expected  # added after the count: still sized
    assert images.tokens({"width": 4000, "height": 3000}) == 1600   # servers downscale


# -- a limit in tokens, whichever comes first -----------------------------------

def _limits(monkeypatch, at=0.8, at_tokens=0):
    from moka_code import settings
    monkeypatch.setattr(settings.config, "context_compact_at", at)
    monkeypatch.setattr(settings.config, "context_compact_at_tokens", at_tokens)


def _ending_at(prompt_tokens, calls):
    async def stream(messages, tools=None):
        calls.append("summary" if _is_summary(messages) else "turn")
        if _is_summary(messages):
            yield Chunk(text="the summary")
        else:
            yield Chunk(text="done", usage=TokenUsage(prompt_tokens=prompt_tokens, completion_tokens=5))
    return stream


def test_the_token_limit_compacts_first_when_it_is_lower(tmp_path, monkeypatch):
    _limits(monkeypatch, at=0.8, at_tokens=400)
    calls = []
    harness = _harness(tmp_path, 1000, _ending_at(500, calls))       # 50%: under the share, over 400

    _chat(harness)

    assert calls == ["turn", "summary"]


def test_the_share_compacts_first_when_it_is_lower(tmp_path, monkeypatch):
    _limits(monkeypatch, at=0.3, at_tokens=900)
    calls = []
    harness = _harness(tmp_path, 1000, _ending_at(500, calls))       # over 30%, under 900

    _chat(harness)

    assert calls == ["turn", "summary"]


def test_under_both_limits_nothing_happens(tmp_path, monkeypatch):
    _limits(monkeypatch, at=0.8, at_tokens=600)
    calls = []
    harness = _harness(tmp_path, 1000, _ending_at(500, calls))

    _chat(harness)

    assert calls == ["turn"]


def test_the_token_limit_works_with_an_unknown_window(tmp_path, monkeypatch):
    _limits(monkeypatch, at=0.8, at_tokens=400)
    calls = []
    harness = _harness(tmp_path, None, _ending_at(500, calls))

    _chat(harness)

    assert calls == ["turn", "summary"]
