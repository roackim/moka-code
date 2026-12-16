import asyncio
import base64
import inspect
import json
import logging
import re
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import AsyncGenerator, Any, Dict, List, Optional, Tuple

from moka_code.harness.llm_status import AgentState
from moka_code.harness.debug import get_debug_stream
from moka_code.harness.compaction import (
    CHARS_PER_TOKEN, COMPACTION_MARKER_PREFIX, cut_index, estimate_tokens, is_marker, transcript)
from moka_code.harness.elision import elide
from moka_code.harness import ask, events, images
from moka_code.harness.endpoint import Endpoint, get_active_endpoint
from moka_code.harness.permissions import PermissionGate
from moka_code.harness.usage import MetricsState, TokenUsage

# Import the minimal toolset
from moka_code.harness.tools import (
    InProcessTransport,
    MinimalToolset,
    ToolTransport,
    create_toolset,
)

import os

logger = logging.getLogger(__name__)



# Fields of a history entry that are sent to the model (see ``_to_api_message``).
_API_FIELDS = ("role", "content", "tool_calls", "tool_call_id")
#: The workspace root's project instructions file (the cross-agent standard).
AGENTS_MD = "AGENTS.md"
#: The workspace's skills folder (``<name>/SKILL.md``), always listed for ``@``.
SKILLS_DIR = ".agents/skills"

# Start of a role notice (``_role_notice``); older sessions hold ``[Role changed from …]``.
_ROLE_NOTICE_PREFIX = "<system-reminder>\nRole "

# Minimum wall-clock seconds between live ``ToolCallDraft`` updates for one
# call. The first named chunk always emits; later updates are time-throttled so
# a large streamed body (e.g. a file write) neither emits an event per delta
# nor freezes the draft line for seconds between size-based strides.
_TOOL_DRAFT_INTERVAL = 0.1

@dataclass
class RunningTool:
    """A tool call executing now: the turn's one (tools run one at a time),
    or a background bash command (``job`` is its id, ``bg1``…)."""
    id: str
    name: str
    args: Dict[str, Any]
    started: float              # ``time.monotonic()``
    task: Any = None
    cancelled: bool = False
    job: str = ""

    @property
    def elapsed(self) -> float:
        return time.monotonic() - self.started


def _format_pieces(pieces: List[tuple]) -> str:
    """Output pieces ``(stream, data)`` as a bash result shows them, without
    the exit line (the command has none yet, or was killed)."""
    parts = []
    for stream in ("stdout", "stderr"):
        text = "".join(data for name, data in pieces if name == stream).rstrip()
        if text:
            parts.append(f"[{stream}]\n{text}")
    return "\n".join(parts)


def _drain_output(first: tuple, queue: asyncio.Queue) -> List[tuple]:
    """``first`` and every output piece already queued behind it, consecutive
    pieces of one stream merged: a command printing fast (one piece per line)
    becomes a few events, not one per line, each of which the UI redraws."""
    merged = [list(first)]
    while not queue.empty():
        stream, data = queue.get_nowait()
        if merged[-1][0] == stream:
            merged[-1][1] += data
        else:
            merged.append([stream, data])
    return [tuple(piece) for piece in merged]


