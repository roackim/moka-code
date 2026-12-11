"""A conversation file as the events a live run sends (``moka replay``).

A driver (mokaccino) draws a past conversation with the code that draws a
live one: each saved entry becomes the events that drew it, in order, as
``moka serve`` sends them. Assistant entries go through
``sessions.turn_events`` (the TUI's replay); the rest follows the TUI's
``_rebuild_ui_from_history``: a user message, a background note, a system
notice, a compaction line after the entry the compaction ended on. Then
``ContextEstimate``.

What only a live run has is not made up: no usage, no permission prompt
(a replayed call is ``auto``), and a call moka quit on is only announced.
"""

from __future__ import annotations

import json
from typing import Any, Dict, Iterator, List

from moka_code.harness import ask, compaction, events, sessions

History = List[Dict[str, Any]]

_BACKGROUND = "background command ended"


def history_events(history: History) -> Iterator[events.Event]:
    """The events of ``history`` (a conversation file's), then its context
    estimate. ``TurnEnded`` closes each turn, as live."""
    out: List[events.Event] = []
    results = sessions.tool_results(history)
    lines_after = _compaction_lines(history)
    in_turn = False

    def end_turn() -> None:
        nonlocal in_turn
        if in_turn:
            out.append(events.TurnEnded(outcome="done"))
        in_turn = False

    for index, entry in enumerate(history):
        role = entry.get("role")
        content = entry.get("content") if isinstance(entry.get("content"), str) else ""
        message_id = entry.get("id") or ""
        if role == "user" and entry.get("source") == "tool":
            _read_images(out, entry.get("images") or [])
        elif role == "user" and entry.get("source") == "background":
            out.append(events.BackgroundDone(message_id=message_id,
                                             label=entry.get("label") or _BACKGROUND))
            in_turn = True
        elif compaction.is_marker(entry):
            pass                            # its line comes after the entry it ended on
        elif role == "assistant":
            out.extend(_with_questions(sessions.turn_events(entry, results)))
            in_turn = True
        elif role == "user":
            end_turn()
            out.append(events.UserMessage(message_id=message_id, text=content,
                                          images=[_shown(image) for image in entry.get("images") or []
                                                  if isinstance(image, dict)]))
            # Its id, as moka sends it live (an edit cuts from it).
            if message_id:
                out.append(events.Start(message_id=message_id, role="user"))
            in_turn = True
        elif role == "system" and content:
            out.append(events.Notice(message=content, level="info"))
        for marker in lines_after.get(index, ()):
            out.extend(_compaction(marker))
    end_turn()
    yield from out
    if history:
        yield events.ContextEstimate(tokens=estimate(history))


def estimate(history: History) -> int:
    """The context of the next request, as far as the file tells:
    ``estimate_tokens`` from the last compaction marker on."""
    start = 0
    for index, entry in enumerate(history):
        if compaction.is_marker(entry):
            start = index
    return compaction.estimate_tokens(history[start:])


def _compaction_lines(history: History) -> Dict[int, List[Dict[str, Any]]]:
    """Each compaction marker by the index of the entry its line follows:
    the last entry when it happened (its ``until``), else the marker."""
    where = {entry.get("id"): index for index, entry in enumerate(history) if entry.get("id")}
    lines: Dict[int, List[Dict[str, Any]]] = {}
    for index, entry in enumerate(history):
        if compaction.is_marker(entry):
            until = (entry.get("compaction") or {}).get("until")
            lines.setdefault(where.get(until, index), []).append(entry)
    return lines


def _compaction(marker: Dict[str, Any]) -> Iterator[events.Event]:
    """A compaction's events, as live: its summary is the marker's text after its header."""
    summary = str(marker.get("content") or "").split("\n\n", 1)
    yield events.CompactionStarted()
    yield events.CompactionText(text=summary[1] if len(summary) > 1 else "")
    yield events.Compacted(marker_id=marker.get("id") or "",
                           tokens=(marker.get("compaction") or {}).get("after"))


def _with_questions(stream: Iterator[events.Event]) -> Iterator[events.Event]:
    """``turn_events`` with each run of adjacent ``ask`` calls' form, as
    live: the first call, the form (``Questions``), then each call's answer."""
    pending = list(stream)
    index = 0
    while index < len(pending):
        event = pending[index]
        if not (isinstance(event, events.ToolCall) and event.name == ask.NAME):
            yield event
            index += 1
            continue
        run: List[events.Event] = []
        while (index + 1 < len(pending) and isinstance(pending[index], events.ToolCall)
               and pending[index].name == ask.NAME and isinstance(pending[index + 1], events.ToolResult)):
            run += pending[index:index + 2]
            index += 2
        if not run:                         # never: turn_events answers each ask it yields
            yield event
            index += 1
            continue
        questions = [ask.parse(call.id, json.loads(call.args)) for call in run[::2]]
        yield run[0]
        yield events.Questions(items=questions)
        yield from run[1:]


def _read_images(out: List[events.Event], images: List[Any]) -> None:
    """The images a reply's reads returned (kept after the results) go back
    to those reads, in order: each read whose result says its image was
    attached, since the reply's start."""
    reads = []
    for event in reversed(out):
        if isinstance(event, events.Start):
            break
        if (isinstance(event, events.ToolResult) and event.name == "read"
                and event.output.startswith("[image: ") and event.output.endswith(" — attached]")):
            reads.append(event)
    for read, image in zip(reversed(reads), images):
        if isinstance(image, dict):
            read.image = {**image, "data": image.get("data")}


def _shown(image: Dict[str, Any]) -> Dict[str, Any]:
    """A user message's image, to show: the bytes the file kept (None: none)."""
    return {"n": image.get("n") if isinstance(image.get("n"), int) else 0,
            "name": image.get("name") or "image",
            "mime": image.get("mime") or "image/png",
            "data": image.get("data") or None}
