"""One event protocol for harness-to-UI communication.

The harness yields a stream of these events; the UI renders them. There is a
single union — no parallel chunk/status types.
"""

from dataclasses import dataclass, field
from typing import Any, Optional, Union


@dataclass
class Start:
    """A new message begins. ``role`` is ``"user"`` or ``"assistant"``."""
    message_id: str
    role: str


@dataclass
class Steered:
    """A user message steered into the running turn (``Harness.steer``)
    joined it as ``message_id``; ``key`` is what the caller passed."""
    key: Any
    message_id: str


@dataclass
class Token:
    """Assistant response content."""
    text: str


@dataclass
class Reasoning:
    """Model reasoning content (e.g. DeepSeek R1 chain-of-thought).
    ``seconds``: how long the model thought, when known (a replayed turn;
    live, the transcript keeps its own clock)."""
    text: str
    seconds: Optional[float] = None


@dataclass
class ToolCallDraft:
    """A tool call whose JSON arguments are still streaming.

    Emitted live as argument deltas arrive so the UI can show progress before
    the call is complete. ``id``/``name``/``args`` may be partial; ``args`` is
    the cumulative JSON string so far. The complete call is announced later by
    :class:`ToolCall` at execution time.
    """
    id: str
    name: str
    args: str


@dataclass
class ToolCall:
    """A completed tool call, announced as it is executed.

    ``args`` is the full JSON argument string.
    """
    id: str
    name: str
    args: str


@dataclass
class PermissionRequest:
    """A tool call awaiting a permission decision.

    ``auto`` is True when a configured policy made the decision without asking
    the user; False when the user must approve or deny. ``diff`` is the unified
    diff an ``edit`` would make, read before the decision ("" when unknown);
    it is for the UI only, never sent to the model. ``rule``: the
    ``[bash.rules]`` pattern that made the decision ("" when the role's value did).
    """
    id: str
    name: str
    args: str
    prompt: str
    auto: bool = False
    diff: str = ""
    rule: str = ""


@dataclass
class ToolResult:
    """Final outcome of a tool call.

    ``outcome`` is one of ``"completed"``, ``"denied"``, ``"cancelled"`` (the
    user killed it, ``Harness.cancel_tool``, or dismissed an ``ask``),
    ``"stopped"`` (the turn was stopped first; replayed only), ``"error"`` or
    ``"unknown"`` (a session saved before outcomes were stored; replayed only).
    ``answer``: an ``ask`` call's answer, when the user gave one. ``rule``: the
    deny rule that blocked the call; ``message``: what the user wrote when
    allowing or denying it. ``image``: the image the call gave the model (a
    ``read`` of an image file), as referenced in history (``images``); live
    only.
    """
    id: str
    name: str
    outcome: str
    output: str = ""
    answer: Optional["Answer"] = None
    rule: str = ""
    message: str = ""
    image: Optional[dict] = None


@dataclass
class Question:
    """One ``ask`` call: a question, the answers offered (the user may also
    type their own) and a short tab ``label``."""
    id: str
    question: str
    options: list = field(default_factory=list)
    multiple: bool = False
    label: str = ""


@dataclass
class Questions:
    """Adjacent ``ask`` calls, shown together; the harness waits for
    ``Harness.answer_questions``."""
    items: list


@dataclass
class Answer:
    """The user's answer to one question: the options picked and/or own text."""
    choices: list = field(default_factory=list)
    text: str = ""


@dataclass
class ToolStarted:
    """A tool call began executing (``Harness.running_tools`` lists it now)."""
    id: str
    name: str


@dataclass
class ToolOutput:
    """Interim output from a running tool (e.g. bash stdout/stderr).

    ``stream`` is ``"stdout"`` or ``"stderr"``; ``data`` is a chunk as it
    arrived.  The UI routes these to the activity surface so long commands are
    visible live.
    """
    id: str
    name: str
    stream: str
    data: str


@dataclass
class Usage:
    """Live generation usage metrics."""
    tokens: int
    tokens_per_second: float
    ttft_ms: Optional[float] = None
    duration_ms: Optional[float] = None
    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None
    total_tokens: Optional[int] = None
    reasoning_tokens: Optional[int] = None