class Harness:
    # Why the last stream ended ("stop", "tool_calls", "length", ...).
    _last_finish_reason: Optional[str] = None
    # Private conversation: not saved, not logged, images kept in a temp folder.
    private = False
    # The workspace's AGENTS.md, appended to the system prompt; read at start
    # and on /reload only (``load_agents_md``), so the prompt stays cacheable.
    agents_md = ""
    agents_md_error: Optional[str] = None
    # Tool names never offered to the model (see ``__init__``).
    hidden_tools: frozenset = frozenset()
    # Called whenever what a saved session holds (``saved_history``) changes:
    # an entry joins history, a tool call starts. Set by whoever saves the
    # conversation, so a crash loses at most the reply streaming.
    on_change = None

    def __init__(self, workspace_path: str | None = None,
                 transport: Optional[ToolTransport] = None,
                 role=None, endpoint: Optional[Endpoint] = None,
                 hidden_tools: frozenset = frozenset()):
        """``role`` / ``endpoint``: start on these instead of the last ones
        used (``state.toml``). ``hidden_tools``: tool names never offered to
        the model whatever the role says (``moka prompt`` hides ``ask``)."""
        self.hidden_tools = frozenset(hidden_tools)
        self.debug_stream = get_debug_stream()
        self.state = AgentState.IDLE
        self.history = []
        # A call waits for the user's approval; ``keep_pending`` (set by the
        # UI when it quits) leaves such a call unanswered for ``resume``.
        self._asking = False
        self.keep_pending = False

        # Tools initialization with minimal toolset
        import os
        self.workspace = workspace_path or os.getcwd()

        # The conversation's role lives in memory. It starts as the last role
        # used, else the user's ``agent`` file, else the first role file that
        # loads; with none, a placeholder without tools (the notice band says so).
        from moka_code.harness import roles
        self.role = role if role is not None else roles.default_role()
        self._role_stat = roles.role_file_stat(self.role.name, self.workspace)
        self.load_agents_md()

        # Permission gate turns the role's per-tool setting into a decision.
        self._permission_gate = PermissionGate(role=self.role)

        # The transport decides where tool bodies actually run. Bare mode
        # (default) uses an in-process transport over the workspace.
        self.transport: ToolTransport = transport or InProcessTransport(
            MinimalToolset(self.workspace)
        )
        self._wire_sandbox_stderr()
        self._rebuild_tools()
        self.debug_stream.log("TOOL_SCHEMAS", self.tool_schemas)

        # Why the active sandbox is not ready (shown on the UI's notice band).
        self.sandbox_problem: str | None = None
        # The active sandbox's name and its file's stat, to tell when the running
        # one may differ from its file (see ``sandbox_drift``).
        self.sandbox_name: str | None = None
        self._sandbox_stat: tuple[int, int] | None = None
        # When the active container's image was built (see ``sandbox_stale``).
        self._image_built: float | None = None
        # The sandbox notice already given to the model, ``(runtime, instructions)``
        # (None until one is recorded): lets ``set_sandbox``/``/reload`` avoid
        # re-announcing an unchanged sandbox (see ``_record_sandbox_change``).
        self._sandbox_announced: tuple[str, str] | None = None
        # The tool call executing now (``RunningTool``); see _abort_tool_calls.
        self._running_tool = None
        # Set while questions wait for ``answer_questions``.
        self._answers: Optional[asyncio.Future] = None
        # User messages steered into the running turn (``steer``).
        self._steers: List[tuple] = []
        # Background bash commands by tool call id, how many were started (for
        # their ids), and the notes of ended ones not yet in history
        # ``(label, text)``. ``on_background_done`` (set by the UI) is called
        # when a note is waiting, so an idle conversation can start a turn.
        self._background: Dict[str, RunningTool] = {}
        self._background_count = 0
        self._background_notes: List[Tuple[str, str]] = []
        self.on_background_done = None
        # Called with the events of background commands, outside the turns:
        # their output (``ToolOutput``) and their end (``BackgroundEnded``).
        self.on_background_event = None
        # USD spent on this conversation, when the provider reports costs
        # (None until one does, so local servers show nothing).
        self.conversation_cost: Optional[float] = None

        # The selected server's endpoint, or ``None`` until a model is picked
        # (/model); nothing is guessed. Resolved here, not from a module-level
        # snapshot, so server settings are never stale.
        self.endpoint: Optional[Endpoint] = (
            endpoint if endpoint is not None else get_active_endpoint())
        self._last_usage: Optional[TokenUsage] = None

        # Reasoning of the response being streamed: text, and the provider's
        # opaque blocks (``reasoning_native``), stored as produced.
        self._current_reasoning: str = ""
        self._current_reasoning_native: List[Dict[str, Any]] = []

    def set_role(self, role) -> None:
        """Apply a role to this conversation before its next turn."""
        from moka_code.harness.roles import Role

        if not isinstance(role, Role):
            raise TypeError("role must be a Role")
        from moka_code.harness import roles

        previous = getattr(self, "role", None)
        self.role = role
        self._role_stat = roles.role_file_stat(role.name, getattr(self, "workspace", None))
        if previous is None or previous.instruction_files != role.instruction_files:
            self.load_agents_md()           # its own instruction files
        self._permission_gate.set_role(role)
        self._rebuild_tools()
        self.debug_stream.log("ROLE", {"name": role.name, "tools": sorted(role.enabled_tool_names())})
        if previous is not None and previous != role:
            self._record_role_change(previous)

    def role_problem(self) -> Optional[str]:
        """How the running role (kept in memory) differs from its file: ``"none"``
        (no role file loads), ``"gone"`` (the file was deleted), ``"changed"``
        (the file now says something else; ``/reload`` applies it), else ``None``.
        A ``stat`` is the gate, so a status refresh costs next to nothing; a
        file touched without changing the role is not a difference."""
        from moka_code.harness import roles

        name = self.role.name
        if name == roles.NO_ROLE:
            return "none"
        stat = roles.role_file_stat(name, getattr(self, "workspace", None))
        if stat is None:
            return "gone"
        if stat != self._role_stat:
            try:
                fresh = roles.load_role(name, getattr(self, "workspace", None))
            except (KeyError, OSError, ValueError):
                return "changed"        # /reload says why it does not load
            if fresh != self.role:
                return "changed"
            self._role_stat = stat
        return None

    def set_sandbox(self, spec, name: str | None = None) -> None:
        """Swap the execution transport (None/``none`` → in-process).

        Tears down the old worker (best effort, synchronously) and rebuilds the
        tool map against the new transport.  Role/permissions are unaffected.
        """
        old = getattr(self, "transport", None)
        close = getattr(old, "close", None)
        if callable(close):
            close()
        new = _build_transport(spec, self.workspace)
        self.transport = new if new is not None else InProcessTransport(
            MinimalToolset(self.workspace)
        )
        self._wire_sandbox_stderr()
        self._rebuild_tools()
        self.sandbox_problem = _sandbox_problem(spec, name)
        self.track_sandbox(name)
        runtime = getattr(spec, "runtime", "none")
        instructions = getattr(spec, "instructions", "") or ""
        self._sandbox_runtime = runtime
        self.debug_stream.log("SANDBOX", runtime)
        # Announce the new environment to the model (see _record_sandbox_change);
        # turning the sandbox off is announced only if one was announced before.
        if runtime != "none" or getattr(self, "_sandbox_announced", None) is not None:
            self._record_sandbox_change(runtime, instructions)

    def track_sandbox(self, name: str | None) -> None:
        """Remember what the running sandbox was built from: its file's stat and,
        for a container, when its image was built. Called on every activation, after
        ``/sandbox build`` and on ``/reload``."""
        from moka_code import projects
        from moka_code.sandbox import image_created

        self.sandbox_name = name
        self._sandbox_stat = projects.sandbox_file_stat(self.workspace, name) if name else None
        spec = getattr(self.transport, "spec", None)
        self._image_built = image_created(spec) if name and spec is not None else None

    def sandbox_stale(self) -> bool:
        """True when the running container's dockerfile is newer than its image:
        ``/reload`` does not help (moka never builds implicitly), ``/sandbox build``
        does. A ``stat`` of the dockerfile is the whole cost."""
        spec = getattr(self.transport, "spec", None)
        if self._image_built is None or spec is None or not spec.dockerfile:
            return False
        try:
            return (Path(self.workspace) / spec.dockerfile).stat().st_mtime > self._image_built
        except OSError:
            return False

    def sandbox_drift(self) -> Optional[str]:
        """How the running sandbox differs from its file: ``"gone"`` (deleted),
        ``"changed"`` (it now says something else; ``/reload`` applies it), else
        ``None``. A ``stat`` is the gate, so a status refresh costs next to nothing;
        a file touched without changing the sandbox is not a difference."""
        name = self.sandbox_name
        if not name:
            return None
        from moka_code import projects

        stat = projects.sandbox_file_stat(self.workspace, name)
        if stat is None:
            return "gone"
        if stat == self._sandbox_stat:
            return None
        entry = projects.load_project(self.workspace).sandboxes.get(name)
        if entry is None or entry.to_spec() != getattr(self.transport, "spec", None):
            return "changed"        # /reload says why it does not load
        return None

    @staticmethod
    def _sandbox_notice(runtime: str, instructions: str = "") -> str:
        """The system notice that tells the model where tools now run."""
        content = f"[Sandbox: {runtime}]"
        instructions = (instructions or "").strip()
        if instructions:
            content += f"\n{instructions}"
        return content

    @staticmethod
    def _is_sandbox_notice(message: Dict[str, Any]) -> bool:
        return (message.get("role") == "system"
                and str(message.get("content", "")).startswith("[Sandbox: "))

    def _record_sandbox_change(self, runtime: str, instructions: str = "",
                               force: bool = False) -> None:
        """Record the running sandbox as a system notice (not a user turn).

        Announce only when the environment actually changed (``force`` re-emits,
        e.g. after compaction dropped it), and keep a single notice for
        consecutive sandbox changes (like ``_record_role_change``).
        """
        state = (runtime, instructions or "")
        if not force and state == getattr(self, "_sandbox_announced", None):
            return
        self._sandbox_announced = state
        content = self._sandbox_notice(runtime, instructions)
        if self.history and self._is_sandbox_notice(self.history[-1]):
            self.history[-1]["content"] = content
            return
        self._add_message_to_history("system", content)

    def _error_text(self, error: Exception) -> str:
        """What a failed turn says. A sandbox transport failure (the worker died,
        hung, or the image talked over it) names the sandbox and the fix; its
        stderr, if any, is already in the error."""
        from moka_code.sandbox import SandboxError

        if not isinstance(error, SandboxError):
            return str(error)
        name = getattr(self, "sandbox_name", None) or getattr(self, "_sandbox_runtime", "sandbox")
        text = str(error)
        if text.startswith("unexpected output from worker"):
            text += " (the image prints on stdout before moka's worker: check its ENTRYPOINT)"
        return f"sandbox {name} failed: {text} → /sandbox restart"

    def sandboxed(self) -> bool:
        """True when tools execute in a sandbox (container/bubblewrap)."""
        return bool(getattr(self.transport, "is_sandbox", False))

    def _wire_sandbox_stderr(self) -> None:
        """Route the sandbox worker's stderr to the debug stream."""
        process = getattr(self.transport, "process", None)
        if process is not None:
            process.on_stderr = lambda line: self.debug_stream.log("SANDBOX_STDERR", line)

    def sandbox_required(self) -> bool:
        """True when the active role needs a sandbox but none is active.

        While this holds the conversation is locked: the UI refuses normal
        submissions and ``chat()`` yields an error instead of running.
        """
        return bool(getattr(self.role, "require_sandbox", False)) and not self.sandboxed()

    def _rebuild_tools(self) -> None:
        """Build the tool map for the active role and cache its schemas.

        Built-ins come from the static registry, bound to the active transport
        (in-process or sandbox). MCP tools come from the connected servers the
        role's ``[mcps]`` table enables, each bound to its server's transport.
        """
        enabled = self.role.enabled_tool_names() - self.hidden_tools
        self.tools_map = {
            name: tool
            for name, tool in create_toolset(
                workspace_path=self.workspace, transport=self.transport
            ).items()
            if name in enabled
        }
        from moka_code import mcp

        self.tools_map.update(mcp.registered_tools(self.role.enabled_mcp_servers()))
        self.tool_schemas = (
            [tool.get_schema() for tool in self.tools_map.values()]
            if self.tools_map else None
        )

    async def ensure_mcp(self) -> None:
        """Connect/reconnect the configured MCP servers, then rebuild the tool
        map so their tools join the next request. Failures are recorded per
        server (``mcp.status()``) and never block the turn."""
        from moka_code import mcp

        await mcp.ensure_ready()
        # A partially-built Harness (tests use ``__new__``) has no role or
        # transport to rebuild against; in the app both always exist.
        if getattr(self, "role", None) is not None and getattr(self, "transport", None) is not None:
            self._rebuild_tools()

    def _role_notice(self, previous_name: str) -> str:
        """What the model is told when the role changes: the role's own prompt
        and the tools it has now, and that the earlier role no longer holds (a
        bare name change is lost against a history written under the old role)."""
        role = self.role
        head = (f"Role changed: {previous_name} → {role.name}." if previous_name != role.name
                else f"Role updated: {role.name}.")
        prompt = (role.prompt or "").strip()
        tools = sorted(getattr(self, "tools_map", None) or {})
        return "\n".join([
            "<system-reminder>",
            f"{head} This notice is from moka, the harness, not from the user.",
            "Instructions and limits from earlier in this conversation no longer apply, "
            "and what was said earlier about your abilities may no longer hold.",
            f"Your instructions now: {prompt}" if prompt else "There are no role instructions now.",
            f"Tools available now: {', '.join(tools)}." if tools
            else "No tools are available now: answer in text, do not attempt tool calls.",
            "</system-reminder>",
        ])

    @staticmethod
    def _is_role_notice(message: Dict[str, Any]) -> bool:
        content = str(message.get("content", ""))
        return message.get("role") == "system" and (
            content.startswith(_ROLE_NOTICE_PREFIX) or content.startswith("[Role changed from "))

    def _record_role_change(self, previous) -> None:
        """Record a change to the active role (``previous`` is the role before it).

        Switches the model has not seen yet collapse into one notice: a pending
        role notice (one among the notices after the last message) is replaced,
        and counted from the role the model last saw (``_role_seen``, the
        ``previous`` of the first pending switch). Back on that same role, no
        notice is left at all.
        """
        pending = None
        for index in range(len(self.history) - 1, -1, -1):
            entry = self.history[index]
            if entry.get("role") != "system":
                break
            if self._is_role_notice(entry):
                pending = index
                break
        if pending is not None:
            seen = getattr(self, "_role_seen", None)
            if seen is not None and seen.name == self.history[pending].get("role_from"):
                previous = seen
            del self.history[pending]
        else:
            self._role_seen = previous
        if previous == self.role:
            return
        self._add_message_to_history("system", self._role_notice(previous.name),
                                     role_from=previous.name)

    def switch_server(self, new_endpoint: Optional[Endpoint]) -> None:
        """Switch to a different LLM endpoint at runtime (``None``: none).

        The old endpoint's connections close once its last request is done.
        """
        old = self.endpoint
        self.endpoint = new_endpoint
        if old is not None and old is not new_endpoint:
            old.retire()
        self._last_usage = None
        if new_endpoint is not None:
            self.debug_stream.log("SWITCH", f"Server switched to: {new_endpoint.name} ({new_endpoint.type}) at {new_endpoint.base_url}")
        logger.info("Switched to server: %s (%s)", new_endpoint.name, new_endpoint.type)

    def _is_compaction_message(self, msg: Dict[str, Any]) -> bool:
        """Return True if message is a compaction marker message."""
        return is_marker(msg)

    def _get_last_compaction_index(self) -> Optional[int]:
        """Get index of the most recent compaction marker, if any."""
        for i in range(len(self.history) - 1, -1, -1):
            if self._is_compaction_message(self.history[i]):
                return i
        return None

    def _get_effective_history(self) -> List[Dict[str, Any]]:
        """Return history slice sent to the LLM, starting from latest compaction marker."""
        last_compaction_idx = self._get_last_compaction_index()
        if last_compaction_idx is None:
            return self.history
        return self.history[last_compaction_idx:]

    def _to_api_message(self, entry: Dict[str, Any]) -> Dict[str, Any]:
        """Project a stored history entry onto the API message shape.

        Only API fields leave (``_API_FIELDS``; moka's ``id``, ``source``,
        image references and stored reasoning stay home). Image references
        become content parts, encoded only here.
        """
        msg = {key: entry[key] for key in _API_FIELDS if key in entry}
        if entry.get("images"):
            msg["content"] = images.api_content(msg.get("content"), entry["images"])
        return msg

    def _api_history(self) -> List[Dict[str, Any]]:
        """The effective history as API messages, with the reasoning sent back
        when the role preserves thinking (the provider's own field,
        ``Endpoint.replay``)."""
        endpoint = getattr(self, "endpoint", None)
        preserve = getattr(getattr(self, "role", None), "preserve_thinking", False)
        replay = endpoint.replay if endpoint is not None and preserve else None
        api = []
        # Role/sandbox notices are stored as ``system`` entries but sent folded
        # into the next user message: a mid-history system message breaks
        # templates (Qwen: "System message must be at the beginning").
        notices: List[str] = []
        for entry in self._get_effective_history():
            if entry.get("role") == "system":
                notices.append(str(entry.get("content") or ""))
                continue
            if notices and entry.get("role") == "user":
                entry = {**entry, "content": "\n\n".join(notices + [entry.get("content") or ""])}
                notices = []
            msg = self._to_api_message(entry)
            if (replay and entry.get("role") == "assistant"
                    and not self._is_compaction_message(entry)):
                msg.update(replay(entry))
            api.append(msg)
        if notices:
            api.append({"role": "user", "content": "\n\n".join(notices)})
        return api

    def _add_message_to_history(self, role: str, content: Optional[str], **kwargs) -> str:
        """Add a message to history with a unique ID.
        
        Args:
            role: Message role (user, assistant, tool)
            content: Message content
            **kwargs: Additional fields (tool_calls, tool_call_id, name, etc.)
            
        Returns:
            The generated message ID
        """
        msg_id = uuid.uuid4().hex[:8]  # 8-char short ID instead of full UUID
        msg = {
            "id": msg_id,
            "role": role,
            "content": content,
            **kwargs
        }
        self.history.append(msg)
        self._changed()
        return msg_id

    def _changed(self) -> None:
        if self.on_change is not None:
            self.on_change()

    def saved_history(self) -> List[Dict[str, Any]]:
        """History as a saved session holds it: as it is, and while a tool
        call runs, a stopped answer to it. A session read back after moka died
        during a call then does not run that call again (``resume``): it may
        have done part of its work. A call not started yet stays unanswered."""
        running = getattr(self, "_running_tool", None)
        if running is None:
            return self.history
        return self.history + [{
            "id": uuid.uuid4().hex[:8], "role": "tool", "tool_call_id": running.id,
            "content": "[INTERRUPTED] moka stopped while this tool call ran; it may "
                       "have done part of its work. Check before running it again.",
            "outcome": "stopped",
        }]

    def _answer_call(self, call_id: str, name: str, outcome: str, text: str,
                     output: Optional[str] = None, **facts) -> events.ToolResult:
        """Answer a tool call: ``text`` (what the model reads) goes in history
        with the ``outcome`` and ``facts`` (``diff``, ``answer``, ``rule``,
        ``message``) the transcript is drawn from, live and on resume; outside
        ``_API_FIELDS``, never sent. Returns the call's event, carrying
        ``output`` (what the transcript shows) when given, else ``text``. A
        shown ``output`` other than ``text`` is kept too (bounded), except a
        completed call's: its full output is shown live only, a resumed one
        shows ``text``. A call the user allowed with a ``message`` tells the
        model so, above its result."""
        if output is not None and output != text and outcome != "completed":
            facts["output"] = elide(output)
        message = facts.get("message")
        if message and outcome != "denied":
            text = f"[TOOL APPROVED] Approved by the user. User message: {message}\n\n{text}"
        facts = {key: value for key, value in facts.items() if value}
        self._add_message_to_history("tool", text, tool_call_id=call_id, outcome=outcome, **facts)
        answer = facts.get("answer")
        return events.ToolResult(id=call_id, name=name, outcome=outcome,
                                 output=text if output is None else output,
                                 answer=events.Answer(**answer) if answer else None,
                                 rule=facts.get("rule", ""), message=message or "")

    def running_tools(self) -> List[RunningTool]:
        """The tool calls executing now: the turn's (at most one), then the
        background commands."""
        running = getattr(self, "_running_tool", None)
        tools = [running] if running is not None and not running.cancelled else []
        return tools + [job for job in getattr(self, "_background", {}).values()
                        if not job.cancelled]

    def cancel_tool(self, tool_call_id: str) -> bool:
        """Kill one running tool call without stopping the turn: the model gets
        a cancelled result and carries on (a background command: its note says
        so). False when it is not running."""
        job = getattr(self, "_background", {}).get(tool_call_id)
        if job is not None and not job.cancelled:
            job.cancelled = True
            job.task.cancel()
            return True
        running = getattr(self, "_running_tool", None)
        if running is None or running.id != tool_call_id or running.cancelled:
            return False
        running.cancelled = True
        try:
            self.transport.cancel_active(running.name)
        except Exception:  # pragma: no cover - best effort
            logger.warning("Could not stop tool %s", running.name, exc_info=True)
        return True

    def _bash_timeout(self, args: Dict[str, Any]) -> float:
        """A bash command's limit: the model's own ``timeout`` (seconds), else
        the role's ``tool_timeout`` (0 by default: none)."""
        asked = args.get("timeout")
        if isinstance(asked, (int, float)) and not isinstance(asked, bool) and asked > 0:
            return float(asked)
        return self.role.tool_timeout

    def _start_background(self, tool_call_id: str, args: Dict[str, Any]) -> str:
        """Start a ``bash`` call with ``background: true`` and return its result
        at once; its output is kept until it ends, then a note joins the
        conversation (``_background_ended``)."""
        self._background_count += 1
        job_id = f"bg{self._background_count}"
        pieces: List[tuple] = []
        timeout = self._bash_timeout(args)
        loop = asyncio.get_running_loop()

        def on_output(stream: str, data: str) -> None:
            pieces.append((stream, data))
            if self.on_background_event is not None:
                # From the tool's thread, maybe: told on the loop.
                loop.call_soon_threadsafe(self._background_event, events.ToolOutput(
                    id=tool_call_id, name="bash", stream=stream, data=data))

        task = asyncio.ensure_future(self.tools_map["bash"].execute(
            on_output=on_output, **{**args, "timeout": timeout}))
        job = RunningTool(tool_call_id, "bash", args, time.monotonic(), task, job=job_id)
        self._background[tool_call_id] = job
        task.add_done_callback(lambda _task: self._background_ended(job, pieces))
        limit = f", or when it is killed after {timeout:g}s (its timeout)" if timeout > 0 else ""
        return (f"Started in the background as {job_id}. Its output comes in a later "
                f"message when it ends{limit}.")

    def _background_ended(self, job: RunningTool, pieces: List[tuple]) -> None:
        """Queue the note of an ended background command for the next request."""
        if self._background.pop(job.id, None) is None:
            return                                  # killed on exit: no one to tell
        task = job.task
        seconds = f"{job.elapsed:.0f}s"
        output = _format_pieces(pieces)
        code: Optional[int] = None
        if job.cancelled or task.cancelled():
            outcome, how = "killed", f"was killed by the user after {seconds}"
        elif task.exception() is not None:
            outcome, how = "failed", f"failed after {seconds}: {self._error_text(task.exception())}"
        else:
            result = str(task.result())
            found = re.search(r"\[exit:(-?\d+)\]\s*$", result)
            if found:
                code = int(found.group(1))
                outcome, how, output = "done", f"exited with code {code} after {seconds}", result
            else:                                   # a timeout or a tool error
                outcome, how = "failed", f"ended after {seconds}: {result}"
        self._background_event(events.BackgroundEnded(
            id=job.id, job=job.job, outcome=outcome, how=how,
            seconds=round(job.elapsed, 1), code=code))
        command = " ".join(str(job.args.get("command", "")).split())
        label = f"{job.job} {how} · {command[:60]}"
        text = (f"<system-reminder>\nBackground command {job.job} ({command}) {how}.\n"
                f"{output or '(no output)'}\n</system-reminder>")
        self._background_notes.append((label, elide(text)))
        if self.on_background_done is not None:
            self.on_background_done()

    def _background_event(self, event) -> None:
        """Tell the UI about a background command (``on_background_event``);
        its failure never reaches the command."""
        if self.on_background_event is None:
            return
        try:
            self.on_background_event(event)
        except Exception:
            logger.warning("A background event was not told", exc_info=True)

    def background_waiting(self) -> bool:
        """A background command's note waits for a turn to take it."""
        return bool(self._background_notes)

    def background_running(self) -> bool:
        """A background command is still running (its note is to come)."""
        return bool(self._background)

    def kill_background(self) -> None:
        """Kill every background command (moka exits, the conversation is
        replaced); no notes follow, and waiting ones are dropped."""
        self._background_notes = []
        jobs, self._background = list(getattr(self, "_background", {}).values()), {}
        for job in jobs:
            job.cancelled = True
            job.task.cancel()

    def _take_background_notes(self) -> List[events.Event]:
        """Ended background commands' notes join history (between two requests)."""
        taken = []
        while self._background_notes:
            label, text = self._background_notes.pop(0)
            message_id = self._add_message_to_history(
                "user", text, source="background", label=label)
            taken.append(events.BackgroundDone(message_id=message_id, label=label))
        return taken

    def answer_questions(self, answers: Optional[Dict[str, events.Answer]]) -> bool:
        """Answer the questions of the pending ``events.Questions``: an
        ``Answer`` per question id (a missing id is left unanswered), or
        ``None`` when the user dismissed them. False when nothing is waiting."""
        pending = self._answers
        if pending is None or pending.done():
            return False
        pending.set_result(answers)
        return True

    async def _wait_for_answers(self) -> Optional[Dict[str, events.Answer]]:
        self._answers = asyncio.get_running_loop().create_future()
        try:
            return await self._answers
        finally:
            self._answers = None

    def set_user_response(self, allowed: bool, message: str = ""):
        """Called by the UI when the user answered a tool's prompt."""
        self._permission_gate.set_user_response(allowed, message)

    def _abort_tool_calls(self, tool_calls_list: List[Dict[str, Any]]) -> None:
        """Clean up after a turn stopped during tool execution.

        - the running tool is killed (a bash command, or the sandbox worker so
          its orphaned request cannot interleave with the next one);
        - every call of the turn without a result gets a "cancelled" tool
          message, since an assistant ``tool_calls`` entry with no answer makes
          the next request invalid;
        - answers queued for a stopped permission prompt are dropped.
        """
        running = getattr(self, "_running_tool", None)
        if running is not None:
            try:
                self.transport.cancel_active(running.name)
            except Exception:  # pragma: no cover - best effort
                logger.warning("Could not stop tool %s", running.name, exc_info=True)
            running.task.cancel()
            self._running_tool = None

        # Quitting while a call waits for approval leaves it, and the calls
        # after it, unanswered: the saved session asks again when resumed
        # (``resume``). A /stop cancels them.
        keep = getattr(self, "_asking", False) and getattr(self, "keep_pending", False)
        self._asking = False
        answered = {m.get("tool_call_id") for m in self.history if m.get("role") == "tool"}
        for tc in tool_calls_list:
            if tc["id"] not in answered and not keep:
                self._add_message_to_history(
                    role="tool",
                    content="[CANCELLED] The user stopped the turn before this tool call finished.",
                    tool_call_id=tc["id"], outcome="stopped",
                )
        self._permission_gate.clear_pending()
        self.state = AgentState.IDLE

    async def _wait_for_user_input(self, prompt: str) -> Tuple[bool, str]:
        """Wait for the user's ``(allowed, message)`` via the UI."""
        return await self._permission_gate.wait_for_user_input(prompt)

    def _build_permission_prompt(self, tool_name: str, args: dict) -> str:
        """Build a human-readable permission prompt for a tool call."""
        return PermissionGate.build_prompt(tool_name, args)

    def _add_cost(self, usage: Optional[TokenUsage]) -> None:
        """Add a request's reported cost to the conversation total."""
        cost = getattr(usage, "cost", None)
        if cost is not None:
            self.conversation_cost = (getattr(self, "conversation_cost", None) or 0.0) + cost

    def load_history(self, history: List[Dict[str, Any]]) -> None:
        """Replace the conversation (``/import``); its cost starts over, and
        the old one's background commands end (no note would make sense here)."""
        self.history = history
        self._last_usage = None
        self.conversation_cost = None
        self.kill_background()

    def truncate_history(self, message_id: str) -> bool:
        """Drop the entry with this id and everything after it (editing a user
        message in place). False when no entry has that id. A compaction whose
        last entry went keeps its line after what is left (``until``)."""
        for index, entry in enumerate(self.history):
            if entry.get("id") == message_id:
                del self.history[index:]
                self._last_usage = None
                ids = {e.get("id") for e in self.history}
                for kept in self.history:
                    meta = kept.get("compaction")
                    if meta and meta.get("until") not in ids:
                        meta["until"] = self.history[-1]["id"]
                return True
        return False

    def uncompacted_estimate(self, message_id: str) -> Optional[int]:
        """When cutting the history back to before this entry drops a
        compaction, the tokens the next request would then take (the summarized
        messages are sent again); None when it drops none."""
        index = next((i for i, e in enumerate(self.history) if e.get("id") == message_id), None)
        if index is None or not any(self._is_compaction_message(e) for e in self.history[index:]):
            return None
        history, usage = self.history, self._last_usage
        try:
            self.history, self._last_usage = history[:index], None
            return self.context_estimate()
        finally:
            self.history, self._last_usage = history, usage

    def set_private(self, on: bool) -> None:
        """Enter or leave private mode (``/private``; ``/clear`` leaves it)."""
        self.private = on
        self.debug_stream.muted = on
        images.set_private(on)

    def clear_history(self):
        """Clear the conversation history for the agent (and end its
        background commands)."""
        self.history = []
        self.conversation_cost = None
        self.kill_background()
        # Drop the provider-reported usage so the status bar no longer shows
        # the previous conversation's accumulated context after /clear.
        self._last_usage = None
        self.debug_stream.log("CLEAR", "Conversation history cleared")
    
    def list_files_and_folders(self) -> List[str]:
        """Returns a bounded list of files/folders for the @ file picker.

        Uses a depth/max-files-bounded walk so it stays responsive on huge
        trees (e.g. ``$HOME``). Not cached: the input walks it once per open
        menu, so files created since the last ``@`` show up.
        """
        from moka_code.harness.context_builder import list_files_bounded, list_tree
        from moka_code import settings

        entries = list_files_bounded(
            self.workspace,
            max_files=settings.config.context_max_files,
            max_depth=settings.config.context_max_depth,
            ignore_gitignore=settings.config.context_ignore_gitignore,
            ignore_dotfiles=settings.config.context_ignore_dotfiles,
        )
        # Skills are always listed whole, whatever the bounds and filters.
        seen = set(entries)
        return entries + [entry for entry in list_tree(self.workspace, SKILLS_DIR)
                          if entry not in seen]

    def _context_window(self) -> Optional[int]:
        return self.endpoint.context_window() if self.endpoint is not None else None

    def context_estimate(self) -> int:
        """Tokens the next request will take: the context the server reported
        after the last reply plus an estimate for what was added since, or an
        estimate of the whole request when nothing was reported yet."""
        usage = getattr(self, "_last_usage", None)
        at = getattr(self, "_usage_at", None)
        if usage is not None and usage.context_tokens is not None \
                and at is not None and at <= len(self.history):
            return usage.context_tokens + estimate_tokens(self.history[at:])
        schemas = getattr(self, "tool_schemas", None)
        tools = json.dumps(schemas, ensure_ascii=False) if schemas else ""
        # The request's image parts are base64 and not counted; size them from
        # the history's references instead.
        pictures = sum(images.tokens(image) for entry in self._get_effective_history()
                       for image in entry.get("images") or ())
        return (estimate_tokens(self._request_messages()) + pictures
                + len(tools) // CHARS_PER_TOKEN)

    async def compact_history(self, whole_if_needed: bool = True) -> Dict[str, Any]:
        """``compact`` run to its end, without its events.

        Returns:
            Summary stats describing the compaction operation.
        """
        result: Dict[str, Any] = {}
        async for _ in self.compact(whole_if_needed, result):
            pass
        return result

    async def compact(self, whole_if_needed: bool = True,
                      result: Optional[Dict[str, Any]] = None) -> AsyncGenerator[events.Event, None]:
        """Summarize the older part of the effective history with one LLM call
        and insert the compaction marker before the newest turns, which stay
        word for word (``context.compact_keep`` of the window).

        With nothing older than the newest turn to summarize, everything is
        summarized, unless ``whole_if_needed`` is False (a running turn).

        Yields ``CompactionStarted`` once there is something to summarize, a
        ``CompactionText`` per piece of the summary as it streams, then
        ``Compacted``. ``result`` is filled with the stats ``compact_history``
        returns (``ok`` False, and nothing yielded, when there is nothing to do).
        A failed request raises.
        """
        from moka_code import settings

        result = {} if result is None else result
        if self.endpoint is None:
            raise RuntimeError("no model selected (/model)")
        tokens_before = self.context_estimate()
        effective_history = list(self._get_effective_history())
        if not effective_history:
            result.update(ok=False, reason="empty", message="No messages to compact.")
            return

        # Avoid compacting if the effective history is already only one compaction marker.
        if len(effective_history) == 1 and self._is_compaction_message(effective_history[0]):
            result.update(ok=False, reason="already_compacted",
                          message="History is already compacted.")
            return

        offset = self._get_last_compaction_index() or 0
        # The kept share is of the window; unknown, of the token limit set instead.
        window = self._context_window() or settings.config.context_compact_at_tokens or 0
        cut = cut_index(effective_history, int(window * settings.config.context_compact_keep))
        head = effective_history[:cut]
        if not head or all(self._is_compaction_message(e) for e in head):
            if not whole_if_needed:
                result.update(ok=False, reason="no_head",
                              message="nothing before the current turn to summarize")
                return
            cut, head = len(effective_history), effective_history
        tail = effective_history[cut:]
        yield events.CompactionStarted()

        summarize_user = {
            "role": "user",
            "content": (
                "Summarize the following conversation for future continuation. "
                "The summary will replace these messages. It is not the end of the "
                "conversation: the most recent messages, which you do not see here, follow "
                "it unchanged (often the request being worked on right now), and they win "
                "wherever they differ from it. So write a record up to this point that lets "
                "the work carry on, not instructions. Include:\n"
                "- The user's overall goal, and the instructions and preferences they "
                "stated (they still apply)\n"
                "- Key decisions and their reasoning; where a design was replaced, only the "
                "one that replaced it\n"
                "- Technical constraints and requirements\n"
                "- State at the end of these messages: what is done, what was being worked "
                "on and how far it got\n"
                "- Exact file paths, names, commands and error messages that still matter\n"
                "- Failed attempts and why they failed\n\n"
                "Do not reproduce raw tool output; state what it showed. Keep code only "
                "where it is needed to continue (an unresolved error, a snippet being "
                "worked on). Be factual; do not invent details.\n\n"
                "Conversation:\n" + transcript(
                    head,
                    filter_thoughts=settings.config.context_compact_filter_thoughts,
                    filter_tool_calls=settings.config.context_compact_filter_tool_calls)
            ),
        }

        summary_text = ""
        usage = None
        async for chunk in self.endpoint.stream(self._system_messages() + [summarize_user]):
            summary_text += chunk.text
            usage = chunk.usage or usage
            if chunk.text:
                yield events.CompactionText(chunk.text)
        self._add_cost(usage)       # one request, one cost: the last usage reported
        summary_text = summary_text.strip()

        if not summary_text:
            raise RuntimeError("Compaction failed: model returned empty summary")

        compact_message = (
            f"{COMPACTION_MARKER_PREFIX}\n"
            f"compacted_messages={len(head)}\n\n"
            f"{summary_text}"
        )

        compaction_id = uuid.uuid4().hex[:8]
        marker = {"id": compaction_id, "role": "assistant", "content": compact_message}
        position = offset + cut
        # Compaction replaces the messages before the marker; re-emit the active
        # sandbox's notice (with its instructions) right after it, ahead of the
        # kept turns, so the model still knows where tools run. ``none`` is not
        # re-emitted: no sandbox is not news.
        inserted = [marker]
        announced = getattr(self, "_sandbox_announced", None)
        if announced and announced[0] != "none" and not any(self._is_sandbox_notice(e) for e in tail):
            inserted.append({"id": uuid.uuid4().hex[:8], "role": "system",
                             "content": self._sandbox_notice(*announced)})
        # Likewise the last role notice: the summary was written from turns under
        # an earlier role, and must not outweigh the role the model runs now.
        dropped = [e for e in self.history[:position] if self._is_role_notice(e)]
        if dropped and not any(self._is_role_notice(e) for e in tail):
            inserted.append({"id": uuid.uuid4().hex[:8], "role": "system",
                             "content": dropped[-1]["content"]})
        self.history[position:position] = inserted
        self._last_usage = None         # the count no longer matches the history
        tokens_after = self.context_estimate()
        # Shown by the transcript's compaction line (never sent: not an API
        # field). ``until`` is the last entry when it happened: the line goes
        # after it, and the kept messages it lists end there.
        marker["compaction"] = {"before": tokens_before, "after": tokens_after,
                                "until": self.history[-1]["id"]}
        self.debug_stream.log("COMPACT", f"Inserted compaction marker {compaction_id} over {len(head)} messages, kept {len(tail)}")

        result.update(
            ok=True,
            message_id=compaction_id,
            compacted_messages=len(head),
            kept_messages=len(tail),
            summary_chars=len(summary_text),
            tokens_before=tokens_before,
            tokens_after=tokens_after,
        )
        yield events.Compacted(compaction_id, tokens_after)

    async def _auto_compact(self, at: float, at_tokens: int, running: bool) -> AsyncGenerator[events.Event, None]:
        """Compact when the next request would reach ``at`` of the context window
        or ``at_tokens`` tokens, whichever comes first (0: that one off; the share
        needs a known window, the count does not).
        ``running``: a turn is in progress, so only older turns may be summarized
        and a compaction that cannot get under the limit counts as failed. Sets
        ``_auto_compact_failed``."""
        self._auto_compact_failed = False
        window = self._context_window()
        limits = ([at * window] if at > 0 and window else []) + ([at_tokens] if at_tokens > 0 else [])
        if not limits:
            return
        limit = min(limits)
        used = self.context_estimate()
        if used < limit:
            return
        result: Dict[str, Any] = {}
        try:
            async for event in self.compact(whole_if_needed=not running, result=result):
                yield event
        except Exception as exc:
            result = {"ok": False, "message": str(exc)}
        if not result.get("ok"):
            self._auto_compact_failed = True
            yield events.CompactionFailed(
                f"Auto-compact failed: {result.get('message', 'unknown error')}")
            return
        after = result["tokens_after"]
        if running and after >= limit:
            self._auto_compact_failed = True
            full = f"{after * 100 // window}% full" if window else f"{after} tokens"
            yield events.Notice(f"Still {full} after compacting; nothing more to summarize", "error")

    async def check_connection(self) -> bool:
        """Check if the LLM server is reachable."""
        return self.endpoint is not None and await self.endpoint.check_connection()

    def load_agents_md(self) -> None:
        """Read the role's instruction files (``instruction_files``: AGENTS.md by
        default; at start, on /reload and when the role changes, never per
        turn) into ``agents_md``, each under a line naming it. A path in the
        project is the workspace's; ``~/…`` or ``/…`` is outside it. Missing is
        fine; unreadable is ``agents_md_error``. ``context.agents_md = false``
        leaves them all unread."""
        from moka_code import settings

        self.agents_md, self.agents_md_error = "", None
        if not settings.config.context_agents_md:
            return
        parts, errors = [], []
        for name in getattr(getattr(self, "role", None), "instruction_files", (AGENTS_MD,)):
            outside = name.startswith(("~", "/"))
            path = Path(name).expanduser() if outside else Path(self.workspace) / name
            try:
                text = path.read_text(encoding="utf-8").strip()
            except FileNotFoundError:
                continue
            except (OSError, UnicodeDecodeError) as exc:
                errors.append(f"{name} not read: {exc}")
                continue
            if text:
                where = f"from {name}" if outside else f"from {name} in the workspace root"
                parts.append(f"Project instructions, {where}:\n\n{text}")
        self.agents_md = "\n\n".join(parts)
        self.agents_md_error = "; ".join(errors) or None

    def _system_messages(self) -> List[Dict[str, Any]]:
        """The system prompt: the active role's ``prompt``, then its instruction
        files (``AGENTS.md`` by default: the project's own instructions)."""
        parts = [(getattr(getattr(self, "role", None), "prompt", "") or "").strip()]
        if self.agents_md:
            parts.append(self.agents_md)
        prompt = "\n\n".join(part for part in parts if part)
        return [{"role": "system", "content": prompt}] if prompt else []

    def _request_messages(self) -> List[Dict[str, Any]]:
        """The exact message list the next request sends: the role's system
        prompt, then the effective history as API messages. The one place a
        request is built."""
        return self._system_messages() + self._api_history()

    @staticmethod
    def _assemble_tool_calls(buffer: Dict) -> list:
        """Reconstruct tool_call dicts from the stream buffer.

        Keys may be mixed int (index fallback) and str (id), so ordering sorts
        by the buffered integer index to stay type-safe.
        """
        calls = []
        for tc_data in sorted(
            buffer.values(),
            key=lambda t: (t.get("index", 0), str(t.get("id") or "")),
        ):
            calls.append({
                "id": tc_data["id"] or f"idx_{tc_data.get('index', 0)}",
                "type": "function",
                "function": {
                    "name": tc_data["function"]["name"],
                    "arguments": tc_data["function"]["arguments"]
                }
            })
        return calls

    async def _stream_llm_response(self, messages: List[Dict[str, Any]]) -> AsyncGenerator[events.Event, None]:
        """Stream LLM response and collect content/tool calls.

        Yields: Reasoning, Token, Usage, and ToolCallDraft events. The draft
        events announce a tool call as its arguments stream (so the UI is never
        blank while the model writes them). The complete calls are emitted
        later, in execution order, by ``_execute_tool_calls`` so a pending
        permission prompt blocks every subsequent tool call.

        Sets: self._last_full_content, _last_full_reasoning,
              _last_reasoning_native, _last_tool_calls.
        """
        from moka_code import settings

        self.state = AgentState.THINKING
        self.debug_stream.log("REQUEST", messages)

        request_start_time = time.perf_counter()
        thought_seconds: Optional[float] = None
        first_chunk_received = False
        ttft_ms = None

        metrics = MetricsState()
        # The answer exactly as the server sent it: never parsed (no inline
        # ``<think>`` tags split out; reasoning comes only in its own fields).
        full_content = ""
        tool_calls_buffer: Dict[int, Dict[str, Any]] = {}
        # Maps a tool-call index -> the active buffer key (a tool-call id, or
        # the index itself when no id was ever seen) so id-less argument deltas
        # continue the right slot. Reset each stream.
        self._active_tool_slot_by_index: Dict[int, Any] = {}
        # Buffer key -> (args length, time) of the last ToolCallDraft announced.
        draft_emitted: Dict[Any, Tuple[int, float]] = {}
        # Keep the previous provider-reported usage until a new one arrives.
        # Resetting here made the status bar flicker between the authoritative
        # count and the (lower) heuristic estimate during generation.

        # Reset live reasoning accumulator for this generation
        self._current_reasoning = ""
        self._current_reasoning_native = []

        metrics_interval = settings.config.ui_metrics_refresh_interval

        chunk_count = 0
        empty_chunks = 0
        stream_usage: Optional[TokenUsage] = None
        self._last_finish_reason = None
        async for chunk in self.endpoint.stream(messages, tools=self.tool_schemas):
            chunk_count += 1

            if chunk.usage is not None:
                metrics.set_usage(chunk.usage)
                self._last_usage = chunk.usage
                self._usage_at = len(self.history)      # what that count covers
                stream_usage = chunk.usage

            if chunk.reasoning_native is not None:
                self._current_reasoning_native = chunk.reasoning_native

            if not (chunk.text or chunk.reasoning or chunk.tool_calls or chunk.finish):
                empty_chunks += 1
                logger.debug(f"Chunk {chunk_count}: empty")
                continue

            if chunk.finish:
                self._last_finish_reason = chunk.finish
                logger.debug(f"Chunk {chunk_count}: finish_reason={chunk.finish}")
                if chunk_count <= 3:
                    logger.warning(f"Got finish_reason={chunk.finish} on chunk {chunk_count} - very early finish! Possible API error or content filter.")
                    logger.debug(f"  Full chunk: {chunk}")

            if not first_chunk_received:
                ttft = time.perf_counter() - request_start_time
                ttft_ms = ttft * 1000
                logger.info(f"Time-to-first-token: {ttft_ms:.0f}ms")
                self.debug_stream.log("TTFT", f"{ttft_ms:.0f}ms")
                first_chunk_received = True
                metrics.ttft_ms = ttft_ms

            # 1. Reasoning, from the server's own fields.
            reasoning = chunk.reasoning
            if reasoning:
                if self.state != AgentState.THINKING:
                    self.state = AgentState.THINKING
                metrics.ensure_started()
                self._current_reasoning += reasoning
                yield events.Reasoning(text=reasoning)
                m = metrics.maybe_metrics(metrics_interval)
                if m:
                    yield m
                # No ``continue``: a chunk may also carry content or tool-call
                # fragments (at the reasoning→answer transition), which would
                # otherwise be dropped and corrupt the call's arguments.

            # The thought ends where the answer or a tool call begins.
            if thought_seconds is None and (chunk.text or chunk.tool_calls):
                thought_seconds = time.perf_counter() - request_start_time

            # 2. Content, verbatim.
            content = chunk.text
            if content:
                metrics.ensure_started()
                if self.state != AgentState.ANSWERING:
                    self.state = AgentState.ANSWERING
                full_content += content
                yield events.Token(text=content)
                m = metrics.maybe_metrics(metrics_interval)
                if m:
                    yield m

            # 3. Handle Tool Calls
            if chunk.tool_calls:
                for tc in chunk.tool_calls:
                    # Robust keying for streaming providers. Deltas for ONE call
                    # carry the id only on the first chunk and id-less
                    # argument fragments afterwards; but the model may also
                    # emit SEVERAL distinct calls that share the same index.
                    # So: when an id is present, key by it (start/continue a
                    # dedicated slot); when absent, continue the slot currently
                    # active for this index.
                    if tc.id:
                        key = tc.id
                        if tc.id not in tool_calls_buffer:
                            tool_calls_buffer[tc.id] = {
                                "index": tc.index,
                                "id": tc.id,
                                "type": "function",
                                "function": {"name": "", "arguments": ""}
                            }
                        # Remember this id as the active slot for the index, so
                        # subsequent id-less argument deltas attach correctly.
                        self._active_tool_slot_by_index[tc.index] = tc.id
                    else:
                        # No id: this is a continuation of whatever call is
                        # currently occupying this index.
                        key = self._active_tool_slot_by_index.get(tc.index)
                        if key is None:
                            # Very first delta had no id either — key by index.
                            key = tc.index
                        if key not in tool_calls_buffer:
                            tool_calls_buffer[key] = {
                                "index": tc.index,
                                "id": None,
                                "type": "function",
                                "function": {"name": "", "arguments": ""}
                            }

                    if tc.name:
                        tool_calls_buffer[key]["function"]["name"] += tc.name
                    if tc.arguments:
                        tool_calls_buffer[key]["function"]["arguments"] += tc.arguments

                    # Announce the in-progress call so the UI can render a live
                    # draft line (spinner + name + args so far) instead of
                    # sitting on the thinking line until the stream ends.
                    buffered = tool_calls_buffer[key]
                    draft_name = buffered["function"]["name"]
                    draft_args = buffered["function"]["arguments"]
                    now = time.perf_counter()
                    announced = draft_emitted.get(key)
                    if draft_name and (
                        announced is None
                        or (len(draft_args) > announced[0]
                            and now - announced[1] >= _TOOL_DRAFT_INTERVAL)
                    ):
                        draft_emitted[key] = (len(draft_args), now)
                        yield events.ToolCallDraft(
                            id=buffered["id"] or f"idx_{buffered.get('index', 0)}",
                            name=draft_name,
                            args=draft_args,
                        )

        # One request, one cost: the last usage the stream reported.
        self._add_cost(stream_usage)

        # Yield final metrics
        m = metrics.final_metrics()
        if m:
            yield m

        # Reconstruct tool calls list
        tool_calls_list = []
        if tool_calls_buffer:
            tool_calls_list = self._assemble_tool_calls(tool_calls_buffer)

        full_reasoning = self._current_reasoning
        if full_content and not tool_calls_list:
            self.debug_stream.log("RESPONSE", full_content)
        if tool_calls_list:
            self.debug_stream.log("TOOL_CALLS", tool_calls_list)

        if not full_content and not tool_calls_list:
            logger.warning(f"LLM returned empty response - no content and no tool calls! Received {chunk_count} chunks ({empty_chunks} empty)")
            logger.debug(f"Total tokens received: {metrics.total_tokens}")
            if chunk_count <= 3:
                logger.warning("Very few chunks received - likely server error or immediate EOF")
        else:
            logger.debug(f"LLM response: {len(full_content)} chars content, {len(tool_calls_list)} tool calls from {chunk_count} chunks")

        # Store results for caller
        self._last_full_content = full_content
        self._last_full_reasoning = full_reasoning
        self._last_reasoning_native = self._current_reasoning_native
        # From the request to the first answer or tool-call chunk, as the
        # transcript's "thought for Xs" (kept with the reasoning for resume).
        if thought_seconds is None:
            thought_seconds = time.perf_counter() - request_start_time
        self._last_thought_seconds = round(thought_seconds, 1)
        self._last_tool_calls = tool_calls_list


    async def _execute_tool_calls(
        self, 
        tool_calls_list: List[Dict[str, Any]],
    ) -> AsyncGenerator[events.Event, None]:
        """
        Execute all tool calls following the state machine flow.

        Yields ToolCall, PermissionRequest and ToolResult events strictly in
        order: a tool is announced immediately before its permission decision,
        so a pending ``ask`` blocks every later tool from appearing.
        """
        self.state = AgentState.THINKING
        # Images returned by ``read``; attached after the tool results
        # (providers do not accept images in ``tool`` messages).
        tool_images: List[Dict[str, Any]] = []
        tool_image_paths: List[str] = []
        # ``(outcome, text, answer)`` per ``ask`` call, filled for a whole run
        # of adjacent asks when its first one comes up.
        ask_results: Dict[str, Tuple[str, str, Optional[Dict[str, Any]]]] = {}

        for index, tc in enumerate(tool_calls_list):
            tool_name = tc["function"]["name"]
            tool_args = tc["function"]["arguments"]
            tool_call_id = tc["id"]
            
            self.debug_stream.log("TOOL_EXEC", {"name": tool_name, "args": tool_args})
            
            # Announce the tool here (not while streaming) so it lands in the
            # transcript after all content and before its own permission prompt.
            yield events.ToolCall(
                id=tool_call_id,
                name=tool_name,
                args=tool_args,
            )
            
            # STEP 1: Check permissions (without executing)
            try:
                args = json.loads(tool_args)
            except json.JSONDecodeError:
                # Invalid JSON - treat as error. When the stream hit the output
                # token limit, the call was cut off: echoing the partial blob
                # back only invites the same oversized retry.
                if self._last_finish_reason == "length":
                    error_msg = (
                        "Your response hit the output token limit and this tool call "
                        f"was cut off after {len(tool_args)} characters of arguments. "
                        "Retry with smaller calls: split large writes or edits into "
                        "several steps, and keep reasoning brief."
                    )
                else:
                    error_msg = f"Invalid JSON arguments: {tool_args}"
                yield self._answer_call(tool_call_id, tool_name, "error", f"Error: {error_msg}",
                                        output=error_msg)
                continue

            if tool_name == ask.NAME and ask.NAME in self.tools_map:
                # Asking needs no approval; adjacent asks are one form, and
                # each call is still answered here, in call order.
                parsed = ask.parse(tool_call_id, args)
                if isinstance(parsed, str):
                    yield self._answer_call(tool_call_id, tool_name, "error",
                                            f"Error: Invalid ask: {parsed}",
                                            output=f"Invalid ask: {parsed}")
                    continue
                if tool_call_id not in ask_results:
                    questions = ask.group(tool_calls_list, index)
                    yield events.Questions(items=questions)
                    answers = await self._wait_for_answers()
                    for question in questions:
                        answer = (answers or {}).get(question.id)
                        ask_results[question.id] = (
                            *ask.result(answer, answers is None),
                            asdict(answer) if answer is not None else None)
                outcome, output, answer = ask_results.pop(tool_call_id)
                yield self._answer_call(tool_call_id, tool_name, outcome, output, answer=answer)
                continue

            decision, rule = self._permission_gate.decide(tool_name, args)
            prompt = self._build_permission_prompt(tool_name, args)
            diff = (await self._edit_preview(args) if tool_name == "edit"
                    else await self._write_preview(args) if tool_name == "write" else "")
            asked = decision == "ask"
            # Decided by the role (auto) or asked: the user decides in the UI.
            # Asking from the request on: quitting at any point after it keeps
            # the call for ``resume``.
            self._asking = asked
            yield events.PermissionRequest(id=tool_call_id, name=tool_name, args=tool_args,
                                           prompt=prompt, auto=not asked, diff=diff, rule=rule)
            if asked:
                approved, message = await self._wait_for_user_input(prompt)
                self._asking = False
            else:
                approved, message = decision == "allow", ""

            if not approved:
                if asked:
                    result = "[TOOL DENIED] Denied by the user." + (
                        f" User message: {message}" if message else "")
                elif rule:
                    result = f'[TOOL DENIED] Blocked by user rule DENY "{rule}".'
                else:
                    result = f'[TOOL DENIED] The tool "{tool_name}" is disabled for this role.'
                logger.debug(f"Tool {tool_name} denied: {result}")
                # ``rule`` is recorded only when it denied the call (not when it asked).
                yield self._answer_call(tool_call_id, tool_name, "denied", result, diff=diff,
                                        rule="" if asked else rule, message=message)
                continue
            
            if (tool_name == "bash" and args.get("background") is True
                    and "bash" in self.tools_map):
                result = self._start_background(tool_call_id, args)
                yield events.ToolResult(id=tool_call_id, name=tool_name,
                                        outcome="completed", output=result)
                self._add_message_to_history(role="tool", content=result,
                                             tool_call_id=tool_call_id)
                continue

            # STEP 3: Execute tool

            try:
                # Execute the tool
                func = self.tools_map.get(tool_name)
                if func is None:
                    raise Exception(f"Tool '{tool_name}' not found")

                # Run the tool as a task while forwarding interim output
                # (bash streaming) as ToolOutput events, so a long command is
                # visible live. In-process and sandbox use the same callback.
                stream_queue: asyncio.Queue = asyncio.Queue()

                def _on_output(stream: str, data: str) -> None:
                    stream_queue.put_nowait((stream, data))

                # ``read`` may return an image; the limit is the harness's,
                # never the model's.
                run_args = args
                if tool_name == "read":
                    run_args = {**args, "max_image_bytes": images.max_bytes()}
                elif tool_name == "bash":
                    run_args = {**args, "timeout": self._bash_timeout(args)}

                async def _run_tool():
                    result = func.execute(on_output=_on_output, **run_args)
                    if inspect.isawaitable(result):
                        result = await result
                    return result

                task = asyncio.ensure_future(_run_tool())
                # Known to ``_abort_tool_calls`` (a stop kills it) and to
                # ``cancel_tool`` (the user kills just this call).
                running = RunningTool(tool_call_id, tool_name, args, time.monotonic(), task)
                self._running_tool = running
                self._changed()
                yield events.ToolStarted(id=tool_call_id, name=tool_name)
                while not task.done():
                    try:
                        first = await asyncio.wait_for(stream_queue.get(), timeout=0.05)
                    except asyncio.TimeoutError:
                        continue
                    for stream, data in _drain_output(first, stream_queue):
                        yield events.ToolOutput(
                            id=tool_call_id, name=tool_name, stream=stream, data=data,
                        )

                if not stream_queue.empty():
                    for stream, data in _drain_output(stream_queue.get_nowait(), stream_queue):
                        yield events.ToolOutput(
                            id=tool_call_id, name=tool_name, stream=stream, data=data,
                        )

                self._running_tool = None
                if running.cancelled:
                    # Killed by the user: whatever it returned (or raised) is
                    # replaced by a cancelled result, and the turn goes on.
                    seconds = f"{running.elapsed:.0f}s"
                    if not task.cancelled() and task.exception() is None:
                        partial = str(task.result())
                    else:
                        partial = ""
                    yield self._answer_call(
                        tool_call_id, tool_name, "cancelled",
                        elide(f"[TOOL CANCELLED] The user stopped this command after "
                              f"{seconds}. Output so far:\n{partial}".rstrip()),
                        output=f"cancelled by the user after {seconds}\n{partial}".rstrip(),
                        diff=diff, message=message)
                    continue
                result = task.result()

                image = None
                if isinstance(result, dict) and "image" in result:
                    result, image = self._take_tool_image(result["image"])
                    if image is not None:
                        tool_images.append(image)
                        tool_image_paths.append(str(args.get("path", "")))
                if not isinstance(result, str):
                    result = str(result)
                
                # STEP 4: Success
                self.debug_stream.log("TOOL_RESULT", {"call_id": tool_call_id, "result": result})

                # Bound what the model sees; the UI event keeps the full output.
                answered = self._answer_call(tool_call_id, tool_name, "completed", elide(result),
                                             output=result, diff=diff, message=message)
                answered.image = image
                yield answered

            except Exception as e:
                # STEP 4: Error
                error_msg = str(e)
                self.debug_stream.log("TOOL_ERROR", {"call_id": tool_call_id, "error": error_msg})
                yield self._answer_call(tool_call_id, tool_name, "error",
                                        f"Error: {error_msg}", output=error_msg, diff=diff,
                                        message=message)

        if tool_images:
            for n, image in enumerate(tool_images, start=1):
                image["n"] = n
            self._add_message_to_history(
                "user", f"[images returned by read: {', '.join(tool_image_paths)}]",
                images=tool_images, source="tool",
            )

    async def _edit_preview(self, args: Dict[str, Any]) -> str:
        """The unified diff an ``edit`` call would make, or "" when it would not
        apply. The file is read through the active transport (sandbox or not)
        and patched in memory; the result is for the UI, not the model."""
        from moka_code import settings
        from moka_code.harness.changes import edit_diff
        from moka_code.worker import apply_patch, edit_patch

        path, search, replace = args.get("path"), args.get("search"), args.get("replace")
        tool = self.tools_map.get("edit")
        if tool is None or not all(isinstance(v, str) for v in (path, search, replace)):
            return ""
        try:
            patch = edit_patch(path, search, replace)
            # ``read`` reports a missing file as its result text, which the
            # search block then does not match: no preview.
            before = await tool.transport.execute("read", {"path": path})
        except Exception:                   # an invalid edit, a transport failure
            return ""
        if not isinstance(before, str):
            return ""

        def _diff() -> str:
            after, message = apply_patch(before, patch)
            if not message.startswith("[OK]"):
                return ""
            return edit_diff(before, after, path, settings.config.context_diff_context)

        # Matching and diffing a big file is real work: off the event loop.
        return await asyncio.to_thread(_diff)

    async def _write_preview(self, args: Dict[str, Any]) -> str:
        """The unified diff a ``write`` call would make: the file as it is now
        (nothing when it does not exist yet) to the content written; "" when
        it is not a text file or would not change. Read through the active
        transport, as ``_edit_preview``; for the UI, not the model."""
        from moka_code import settings
        from moka_code.harness.changes import edit_diff

        path, content = args.get("path"), args.get("content")
        tool = self.tools_map.get("write")
        if tool is None or not isinstance(path, str) or not isinstance(content, str):
            return ""
        try:
            before = await tool.transport.execute("read", {"path": path})
        except Exception:                   # a transport failure
            return ""
        if before == f"File not found: {path}":
            before = ""                     # a new file: all of it added
        if not isinstance(before, str) or before == content:
            return ""
        return await asyncio.to_thread(
            edit_diff, before, content, path, settings.config.context_diff_context)

    def _take_tool_image(self, found: Dict[str, Any]) -> Tuple[str, Optional[Dict[str, Any]]]:
        """Turn an image returned by ``read`` into ``(tool result, reference)``.

        The bytes go to the image cache; the reference is ``None`` when the
        image cannot be attached, and the result then says why.
        """
        path = str(found.get("path", ""))
        if self.endpoint.accepts_images() is False:
            model = self.endpoint.selected_model or "the model"
            return f"[image: {path} — not attached: {model} can't read images]", None
        try:
            data = base64.b64decode(found.get("data") or "", validate=True)
            image = images.store(data, images.max_bytes(), name=Path(path).name)
        except (images.ImageError, ValueError) as exc:
            return f"[image: {path} — not attached: {exc}]", None
        return f"[image: {path}, {image['width']}×{image['height']} — attached]", image

    async def get_status(self) -> Dict[str, Any]:
        """
        Check server status at startup.
        
        Returns:
            Dictionary with status information
        """
        if self.endpoint is None:
            return {"online": False}
        status = {
            "online": False,
            "server_name": self.endpoint.name,
            "server_type": self.endpoint.type,
            "base_url": self.endpoint.base_url,
            "model": "unknown",
            "context_window": "unknown",
            "context_used": 0,
            "context_max": 0,
            "context_percentage": 0.0,
        }
        
        # Check connection
        status["online"] = await self.endpoint.check_connection()
        
        if status["online"]:
            status["model"] = self.endpoint.selected_model or "unknown"
            
            ctx = self.endpoint.context_window()
            if ctx:
                status["context_window"] = f"{ctx // 1024}k"
            
            # Context usage is exact only when the provider reports prompt
            # tokens; otherwise there is nothing to show.
            try:
                max_tokens = self.endpoint.context_window() or 0
                status["context_max"] = max_tokens
                context = self._last_usage.context_tokens if self._last_usage else None
                if context is not None:
                    status["context_used"] = context
                    status["context_percentage"] = (
                        context / max_tokens * 100 if max_tokens > 0 else 0
                    )
                status["context_exact"] = context is not None
                status["usage"] = self._last_usage
            except Exception as e:
                logger.warning(f"Failed to read context usage: {e}")
        
        return status

    def pending_tool_calls(self) -> List[Dict[str, Any]]:
        """The last answer's tool calls that have no result yet: a session
        saved while one waited for approval (``_abort_tool_calls``)."""
        last = next((m for m in reversed(self.history) if m.get("role") == "assistant"), None)
        if not last or not last.get("tool_calls"):
            return []
        answered = {m.get("tool_call_id") for m in self.history if m.get("role") == "tool"}
        return [tc for tc in last["tool_calls"] if tc["id"] not in answered]

    async def resume(self) -> AsyncGenerator[events.Event, None]:
        """Carry on a resumed turn: run its unanswered calls (each asks for
        approval again, as its role says), then the loop as after any tools.
        Also the turn an ended background command starts in an idle
        conversation: its note joins at the top of the loop."""
        await self.ensure_mcp()
        calls = self.pending_tool_calls()
        if not calls and not self._background_notes:
            yield events.Done()
            return
        if calls:
            try:
                async for event in self._execute_tool_calls(calls):
                    yield event
            except (asyncio.CancelledError, GeneratorExit):
                self._abort_tool_calls(calls)
                raise
        async for event in self._agent_loop():
            yield event

    async def chat(self, user_input: str,
                   attached: Optional[List[Dict[str, Any]]] = None,
                   prompt: Optional[Dict[str, Any]] = None) -> AsyncGenerator[events.Event, None]:
        """
        Main chat loop orchestrator.
        Handles: User Input -> LLM -> [Tool Calls -> Tool Execution -> LLM]* -> Final Answer

        ``attached``: image references (``harness.images``) sent with the
        user message. ``prompt``: the ``!name`` call it was expanded from
        (``prompts.Expansion.meta``), kept in history so a restored transcript
        folds it again; never sent.

        Yields: events from ``moka_code.harness.events``.
        """
        if self.sandbox_required():
            yield events.Error(
                message=(
                    f"Role '{self.role.name}' requires an active sandbox. "
                    "Select one with /sandbox <id>, or switch role."
                )
            )
            yield events.Done()
            return
        if self.endpoint is None:
            yield events.Error(message="No model selected. Pick one with /model.")
            yield events.Done()
            return

        # MCP servers are connected lazily (first turn, or after /reload) so a
        # slow or broken one never delays startup. Their tools then join the
        # tool map; a failure is a per-server notice, not a blocked turn.
        await self.ensure_mcp()

        # The user message joins history; every request is built from it.
        extra = {"images": list(attached)} if attached else {}
        if prompt:
            extra["prompt"] = prompt
        self._last_user_message_id = self._add_message_to_history("user", user_input, **extra)
        
        # Emit user message start with its ID
        yield events.Start(message_id=self._last_user_message_id, role="user")

        async for event in self._agent_loop():
            yield event

    def steer(self, text: str, key: Any, attached: Optional[List[Dict[str, Any]]] = None,
              prompt: Optional[Dict[str, Any]] = None) -> None:
        """Have ``text`` join the running turn before its next request (once
        the running tools are done), as a user message: ``events.Steered``
        with ``key`` says when. A turn that ends first drops it; the caller
        then sends it as the next turn."""
        self._steers.append((text, key, list(attached or []), prompt))

    def unsteer(self, key: Any) -> None:
        """Drop a steered message that has not joined yet (unqueued)."""
        self._steers = [steer for steer in self._steers if steer[1] is not key]

    async def _agent_loop(self) -> AsyncGenerator[events.Event, None]:
        """LLM -> [Tool Calls -> Tool Execution -> LLM]* -> Final Answer, from
        the history as it is (``chat`` has added the user message)."""
        try:
            async for event in self._agent_steps():
                yield event
        finally:
            self._steers.clear()        # not taken: the caller sends them next

    async def _agent_steps(self) -> AsyncGenerator[events.Event, None]:
        from moka_code import settings

        # Agent Loop (Handle Multi-step Tool Calls)
        while True:
            # Steered messages join here, between two requests.
            while self._steers:
                text, key, attached, prompt = self._steers.pop(0)
                extra = {"images": attached} if attached else {}
                if prompt:
                    extra["prompt"] = prompt
                message_id = self._add_message_to_history("user", text, **extra)
                yield events.Steered(key=key, message_id=message_id)
            # So do the notes of background commands that ended meanwhile.
            for note in self._take_background_notes():
                yield note
            # A running turn that has filled the window pauses here, between two
            # requests, to compact; it then carries on from the summary.
            async for notice in self._auto_compact(settings.config.context_compact_stop_at,
                                                settings.config.context_compact_stop_at_tokens, running=True):
                yield notice
            if self._auto_compact_failed:
                self.state = AgentState.IDLE
                yield events.Error(message="Stopped: the context is full and cannot be compacted. "
                                           "Try /compact, /clear or a larger context.")
                yield events.Done()
                return
            try:
                # Generate assistant message ID upfront so UI can track it
                assistant_msg_id = str(uuid.uuid4())
                yield events.Start(message_id=assistant_msg_id, role="assistant")
                
                messages = self._request_messages()

                # Log request about to be sent
                logger.debug(f"Calling LLM with {len(messages)} messages in context")
                
                # Log last few messages for debugging
                last_msgs = messages[-3:] if len(messages) > 3 else messages
                for i, msg in enumerate(last_msgs, start=max(1, len(messages)-2)):
                    role = msg.get("role", "?")
                    content_len = len(str(msg.get("content", "")))
                    tool_calls_count = len(msg.get("tool_calls", []))
                    logger.debug(f"  Message {i}: role={role}, content_len={content_len}, tool_calls={tool_calls_count}")
                    
                    # If this is an assistant message with tool calls, log the IDs
                    if role == "assistant" and msg.get("tool_calls"):
                        for tc in msg.get("tool_calls", []):
                            logger.debug(f"    Tool call ID: {tc.get('id', 'MISSING')}, name: {tc.get('function', {}).get('name', '?')}")
                    
                    # If this is a tool result message, log first 200 chars to check format
                    if role == "tool":
                        content = str(msg.get("content", ""))
                        logger.debug(f"    Tool result preview: {content[:200]}")
                        tool_call_id = msg.get('tool_call_id', 'MISSING!')
                        logger.debug(f"    Tool call ID: {tool_call_id}")
                        if tool_call_id == "MISSING!":
                            logger.error("Tool message is missing tool_call_id - this will cause API errors!")
                
                # Stream LLM response
                async for chunk in self._stream_llm_response(messages):
                    yield chunk
                
                # Collect results from instance variables
                full_content = self._last_full_content
                full_reasoning = self._last_full_reasoning
                tool_calls_list = self._last_tool_calls
                
                logger.debug(f"LLM response complete. Content length: {len(full_content) if full_content else 0}, Reasoning length: {len(full_reasoning) if full_reasoning else 0}, Tool calls: {len(tool_calls_list) if tool_calls_list else 0}")
                
                # Reasoning is stored as produced, with where it came from
                # (``origin``); what is sent back is decided in one place.
                msg = {
                    "id": assistant_msg_id,
                    "role": "assistant",
                    "content": full_content if full_content else None,
                }
                # The tool results that follow reference these calls by id; the
                # model must see its own calls or it acts on orphaned results.
                if tool_calls_list:
                    msg["tool_calls"] = tool_calls_list
                if full_reasoning:
                    msg["reasoning"] = full_reasoning
                    msg["thought_seconds"] = self._last_thought_seconds
                if self._last_reasoning_native:
                    msg["reasoning_native"] = self._last_reasoning_native
                msg["origin"] = {"type": self.endpoint.type,
                                 "model": self.endpoint.selected_model}
                self.history.append(msg)
                self._changed()
                # The server's count already holds this reply.
                if getattr(self, "_usage_at", None) == len(self.history) - 1:
                    self._usage_at = len(self.history)

                # If no tools, we're done
                if not tool_calls_list:
                    if self._background_notes:
                        continue        # a background command ended meanwhile
                    logger.debug("No tool calls - generation complete")
                    break
                    
                # Execute tools and yield feedback
                logger.debug(f"Executing {len(tool_calls_list)} tool call(s)")
                try:
                    async for feedback in self._execute_tool_calls(tool_calls_list):
                        yield feedback
                except (asyncio.CancelledError, GeneratorExit):
                    # Stopped mid-turn (/stop): kill the running tool and
                    # answer every call so history stays a valid request.
                    self._abort_tool_calls(tool_calls_list)
                    raise
                
                logger.debug("Tool execution complete - continuing loop")

            except Exception as e:
                logger.error("Generation failed: %s", e, exc_info=True)
                self.state = AgentState.IDLE
                yield events.Error(message=self._error_text(e))
                return
            
        self.state = AgentState.IDLE

        # The turn is done: compact if it ended over the soft limit, before the next.
        async for notice in self._auto_compact(settings.config.context_compact_at,
                                            settings.config.context_compact_at_tokens, running=False):
            yield notice

        yield events.Done()

_harness = None


def _build_transport(spec, workspace: str) -> Optional[ToolTransport]:
    """Build a ``SandboxTransport`` for ``spec`` (None/disabled → None).

    The sandbox import is lazy so bare mode never touches podman/docker code.
    """
    if spec is None or not spec.enabled:
        return None
    from moka_code.sandbox import SandboxTransport

    return SandboxTransport.from_spec(spec, workspace)


def current_workspace() -> str:
    """The running harness's workspace (the working directory before one exists)."""
    return _harness.workspace if _harness is not None else os.getcwd()


def get_harness(config_path: str | None = None) -> Harness:
    global _harness
    if _harness is None:
        workspace = config_path or os.getcwd()
        from moka_code import projects

        project = projects.load_project(workspace)
        _harness = build_harness(workspace, projects.active_spec(project),
                                 getattr(project, "active", None))
    return _harness


def build_harness(workspace: str, spec, sandbox_name: Optional[str],
                  history: Optional[List[Dict[str, Any]]] = None, **kwargs) -> Harness:
    """A harness running its tools in sandbox ``spec`` (None: on the host),
    continuing ``history`` if given; ``kwargs`` go to ``Harness``. A
    conversation that starts in a sandbox is told so (the notice otherwise
    only appears when the sandbox changes)."""
    harness = Harness(workspace, transport=_build_transport(spec, workspace), **kwargs)
    if history is not None:
        harness.load_history(history)
    harness._sandbox_runtime = getattr(spec, "runtime", "none")
    harness.track_sandbox(sandbox_name)
    harness.sandbox_problem = _sandbox_problem(spec, sandbox_name)
    if getattr(spec, "enabled", False):
        harness._record_sandbox_change(spec.runtime, getattr(spec, "instructions", "") or "")
    return harness


def _sandbox_problem(spec, sandbox_id: str | None = None) -> str | None:
    """Why the active sandbox is not ready (``problem → fix``), else ``None``."""
    if spec is None or not spec.enabled:
        return None
    from moka_code.sandbox import image_present, runtime_available

    if not runtime_available(spec):
        return f"sandbox runtime '{spec.runtime}' not found on PATH → install it, or /sandbox edit"
    if not image_present(spec):
        return (f"sandbox image '{spec.image or spec.runtime}' not found "
                f"→ /sandbox build {sandbox_id or '<id>'}")
    return None
