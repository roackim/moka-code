"""Tool approval gate.

A :class:`~moka_code.harness.roles.Role` maps each tool name to ``"no"``,
``"ask"`` or ``"yes"``.  This module is the single place that turns that into
the harness decision (``"allow"`` / ``"ask"`` / ``"deny"``) and owns the queue
the UI uses to deliver the user's answer on the ``ask`` path.

A role's ``[bash.rules]`` (``ask`` / ``deny`` glob lists) can only escalate a
``bash`` call: deny > ask > the role's value. There is no allow list: a rule
that matched too much would run what was never approved. The rules are a
guard-rail against mistakes, not a boundary (a model can always word a command
around them); the sandbox is the boundary.
"""

from __future__ import annotations

import asyncio
import re
from typing import Iterable, Optional, Tuple, TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - typing only
    from moka_code.harness.roles import Role


def build_prompt(tool_name: str, args: dict) -> str:
    """Build a human-readable permission prompt for a tool call."""
    if tool_name == "read":
        return f"Allow reading file: {args.get('path', 'unknown')}?"
    elif tool_name == "write":
        return f"Allow writing to file: {args.get('path', 'unknown')}?"
    elif tool_name == "edit":
        return f"Allow editing file: {args.get('path', 'unknown')}?"
    elif tool_name == "bash":
        command = args.get("command", "unknown")
        return f"Allow running command: {command}?"
    if "__" in tool_name:
        server, _, tool = tool_name.partition("__")
        return f"Allow MCP server '{server}' to run '{tool}'?"
    return f"Allow {tool_name}?"


#: Characters that belong to a word for a rule's boundaries (``git-push`` is
#: one word, so ``push`` does not match it; ``/usr/bin/rm`` holds ``rm``).
_WORD = r"[\w\-]"


def _normalize(text: str) -> str:
    """Quotes dropped, whitespace collapsed: ``git  "push"`` reads ``git push``."""
    return " ".join(text.replace('"', "").replace("'", "").split())


def _rule_regex(pattern: str) -> "re.Pattern[str]":
    """A rule as a regex: a glob (``*`` ``?`` ``[...]``, ``*`` crossing spaces)
    found anywhere in the command, at word boundaries; a ``*`` at either edge
    lifts that boundary."""
    pattern = _normalize(pattern)
    body, i = "", 0
    while i < len(pattern):
        char = pattern[i]
        if char == "*":
            body += ".*"
        elif char == "?":
            body += "."
        elif char == "[" and "]" in pattern[i + 2:]:
            end = pattern.index("]", i + 2)
            inner = pattern[i + 1:end]
            body += "[" + ("^" + re.escape(inner[1:]) if inner.startswith("!")
                           else re.escape(inner)) + "]"
            i = end
        else:
            body += re.escape(char)
        i += 1
    start = "" if pattern.startswith("*") else f"(?<!{_WORD})"
    end = "" if pattern.endswith("*") else f"(?!{_WORD})"
    return re.compile(start + body + end, re.DOTALL)


def matching_rule(command: str, patterns: Iterable[str]) -> str:
    """The first of ``patterns`` that matches ``command``, else ``""``."""
    command = _normalize(command)
    return next((p for p in patterns if _rule_regex(p).search(command)), "")


class PermissionGate:
    """Maps a role's per-tool setting to a decision and handles ``ask``.

    It owns the user-response queue, so the Harness doesn't have to.
    """

    def __init__(self, role: Optional["Role"] = None):
        self._role = role
        self._user_response_queue: asyncio.Queue[str] = asyncio.Queue()

    @property
    def role(self) -> Optional["Role"]:
        return self._role

    def set_role(self, role: Optional["Role"]) -> None:
        """Replace the active role policy for a conversation."""
        self._role = role

    def set_user_response(self, allowed: bool, message: str = "") -> None:
        """Called by the UI when the user answered a tool's prompt: allowed or
        not, with the message they typed (sent to the model either way)."""
        self._user_response_queue.put_nowait((allowed, message.strip()))

    async def wait_for_user_input(self, prompt: str) -> Tuple[bool, str]:
        """Wait for the user's ``(allowed, message)``."""
        return await self._user_response_queue.get()

    def clear_pending(self) -> None:
        """Drop answers nobody is waiting for (e.g. after a stopped turn).

        Otherwise an "approve" given to a prompt that was stopped would be
        consumed by the *next* permission prompt.
        """
        while not self._user_response_queue.empty():
            self._user_response_queue.get_nowait()

    @staticmethod
    def build_prompt(tool_name: str, args: dict) -> str:
        """Build a human-readable permission prompt for a tool call."""
        return build_prompt(tool_name, args)

    def check(self, tool_name: str, args: dict) -> str:
        """Return ``"allow"``, ``"ask"`` or ``"deny"`` for a tool call."""
        return self.decide(tool_name, args)[0]

    def decide(self, tool_name: str, args: dict) -> Tuple[str, str]:
        """``(decision, rule)``: the decision and the ``[bash.rules]`` pattern
        that made it (``""`` when the role's value did)."""
        role = self._role
        value = role.permission_for(tool_name) if role else "no"
        if value == "no":
            return "deny", ""
        if tool_name == "bash":
            command = args.get("command")
            command = command if isinstance(command, str) else ""
            rule = matching_rule(command, role.bash_deny)
            if rule:
                return "deny", rule
            if value == "yes":
                rule = matching_rule(command, role.bash_ask)
                if rule:
                    return "ask", rule
        return ("allow" if value == "yes" else "ask"), ""


__all__ = [
    "build_prompt",
    "PermissionGate",
]