@dataclass
class Error:
    """A harness-level failure to report to the user."""
    message: str


@dataclass
class Notice:
    """Something the harness did on its own (auto-compaction). ``level`` is
    ``"info"`` or ``"error"``."""
    message: str
    level: str = "info"


@dataclass
class CompactionStarted:
    """The summary request for a compaction is sent."""


@dataclass
class CompactionText:
    """A piece of the compaction summary, as it streams."""
    text: str


@dataclass
class Compacted:
    """The history was compacted; ``marker_id`` is the summary entry's id
    (``compaction.compaction_view`` describes it). ``tokens``: the context's
    estimated size after it (no reply has counted it yet)."""
    marker_id: str
    tokens: Optional[int] = None


@dataclass
class CompactionFailed:
    """A compaction did not happen; nothing in the history changed."""
    message: str


@dataclass
class BackgroundDone:
    """A background bash command ended; its note joined the turn as
    ``message_id``. ``label`` is a one-line summary for the transcript."""
    message_id: str
    label: str


@dataclass
class BackgroundEnded:
    """A background bash command (the call ``id``, ``job`` ``bg1``…) ended,
    sent at once, outside any turn (its note joins the conversation later,
    as ``BackgroundDone``). ``outcome``: ``"done"`` (exited, ``code``),
    ``"failed"`` (a timeout or a tool error) or ``"killed"``; ``how`` says
    it in words, ``seconds`` how long it ran. While it runs its output comes
    as ``ToolOutput`` events with its call's ``id``."""
    id: str
    job: str
    outcome: str
    how: str
    seconds: float
    code: Optional[int] = None


@dataclass
class UserMessage:
    """A user message, in a replayed conversation (``moka replay``, never
    yielded by the harness: live, the driver sent it). ``images``: each
    ``{"n", "name", "mime", "data"}``, ``data`` the base64 the file kept
    (``None`` when it kept none)."""
    message_id: str
    text: str
    images: list = field(default_factory=list)


@dataclass
class ContextEstimate:
    """The context a replayed conversation's next request takes, estimated
    (``moka replay``, last): ``compaction.estimate_tokens`` from the last
    compaction on. A file keeps no usage; the system prompt and the tools'
    schemas are not counted."""
    tokens: int


@dataclass
class Done:
    """The generation stream has finished."""


@dataclass
class Ready:
    """``moka serve`` / ``moka prompt`` start (never yielded by the harness):
    what the conversation runs with, and its loaded ``history`` (``[]``
    when it starts empty). ``sandbox`` is None on the host."""
    protocol: int
    moka: str
    server: str
    model: str
    effort: Optional[str]
    role: str
    sandbox: Optional[str]
    tools: list
    history: list


@dataclass
class TurnEnded:
    """A turn ended (``moka serve`` / ``moka prompt``, never yielded by the
    harness): ``outcome`` is ``"done"``, ``"failed"`` or ``"stopped"``. Sent
    on every path, unlike ``Done`` (a failed turn ends with ``Error``)."""
    outcome: str


Event = Union[
    Start, Steered, BackgroundDone, BackgroundEnded, Token, Reasoning, ToolCallDraft, ToolCall, PermissionRequest,
    Questions, ToolStarted, ToolOutput, ToolResult, Usage, Error, Notice,
    CompactionStarted, CompactionText, Compacted, CompactionFailed, Done, Ready, TurnEnded,
    UserMessage, ContextEstimate,
]


#: Version of the JSON form of events (``to_json``). Raise it when a field is
#: renamed or removed, or its meaning changes; a new event or field keeps it.
SCHEMA_VERSION = 1


def to_json(event: Event) -> dict:
    """One event as a JSON object: ``{"v": SCHEMA_VERSION, "type": "<class
    name>", <its fields>}``. A value JSON cannot hold (a steer key) is left to
    the caller's ``default=``."""
    from dataclasses import asdict

    return {"v": SCHEMA_VERSION, "type": type(event).__name__, **asdict(event)}
