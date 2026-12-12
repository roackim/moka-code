"""Saved conversations: the conversation file format and per-project sessions.

A conversation file is ``{"role": ..., "model": ..., "title": ..., "history":
[...]}`` — what ``/export`` writes and ``/import`` reads, and what every session
is. ``title`` is optional: the name given in the ``/session`` picker (else the
picker shows the first question).
Sessions are saved automatically under
``~/.local/state/moka/sessions/<project>/`` (state, not cache: they are the
user's data, and cache folders may be wiped). Image references stay references
in a session (the image cache holds the bytes); ``/export`` embeds them.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from moka_code.harness import ask, events

History = List[Dict[str, Any]]


# -- conversation files --------------------------------------------------

def write(path: str | os.PathLike, role: str, history: History,
          model: Optional[str] = None, title: Optional[str] = None) -> None:
    """Write a conversation file atomically (a crash never leaves half a file)."""
    data: Dict[str, Any] = {"role": role, "history": history}
    if model:
        data["model"] = model
    if title:
        data["title"] = title
    _write_data(Path(path), data)


def _write_data(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as stream:
        stream.write(json.dumps(data, indent=2, ensure_ascii=False))
        stream.flush()
        os.fsync(stream.fileno())   # on disk before it replaces the old one
    os.replace(tmp, path)


def read_title(path: str | os.PathLike) -> Optional[str]:
    """The file's ``title`` (None when it has none or is unreadable)."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    title = data.get("title") if isinstance(data, dict) else None
    return title if isinstance(title, str) and title else None


def rename(path: str | os.PathLike, title: str) -> None:
    """Set a saved conversation's ``title``; an empty one removes it (the
    picker shows the first question again). Raises ``OSError``/``ValueError``."""
    path = Path(path)
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("not a conversation object")
    title = " ".join(title.split())
    if title:
        data["title"] = title
    else:
        data.pop("title", None)
    _write_data(path, data)


def read(path: str | os.PathLike) -> Tuple[Optional[str], History]:
    """Read a conversation file: ``(role name or None, history)``.

    Also accepts a bare history array (old exports). Raises ``ValueError``
    with a user-facing reason when the file is not a conversation.
    """
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    role = data.get("role") if isinstance(data, dict) else None
    history = data.get("history") if isinstance(data, dict) else data
    if not isinstance(history, list):
        raise ValueError("expected a history array or conversation object")
    if role is not None and not isinstance(role, str):
        raise ValueError("role must be a string")
    for index, message in enumerate(history):
        if not isinstance(message, dict):
            raise ValueError(f"message {index}: expected an object")
        if "role" not in message:
            raise ValueError(f"message {index}: missing 'role' field")
    return role, history


# -- sessions ------------------------------------------------------------

def sessions_dir(workspace: str) -> Path:
    """This project's session folder: ``<name>-<hash of its path>``."""
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    resolved = str(Path(workspace).resolve())
    name = re.sub(r"[^A-Za-z0-9._-]", "_", Path(resolved).name) or "root"
    digest = hashlib.sha256(resolved.encode()).hexdigest()[:8]
    return Path(base) / "moka" / "sessions" / f"{name}-{digest}"


def new_path(workspace: str) -> Path:
    """Where a new session of this project will be saved (not created yet)."""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    return sessions_dir(workspace) / f"{stamp}-{os.urandom(2).hex()}.json"


@dataclass
class Session:
    path: Path
    title: str          # its given name, else the first thing the user asked
    messages: int
    model: Optional[str]
    modified: float


def _title(history: History) -> str:
    for message in history:
        if message.get("role") == "user" and message.get("source") != "tool":
            text = " ".join(str(message.get("content") or "").split())
            if text:
                return text
    return "(no message)"


def list_sessions(workspace: str) -> List[Session]:
    """This project's saved sessions, most recent first (unreadable ones skipped)."""
    folder = sessions_dir(workspace)
    if not folder.is_dir():
        return []
    found = []
    for path in folder.glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            history = data["history"]
            title = data.get("title")
            found.append(Session(path, title if isinstance(title, str) and title else _title(history),
                                 sum(1 for m in history if m.get("role") in ("user", "assistant")),
                                 data.get("model"), path.stat().st_mtime))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    return sorted(found, key=lambda s: s.modified, reverse=True)


def prune(workspace: str, keep: int) -> None:
    """Delete this project's sessions beyond the ``keep`` most recent."""
    for session in list_sessions(workspace)[max(0, keep):]:
        try:
            session.path.unlink()
        except OSError:
            pass


# -- replay ----------------------------------------------------------------

def tool_results(history: History) -> Dict[str, Dict[str, Any]]:
    """Each answered tool call's ``tool`` entry, by call id."""
    return {entry["tool_call_id"]: entry for entry in history
            if entry.get("role") == "tool" and entry.get("tool_call_id")}


def turn_events(entry: Dict[str, Any], results: Dict[str, Dict[str, Any]]) -> Iterator[events.Event]:
    """The events that drew assistant ``entry`` live, rebuilt from history so
    a resumed transcript is drawn by the same code (``results``:
    ``tool_results``). A call without a result (moka quit while it waited for
    approval) is only announced: ``Harness.resume`` asks again; an ``ask``
    without one is left out, its form opens again. An invalid ``ask`` is left
    out too: live, its error was a notice, not a transcript line. A result
    saved before outcomes were stored has the outcome ``unknown``."""
    yield events.Start(message_id=entry.get("id") or "", role="assistant")
    if entry.get("reasoning"):
        yield events.Reasoning(text=entry["reasoning"], seconds=entry.get("thought_seconds"))
    if entry.get("content"):
        yield events.Token(text=entry["content"])
    for call in entry.get("tool_calls") or []:
        function = call.get("function") if isinstance(call, dict) else None
        if not isinstance(function, dict):
            continue
        call_id, name = call.get("id") or "", function.get("name") or "unknown"
        args = function.get("arguments") or "{}"
        result = results.get(call_id)
        outcome = (result or {}).get("outcome") or "unknown"
        if name == ask.NAME and (result is None or outcome == "error"
                                 or not isinstance(_question(call_id, args), events.Question)):
            continue
        yield events.ToolCall(id=call_id, name=name, args=args)
        if result is None:
            continue
        if name != ask.NAME:
            yield events.PermissionRequest(id=call_id, name=name, args=args, prompt="",
                                           auto=True, diff=result.get("diff") or "",
                                           rule=result.get("rule") or "")
        answer = result.get("answer")
        yield events.ToolResult(id=call_id, name=name, outcome=outcome,
                                output=result.get("output") or result.get("content") or "",
                                answer=events.Answer(**answer) if answer else None,
                                rule=result.get("rule") or "",
                                message=result.get("message") or "")


def _question(call_id: str, args: str):
    try:
        return ask.parse(call_id, json.loads(args))
    except (json.JSONDecodeError, TypeError):
        return None
