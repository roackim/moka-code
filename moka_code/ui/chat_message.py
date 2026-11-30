"""Chat message representation with formatting and action support."""

import difflib
import json
import re
import time
from typing import Any, Optional
from moka_code import settings
from moka_code.harness import images
from moka_code.ui.tui.colors import theme, RGB, resolve_color
from moka_code.ui.tui.components import TextComponent
from moka_code.ui.tui.components.markdown import MarkdownComponent
from moka_code.ui.tui.components.message_view import MessageView
from moka_code.ui.tui.layout_utils import display_width, strip_ansi, wrap_text
from moka_code.ui.tui.msg_types import MsgType, MsgAction
from moka_code.ui.tui import msg_types


# Salvages complete ``"key": "value"`` string fields from a partial JSON args
# string, so a draft line can show e.g. the path before the call finishes.
_PARTIAL_STR_RE = re.compile(r'"([A-Za-z_][A-Za-z0-9_]*)"\s*:\s*"((?:[^"\\]|\\.)*)"')

# Cap on how much of a (possibly still-streaming) args string is scanned for
# leading fields. A large streamed ``content`` value must not make every draft
# render re-scan the whole buffer.
_PARTIAL_PARSE_LIMIT = 4096


def _parse_tool_args(raw: Optional[str], *, full: bool = True) -> dict:
    """Best-effort parse of a (possibly partial) JSON tool-args string.

    When ``full`` is False (a still-streaming draft) only the leading fields are
    salvaged, bounded by ``_PARTIAL_PARSE_LIMIT``. This avoids a full
    ``json.loads`` of a partial buffer: a ``"}"`` inside streamed content would
    otherwise trigger an O(n) scan on every delta (O(n²) over the stream).
    """
    if not raw:
        return {}
    if full:
        stripped = raw.rstrip()
        if stripped.startswith("{") and stripped.endswith('"}'):
            try:
                data = json.loads(stripped)
                if isinstance(data, dict):
                    return data
            except (ValueError, TypeError):
                pass
    salvaged: dict = {}
    for key, value in _PARTIAL_STR_RE.findall(raw[:_PARTIAL_PARSE_LIMIT]):
        try:
            salvaged[key] = json.loads(f'"{value}"')
        except ValueError:
            salvaged[key] = value
    return salvaged


# Focused view: lines of a write head / edit diff before "… N more lines".
_BODY_LINES = 20
# Toggled output (``o``): head and tail kept around the elided middle.
_OUTPUT_HEAD, _OUTPUT_TAIL = 20, 10
# Live output lines shown under a running command.
_LIVE_TAIL = 5
# A running tool shows its elapsed time only once it is not instant.
_RUNNING_AFTER = 1.0
# The pre-request phase is labelled "preparing" only when it is slow.
_PREPARING_AFTER = 0.5

_EXIT_RE = re.compile(r"^\[exit:(-?\d+)\]$")


def _count_lines(text: str) -> int:
    return len(text.splitlines())


def _edit_counts(search: str, replace: str) -> tuple[int, int]:
    """Return ``(added, removed)`` line counts for a search→replace edit."""
    old = search.splitlines()
    new = replace.splitlines()
    added = removed = 0
    matcher = difflib.SequenceMatcher(None, old, new)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag in ("replace", "delete"):
            removed += i2 - i1
        if tag in ("replace", "insert"):
            added += j2 - j1
    return added, removed


def _short_value(value: Any, limit: int = 60) -> str:
    text = value if isinstance(value, str) else json.dumps(value)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _lines_word(count: int) -> str:
    return "line" if count == 1 else "lines"


def _line_metric(*, count: Optional[int] = None, added: int = 0, removed: int = 0) -> str:
    """Colored line count; a sign means the file changed, a plain count not.

    ``count`` renders ``240 lines`` (read); ``added``/``removed`` render
    ``+2 lines −1 line`` with only the nonzero sides, each side fully colored
    and with its own unit.
    """
    if count is not None:
        return f"{theme.MUTED}{count} {_lines_word(count)}{theme.reset()}"
    parts = []
    if added:
        parts.append(f"{theme.SUCCESS}+{added} {_lines_word(added)}{theme.reset()}")
    if removed:
        parts.append(f"{theme.ERROR}−{removed} {_lines_word(removed)}{theme.reset()}")
    return " ".join(parts)


def _bash_exit_code(output: Optional[str]) -> Optional[int]:
    """Exit code from the worker's trailing ``[exit:N]`` line, if any."""
    if not output:
        return None
    lines = output.rstrip().splitlines()
    match = _EXIT_RE.match(lines[-1].strip()) if lines else None
    return int(match.group(1)) if match else None


# A ``read`` result for an image (``Harness._take_tool_image``).
_READ_IMAGE_RE = re.compile(r"\[image: .*?(?:, (\d+×\d+) — attached| — not attached: .*)\]$", re.S)


def _tool_target_metric(name: str, args: dict, *, raw: Optional[str],
                        output: Optional[str], drafting: bool) -> tuple[str, str]:
    """``(target, metric)`` for a tool line header.

    ``output`` is the completed output (``read`` reports the lines returned).
    While drafting, a ``write`` body is still streaming and never salvaged, so
    its escaped newlines are counted so the line grows live.
    """
    if name == "read":
        target = str(args.get("path") or "")
        offset, limit = args.get("offset"), args.get("limit")
        if target and isinstance(limit, int):
            first = (offset if isinstance(offset, int) else 0) + 1
            target += f":{first}-{first + limit - 1}"
        elif target and isinstance(offset, int) and offset:
            target += f":{offset + 1}-"
        image = _READ_IMAGE_RE.match(output or "")
        if image:
            return target, f"image {image.group(1)}" if image.group(1) else "image not attached"
        metric = _line_metric(count=_count_lines(output)) if output is not None else ""
        return target, metric
    if name == "write":
        target = str(args.get("path") or "")
        content = args.get("content")
        if isinstance(content, str):
            added = _count_lines(content)
        elif drafting and raw:
            # Count escaped newlines without requiring the path to be
            # salvageable first: models may stream ``content`` before
            # ``path``, and a partial content value is never salvaged.
            added = raw.count(r"\n")
        else:
            added = 0
        return target, _line_metric(added=added)
    if name == "edit":
        target = str(args.get("path") or "")
        search, replace = args.get("search"), args.get("replace")
        if isinstance(search, str) and isinstance(replace, str):
            added, removed = _edit_counts(search, replace)
            return target, _line_metric(added=added, removed=removed)
        return target, ""
    if name == "bash":
        command = args.get("command")
        if isinstance(command, str) and command.strip():
            return command.strip().splitlines()[0], ""
        return "", ""
    if len(args) == 1:
        return _short_value(next(iter(args.values()))), ""
    return "", ""


def _tool_summary(name: str, args: dict, output: Optional[str]) -> str:
    """Plain ``target metric`` summary of a completed tool call."""
    target, metric = _tool_target_metric(name, args, raw=None, output=output, drafting=False)
    return " ".join(part for part in (target, strip_ansi(metric)) if part)


# ``@path`` mentions: ``@'quoted path'``, ``@"quoted path"`` or ``@plain\ path``
# (trailing punctuation is not part of a plain path).
MENTION_RE = re.compile(r"""(?<!\S)@(?:'([^']+)'|"([^"]+)"|((?:\\ |\S)+?)(?=[.,;:!?)]*(?:\s|$)))""")
_PASTE_MARKER_RE = re.compile(r"\[Pasted \d+ lines?\]")
_REFERENCE_RE = re.compile(
    f"{images.MARKER_RE.pattern}|{_PASTE_MARKER_RE.pattern}|{MENTION_RE.pattern}")


def unmention(text: str) -> str:
    """*text* with each ``@path`` mention made a plain path. ``@`` is input
    syntax (the file picker); the model and commands see the path."""
    return MENTION_RE.sub(lambda m: m.group(0)[1:], text)


def reference_spans(line: str) -> list[tuple[int, int, Any]]:
    """``[image #N]`` markers and ``@path`` mentions in *line*, drawn in the focus
    color (input field and user messages)."""
    return [(m.start(), m.end(), theme.FOCUSED) for m in _REFERENCE_RE.finditer(line)]


def wrapped_spans(logical: list, formatted: str) -> dict:
    """Spans per wrapped row of ``formatted``, from spans over its unwrapped
    lines: ``logical`` pairs each line with ``(start, end, color)`` spans. A
    row starts where it is found in its line (wrapping only cuts at spaces).
    A line may itself hold newlines (a multi-line answer): its blank rows
    are skipped, not taken as its end."""
    spans_of: dict = {}
    rows = iter(formatted.split("\n"))
    for text, spans in logical:
        pos = 0
        while text[pos:].strip():           # trailing blanks have no row
            row = next(rows, None)
            if row is None:
                return spans_of
            if not row:
                continue                    # a blank line inside this one
            start = text.find(row, pos)
            if start < 0:
                break
            end = start + len(row)
            spans_of[row] = [(max(s, start) - start, min(e, end) - start, color)
                             for s, e, color in spans if s < end and e > start]
            pos = end
            while pos < len(text) and text[pos] == " ":
                pos += 1
    return spans_of


def thought_worth_showing(reasoning: str) -> bool:
    """Whether reasoning earns its own transcript line (``ui.thought_min_tokens``).

    Tokens are estimated at ~4 characters each. Shorter reasoning is still kept
    in history and exports; it just gets no line.
    """
    text = reasoning.strip()
    if not text:
        return False
    return len(text) / 4 >= settings.config.ui_thought_min_tokens


def _clip(text: str, width: int, *, keep_end: bool = False) -> str:
    """Fit plain ``text`` in ``width`` columns with an ellipsis.

    ``keep_end`` keeps the tail (paths: the file name matters most).
    """
    text = text.replace("\t", "    ")
    if width <= 0:
        return ""
    if display_width(text) <= width:
        return text
    if width == 1:
        return "…"
    if keep_end:
        tail = text
        while tail and display_width(tail) > width - 1:
            tail = tail[1:]
        return "…" + tail
    head = text
    while head and display_width(head) > width - 1:
        head = head[:-1]
    return head + "…"


def _hard_wrap(text: str, width: int) -> list[str]:
    """Split plain ``text`` into chunks of at most ``width`` columns."""
    text = text.replace("\t", "    ")
    if width <= 0 or not text:
        return [text]
    chunks, current, used = [], "", 0
    for char in text:
        char_width = display_width(char)
        if current and used + char_width > width:
            chunks.append(current)
            current, used = "", 0
        current += char
        used += char_width
    chunks.append(current)
    return chunks


_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def _diff_body(diff: str) -> list[tuple]:
    """Body lines of a unified diff: ``42 + text`` with the file's line number
    (the old one for a removed line), ``…`` between hunks, capped."""
    parsed: list = []
    old = new = None                    # None before the first hunk (file headers)
    for line in diff.splitlines():
        hunk = _HUNK_RE.match(line)
        if hunk:
            if parsed:
                parsed.append((theme.MUTED, "", "…"))
            old, new = int(hunk.group(1)), int(hunk.group(2))
        elif old is None or line.startswith("\\"):   # "\ No newline at end of file"
            continue
        elif line.startswith("-"):
            parsed.append((theme.ERROR, old, "- ", line[1:]))
            old += 1
        elif line.startswith("+"):
            parsed.append((theme.SUCCESS, new, "+ ", line[1:]))
            new += 1
        else:
            parsed.append((theme.MUTED, new, "  ", line[1:]))
            old += 1
            new += 1
    numbers = [entry[1] for entry in parsed if len(entry) == 4]
    width = len(str(max(numbers))) if numbers else 1
    body = [entry if len(entry) == 3 else (entry[0], f"{entry[1]:>{width}} {entry[2]}", entry[3])
            for entry in parsed]
    limit = _BODY_LINES * 2
    if len(body) > limit:
        more = len(body) - limit
        body = body[:limit] + [(theme.MUTED, "", f"… {more} more {_lines_word(more)}")]
    return body


def _tool_body(name: str, args: dict, diff: Optional[str] = None) -> list[tuple]:
    """Readable expanded-view body: edit diff, write head, full bash command.

    Lines are ``(color, prefix, text)`` triples so the caller clips the plain
    text to the width before coloring. An edit shows ``diff`` (the file's own
    lines around the change) when the harness read it, else search → replace.
    """
    body: list = []
    if name == "edit" and diff:
        return _diff_body(diff)
    if name == "edit":
        search, replace = args.get("search"), args.get("replace")
        if isinstance(search, str) and isinstance(replace, str):
            old, new = search.splitlines(), replace.splitlines()
            matcher = difflib.SequenceMatcher(None, old, new)
            for tag, i1, i2, j1, j2 in matcher.get_opcodes():
                if tag == "equal":
                    body += [(theme.MUTED, "  ", line) for line in old[i1:i2]]
                    continue
                if tag in ("replace", "delete"):
                    body += [(theme.ERROR, "- ", line) for line in old[i1:i2]]
                if tag in ("replace", "insert"):
                    body += [(theme.SUCCESS, "+ ", line) for line in new[j1:j2]]
            limit = _BODY_LINES * 2
            if len(body) > limit:
                more = len(body) - limit
                body = body[:limit] + [(theme.MUTED, "", f"… {more} more {_lines_word(more)}")]
        return body
    if name == "write":
        content = args.get("content")
        if isinstance(content, str):
            lines = content.splitlines()
            body = [(theme.SUCCESS, "+ ", line) for line in lines[:_BODY_LINES]]
            more = len(lines) - _BODY_LINES
            if more > 0:
                body.append((theme.MUTED, "", f"… +{more} more {_lines_word(more)}"))
        return body
    if name == "bash":
        command = args.get("command")
        if isinstance(command, str):
            for i, line in enumerate(command.strip().splitlines()):
                body.append((theme.MUTED, "" if i == 0 else "  ", line))
        return body
    if name == "read":
        return body
    for key, value in args.items():
        body.append((theme.MUTED, f"{key}: ", _short_value(value, limit=200)))
    return body


def tool_command_text(message) -> str:
    """The raw command/invocation a tool message represents (for copying)."""
    name = getattr(message, "tool_name", None) or "tool"
    args = _parse_tool_args(getattr(message, "tool_args", None) or "", full=True)
    if name == "bash":
        command = args.get("command")
        return command if isinstance(command, str) else ""
    path = args.get("path")
    if isinstance(path, str) and path:
        return f"{name} {path}"
    if args:
        try:
            return f"{name} {json.dumps(args, ensure_ascii=False)}"
        except (TypeError, ValueError):
            pass
    return name


def tool_output_text(message) -> str:
    """Raw tool output without bash's ``[stdout]``/``[stderr]``/``[exit:N]``
    transport markers."""
    output = getattr(message, "tool_output", None) or ""
    if getattr(message, "tool_name", None) != "bash":
        return output
    lines = [line for line in output.splitlines()
             if line.strip() not in ("[stdout]", "[stderr]")
             and not _EXIT_RE.match(line.strip())]
    return "\n".join(lines)


def tool_terminal_text(message) -> str:
    """Command plus output, formatted like a terminal transcript for ``c``."""
    command = tool_command_text(message)
    output = tool_output_text(message)
    shown = command
    if getattr(message, "tool_name", None) == "bash" and command:
        shown = f"bash {command}"
    return "\n".join(part for part in (shown, output) if part)


def _output_lines(name: str, output: str) -> list[str]:
    """Toggled output, capped head…tail (bash stream markers dropped)."""
    lines = output.splitlines()
    if name == "bash":
        lines = [line for line in lines
                 if line.strip() != "[stdout]" and not _EXIT_RE.match(line.strip())]
    if len(lines) > _OUTPUT_HEAD + _OUTPUT_TAIL + 1:
        hidden = len(lines) - _OUTPUT_HEAD - _OUTPUT_TAIL
        lines = (lines[:_OUTPUT_HEAD]
                 + [f"… {hidden} more {_lines_word(hidden)} …"]
                 + lines[-_OUTPUT_TAIL:])
    return lines


class Message:
    """Represents a message in the chat history with formatting support."""
    
    def __init__(self,
                 text: str,
                 msg_type: MsgType = None,
                 max_width: int = 80,
                 left_pad: int = settings.config.ui_msg_h_padding,
                 right_pad: int = settings.config.ui_msg_h_padding,
                 title: str = None,
                 frame_color: RGB = None,
                 content_color: RGB = None,
                 left_margin: int = 0,
                 right_margin: int = 0,
                 harness_message_ids: list = None,
                 render_markdown: bool = False,
):
        """Initialize a message.

        Args:
            text: The raw message text
            msg_type: The type of message (determines default formatting)
            max_width: Maximum width for line wrapping
            left_pad: Number of spaces to pad the left side
            right_pad: Number of spaces to pad the right side
            title: Optional override for the message box title
            frame_color: Optional override for the box frame color
            content_color: Optional override for the content text color
            left_margin: Number of spaces to pad the left side of the box
            right_margin: Number of spaces to pad the right side of the box
            harness_message_ids: List of harness message IDs this UI message references
            render_markdown: If True, use MarkdownComponent instead of TextComponent
        """
        
        self.type = msg_type or MsgType()
        
        # Track which harness messages this UI message represents
        self.harness_message_ids = harness_message_ids or []
        
        # Resolve defaults from msg_type if not provided
        if title is None:
            title = self.type.title
        
        if frame_color is None:
            color_name = self.type.frame_color
            frame_color = getattr(theme, color_name, theme.DEFAULT)
            
        if content_color is None and self.type.content_color:
            color_name = self.type.content_color
            content_color = getattr(theme, color_name, None)
        
        self.base_text = text
        # Number of characters of ``base_text`` currently rendered. While
        # streaming, ``base_text`` is the full arrived text and this prefix is
        # what the component shows; non-streamed messages keep them in sync.
        self._reveal_len = len(text)
        self.max_width = max_width
        self.layout_revision = 0
        self.left_pad = left_pad
        self.right_pad = right_pad
        self.title = title
        self.frame_color = frame_color
        self.left_margin = left_margin
        self.right_margin = right_margin
        self.render_markdown = render_markdown

        if render_markdown:
            self.formatted_text = ""  # Not used for markdown messages
            # Padding is owned by the Box (thread mode), not the content.
            self.component = MarkdownComponent(text, fg=content_color, left_pad=0)
        else:
            self.formatted_text = self._format_line_wrap()
            self.component = TextComponent(self.formatted_text, fg=content_color)

        self.finalized = False  # Whether this message is finalized
        # Messages do not render actions inline; the app surfaces the selected
        # message's actions in the bottom mode line instead.
        self.inline_actions = False
        
        # Collapsed state: when True, render a single summary line instead of
        # the full content (used for thinking messages that fold by default).
        self.collapsed = False
        # Whether this message type folds by default and expands on focus.
        self.collapsible = isinstance(msg_type, (msg_types.ThinkingMsg, msg_types.CompactionMsg))
        # The folded line of a compaction (``compaction.compaction_view``).
        self.fold_label: Optional[str] = None
        # A user message sent from a ``!name`` call (``prompts.Expansion``):
        # folded, it shows the call, a rule and the user's own text.
        self.prompt = None
        self.prompt_folded = False
        self._prompt_rules: tuple[str, ...] = ()
        # Lines shown under a user message's text (its attached images).
        self.attachment_lines: list[str] = []
        # Live wait-phase label for a collapsible status message (e.g.
        # "processing", "thinking"); rendered collapsed while in flight.
        self.status_phase: Optional[str] = None
        self._phase_started_at: Optional[float] = None
        self.phase_seconds: Optional[float] = None
        
        # Tool-specific metadata
        self.tool_name: Optional[str] = None
        self.tool_args: Optional[str] = None
        self.tool_output: Optional[str] = None
        # Unified diff of an edit, read by the harness before the decision.
        self.tool_diff: Optional[str] = None
        # The [bash.rules] pattern that asked for or denied the call, and what
        # the user wrote when allowing or denying it.
        self.tool_rule: str = ""
        self.tool_message: str = ""
        # "drafting" | "running" | "completed" | "error" | "denied" | "cancelled"
        self.tool_status: Optional[str] = None
        self.show_output: bool = False  # Toggle for output visibility ('o')
        # Last few lines of live output while a command runs.
        self.live_output: list[str] = []
        self._run_started_at: Optional[float] = None
        # Last rendered live label (elapsed seconds); ``tick`` redraws on change.
        self._live_label: Optional[str] = None

        # Split answers (``ChatHistoryPanel.split_answer``): the shared group,
        # this segment's kind ("text"/"code"/"table") and what ``c`` copies.
        self.group = None
        self.segment_kind: Optional[str] = None
        self.copy_text: Optional[str] = None

        # Steering / queue state
        self.is_queued: bool = False   # UserMsg waiting while generation is active
        self.steering: bool = False    # queued, and steered into the running turn
        # Columns kept free on the right for the queue tag (``set_queued``).
        self.tag_reserve: int = 0
        
        # Action click flash feedback (set by ChatHistoryPanel, read by Box)
        self._flash_action_key: Optional[str] = None
        
        # Thread mode: borderless chat-thread rendering with a role gutter.
        # The gutter symbol and color come from the message type.
        thread_gutter = getattr(self.type, "gutter", "▸")
        thread_gutter_color = getattr(self.type, "gutter_color", None)
        if thread_gutter_color is None:
            thread_gutter_color = frame_color
        elif isinstance(thread_gutter_color, str):
            thread_gutter_color = getattr(theme, thread_gutter_color, frame_color)

        self.box = MessageView(
            self.component,
            parent_msg=self,
            compact=isinstance(msg_type, msg_types.ToolCallMsg),  # one line until expanded
            gutter=thread_gutter,
            gutter_color=thread_gutter_color,
            content_pad_left=left_pad + (1 if self.in_tree() else 0),   # see _apply_indent
            content_pad_right=right_pad,
            # User/assistant/tool-call use a `▌` prefix bar that spans every row.
            gutter_full_height=isinstance(
                msg_type,
                (msg_types.UserMsg, msg_types.AssistantMsg, msg_types.ToolCallMsg),
            ),
        )
        self._apply_thought_colors()
        self._apply_bullet()
        self._apply_highlight()
        self._apply_indent()

    def in_tree(self) -> bool:
        """Drawn as a branch of ``ui.tree_thoughts_and_calls`` (thoughts, tool
        lines, permission prompts: the activity the transcript groups)."""
        return bool(settings.config.ui_tree_thoughts_and_calls
                    and getattr(self.type, "clamped", False))

    def _apply_indent(self) -> None:
        """``ui.indent_thoughts_and_calls`` shifts thoughts, tool lines and
        their output right by that many cells (the panel lays a message out
        after its ``left_margin``). In a tree the text sits one cell further,
        after ``├─ ``."""
        if self._kind() in ("thought", "tool"):
            self.left_margin = max(0, settings.config.ui_indent_thoughts_and_calls)
        pad = self.left_pad + (1 if self.in_tree() else 0)
        if pad != self.box.content_pad_left:
            self.box.content_pad_left = pad
            self.layout_revision += 1      # the panel's cached height is stale

    def _kind(self) -> Optional[str]:
        """The ``<type>`` of this message's ``ui.<type>_*`` settings, or None
        (system lines, compaction)."""
        t = self.type
        if isinstance(t, msg_types.UserMsg):
            return "user"
        if isinstance(t, msg_types.ThinkingMsg):
            return "thought"
        if isinstance(t, msg_types.AssistantMsg):
            return "answer"
        if isinstance(t, (msg_types.ToolCallMsg, msg_types.ToolOutputMsg)):
            return "tool"
        if isinstance(t, msg_types.QuestionMsg):
            return "ask"
        return None

    def _apply_highlight(self) -> None:
        """``ui.<type>_highlight`` draws the message on the theme's
        ``USER_HIGHLIGHT`` (user) or ``ASSISTANT_HIGHLIGHT`` (the rest)
        background, none when the theme has none; ``ui.user_highlight_pad``
        adds a lit blank row above and below a user message.
        ``ui.code_highlight`` draws only the code rows of fenced blocks on
        ``ASSISTANT_HIGHLIGHT``."""
        kind = self._kind()
        color = theme.USER_HIGHLIGHT if kind == "user" else theme.ASSISTANT_HIGHLIGHT
        on = (kind is not None and color is not None
              and getattr(settings.config, f"ui_{kind}_highlight", False))
        bg = color if on else theme.get_bg()
        self.box.bg = bg
        if hasattr(self.component, "bg"):
            self.component.bg = bg
        if kind == "user":
            pad_y = 1 if on and settings.config.ui_user_highlight_pad else 0
            if pad_y != self.box.content_pad_y:
                self.box.content_pad_y = pad_y
                self.layout_revision += 1      # the panel's cached height is stale
        if hasattr(self.component, "code_bg"):
            code = theme.ASSISTANT_HIGHLIGHT
            lit = settings.config.ui_code_highlight and code is not None
            self.component.code_bg = code if lit else None
            if self.component.set_code_pad(lit and settings.config.ui_code_highlight_pad):
                self.layout_revision += 1      # the panel's cached height is stale

    def _apply_bullet(self) -> None:
        """Unfocused, a bar type shows ``ui.bullet`` on its first row, or
        nothing with ``ui.<type>_bullet`` off; the bar is for focus. Other
        types (system lines, compaction) keep their gutter."""
        kind = self._kind()
        if kind is None:
            self.box.bullet = None
            self.box.wall = ""
            return
        if self.in_tree():
            # The transcript draws the tree in place of the bullet and wall.
            self.box.bullet = ""
            self.box.wall = ""
            return
        on = getattr(settings.config, f"ui_{kind}_bullet")
        self.box.bullet = settings.config.ui_bullet if on else ""
        wall = settings.config.ui_wall_char
        self.box.wall = wall if on and wall.strip() else ""

    def _apply_thought_colors(self) -> None:
        """A thought's bar and text: ``ui.thought_color`` folded,
        ``ui.thought_expanded_color`` unfolded (the folded line is drawn in
        the bar's color)."""
        if not isinstance(self.type, msg_types.ThinkingMsg):
            return
        folded = resolve_color(settings.config.ui_thought_color, theme.MUTED)
        unfolded = resolve_color(settings.config.ui_thought_expanded_color, theme.MUTED)
        self.component.fg = unfolded
        self.box.gutter_color = folded if self.collapsed else unfolded

    def finalize(self):
        # A finalized message is complete: drain any un-revealed arrived text so
        # the full content is rendered before the inline styling is applied.
        if self._reveal_len < len(self.base_text):
            self.reveal_to(len(self.base_text))
        self.finalized = True
        self.complete_phase()
        # A finalized message is complete: re-render the previously-open last
        # line with its inline styling (streaming renders it plain).
        if self.render_markdown and hasattr(self.component, "set_streaming"):
            self.component.set_streaming(False)
        # Tool messages bake their state into the display text; rebuild so the
        # finalized line drops its live elapsed time and output tail.
        if self.is_tool_message():
            self.rebuild_tool_display()
        self.box.mark_changed()  # Finalization affects actions display
    
    def get_active_actions(self):
        """Get the list of active actions based on message state.

        The exposed set is deliberately small (copy/expand/permission); actions
        that alter or remove conversation state live behind commands.
        """
        fold = [MsgAction.PROMPT] if self.prompt is not None else []
        if isinstance(self.type, msg_types.ThinkingMsg) and (self.base_text or "").strip():
            fold = [MsgAction.EXPAND if self.collapsed else MsgAction.COLLAPSE]
        if isinstance(self.type, (msg_types.ToolCallMsg, msg_types.ToolOutputMsg)):
            # A tool line expands into its body and output (a split group).
            expanded = self.group is not None or not self.box.compact
            fold = [MsgAction.COLLAPSE if expanded else MsgAction.EXPAND]
        if self.is_queued:
            steer = [] if self.steering else [MsgAction.STEER]
            return [*steer, MsgAction.EDIT, MsgAction.CANCEL, *fold, MsgAction.COPY]
        if isinstance(self.type, msg_types.UserMsg) and self.harness_message_ids:
            return [MsgAction.EDIT, *fold, MsgAction.COPY]
        kill = ([MsgAction.KILL] if self.is_tool_message() and self.tool_name == "bash"
                and self.tool_state() == "running" else [])
        return [*kill, *fold, *self.type.actions]

    def set_queued(self, position: Optional[int]) -> None:
        """Mark this user message as waiting in the queue (``position`` 1 is next),
        or, with ``None``, as picked up. While it waits: muted text, a dashed
        muted gutter and a muted tag on the right of its first line
        (``queued #N``, or ``steering`` once steered)."""
        self.is_queued = position is not None
        if not self.is_queued:
            self.steering = False
        tag = ("steering" if self.steering else f"queued #{position}") if self.is_queued else ""
        self.set_title(tag or self.type.title)
        self.box.gutter = "╎" if self.is_queued else getattr(self.type, "gutter", "▸")
        self.box.tag = tag
        # The tag gets its own columns (a gap, the tag, a gap) so text never
        # runs under it.
        reserve = len(tag) + 2 if tag else 0
        if reserve != self.tag_reserve:
            delta, self.tag_reserve = reserve - self.tag_reserve, reserve
            self.box.content_pad_right = self.right_pad + reserve
            if self.max_width:
                self.reformat(max(1, self.max_width - delta))
        self.refresh_theme()                # muted while queued, type colors after

    def inline_action_items(self):
        """Actions the Box should render inline, or [] when opted out.

        Messages surface their actions through the app's bottom mode line
        instead of inline, so this is normally empty.
        """
        if not self.inline_actions:
            return []
        return self.get_active_actions()
    
    def set_title(self, title: str):
        """Update the title of the message box."""
        self.title = title
        self.box.title = title
        self.box.mark_changed()  # Title changed

    def set_frame_color(self, color: RGB):
        """Update the frame color of the message box."""
        self.frame_color = color
        self.box.fg = color
        self.box.mark_changed()  # Color changed

    def refresh_theme(self) -> None:
        """Re-resolve this message's colors from the active theme.

        Called on a theme switch so already-rendered messages repaint with the
        new palette (colors are resolved at construction, not render time).
        """
        if self.is_queued:
            frame_color = theme.MUTED
            content_color = theme.MUTED
        else:
            frame_color = getattr(theme, self.type.frame_color, theme.DEFAULT)
            content_color = None
            if self.type.content_color:
                content_color = getattr(theme, self.type.content_color, None)

        self.frame_color = frame_color
        if hasattr(self.component, "fg"):
            # No type color means the normal text color; the component only
            # resolves ``None`` to it at construction.
            self.component.fg = content_color if content_color is not None else theme.DEFAULT
        if hasattr(self.component, "bg"):
            self.component.bg = theme.get_bg()
        self._apply_highlight()
        # Markdown element colors are resolved when the text is parsed, so the
        # styled spans keep the previous palette until the source is re-parsed.
        if hasattr(self.component, "refresh_theme"):
            self.component.refresh_theme()

        gutter_color = getattr(self.type, "gutter_color", None)
        if self.is_queued:
            gutter_color = theme.MUTED
        elif gutter_color is None:
            gutter_color = frame_color
        elif isinstance(gutter_color, str):
            gutter_color = getattr(theme, gutter_color, frame_color)

        self.box.fg = frame_color
        self.box.gutter_color = gutter_color
        self._apply_thought_colors()
        self._apply_bullet()
        self._apply_indent()
        if self.is_tool_message():
            # The cached header/body carry colors of the previous theme.
            self._tool_display_cache_key = None
            self.rebuild_tool_display()
        self.box.mark_changed()


    def _is_markdown(self) -> bool:
        """Check if this message uses markdown rendering."""
        return self.render_markdown
    
    def set_focused(self, focused: bool):
        """Set the focused state of this message."""
        # Focus can change the preferred height of compact messages (for
        # example tool/permission messages expand from one line to a box with
        # borders).  Make the history panel discard its height-cache entry so
        # the newly focused single-line message receives a real layout.
        changed = self.box.focused != focused
        if changed:
            self.layout_revision += 1
        self.box.set_focused(focused)

    def set_line_spans(self, logical: list) -> None:
        """Color parts of this plain message: ``logical`` pairs each line of
        its text with ``(start, end, color name)`` spans, which follow the line
        through wrapping and the theme through a switch."""
        cache: dict = {}

        def highlight(line: str) -> list:
            if cache.get("text") is not self.formatted_text:
                cache["text"] = self.formatted_text
                cache["spans"] = wrapped_spans(logical, self.formatted_text)
            return [(s, e, getattr(theme, name, theme.DEFAULT))
                    for s, e, name in cache["spans"].get(line, [])]

        self.component.highlighter = highlight
        self.box.mark_changed()

    def set_collapsed(self, collapsed: bool):
        """Fold/unfold this message to a single summary line.

        Used for thinking messages: collapsed by default, expanded on focus.
        """
        if self.collapsed != collapsed:
            self.collapsed = collapsed
            self.layout_revision += 1
            self._apply_thought_colors()
            self.box.mark_changed()

    def set_prompt_folded(self, folded: bool) -> None:
        """Show a ``!prompt`` message folded (the call, a rule, the user's own
        text) or unfolded (the prompt as sent, between rules)."""
        prompt = self.prompt
        self.prompt_folded = folded
        count = len(prompt.prompt.splitlines())
        rule = f"── {prompt.name} · {count} line{'' if count == 1 else 's'} ──"
        self._prompt_rules = (rule, "──")
        lines = [prompt.call, rule]
        if not folded:
            lines += [prompt.prompt, "──"]
        if prompt.rest:
            lines.append(prompt.rest)
        self.base_text = "\n".join(lines + self.attachment_lines)
        self._reveal_len = len(self.base_text)
        self._render_revealed()

    def prompt_rule_spans(self, line: str) -> list[tuple[int, int, Any]]:
        """The fold rules of a ``!prompt`` message, muted."""
        stripped = line.strip()
        if stripped and stripped in self._prompt_rules:
            start = line.index(stripped)
            return [(start, start + len(stripped), theme.MUTED)]
        return []

    def begin_phase(self, phase: str):
        """Label this message with the current wait phase (``processing``/``thinking``).

        The first call starts the phase clock; subsequent calls only relabel, so
        a single message can move processing → thinking without resetting timing.
        """
        self.status_phase = phase
        if self._phase_started_at is None:
            self._phase_started_at = time.perf_counter()
        self.box.mark_changed()

    def set_phase_seconds(self, seconds: float) -> None:
        """A known duration (a replayed thought): the clock stops at it."""
        self.phase_seconds = seconds
        self._phase_started_at = None

    def complete_phase(self):
        """Stop the phase clock, freezing the elapsed duration for the summary."""
        if self._phase_started_at is not None:
            self.phase_seconds = time.perf_counter() - self._phase_started_at
        self.box.mark_changed()

    def tick(self) -> None:
        """Refresh live elapsed-time text (called a few times per second).

        Only redraws when the visible label changes, so an idle tick is free.
        """
        if self.is_tool_message():
            label = self._tool_trailing()
        elif isinstance(self.type, msg_types.ThinkingMsg):
            label = self._thinking_label()
        elif isinstance(self.type, msg_types.CompactionMsg):
            label = self._compacting_label()
        else:
            return
        if label != self._live_label:
            self._live_label = label
            if self.is_tool_message():
                self.rebuild_tool_display()
            else:
                self.box.mark_changed()

    def is_tool_message(self) -> bool:
        """True for tool-call messages."""
        return isinstance(self.type, msg_types.ToolCallMsg)

    def set_tool_status(self, status: str) -> None:
        """Move the tool lifecycle forward; ``running`` starts the clock."""
        if status == "running" and self.tool_status != "running":
            self._run_started_at = time.perf_counter()
        self.tool_status = status

    def append_live_output(self, data: str) -> None:
        """Keep the last few lines of a running command's output.

        The final element is the still-open line, completed by the next chunk.
        """
        pending = self.live_output.pop() if self.live_output else ""
        lines = (pending + data).split("\n")
        self.live_output = (self.live_output + lines)[-(_LIVE_TAIL + 1):]
        self.rebuild_tool_display()

    def tool_state(self) -> str:
        """``drafting``/``asking``/``running`` or a terminal state; ``asking``
        while the permission form (``question_form.open_permission``) waits;
        ``unknown`` (neutral, no outcome word) for a call resumed from a
        session saved before outcomes were stored."""
        status = self.tool_status or ""
        if status in ("drafting", "asking", "completed", "error", "denied", "cancelled",
                      "unknown"):
            return status
        return "running"

    def _thinking_label(self) -> str:
        """Collapsed thinking label: live ``thinking 3s``, then ``thought for 4.2s``."""
        if self.finalized:
            if self.phase_seconds is None:
                return "thought"
            seconds = self.phase_seconds
            shown = f"{seconds:.1f}" if seconds < 10 else f"{seconds:.0f}"
            return f"thought for {shown}s"
        elapsed = 0.0
        if self._phase_started_at is not None:
            elapsed = time.perf_counter() - self._phase_started_at
        if self.base_text.strip():
            label = "thinking"
        elif self.status_phase == "processing" and elapsed >= _PREPARING_AFTER:
            label = "preparing"
        else:
            label = "waiting"
        return f"{label} {int(elapsed)}s"

    def _compacting_label(self) -> str:
        """A compaction line while its summary is written: ``compacting conversation · 12s``."""
        elapsed = 0.0
        if self._phase_started_at is not None:
            elapsed = time.perf_counter() - self._phase_started_at
        return f"compacting conversation · {int(elapsed)}s"

    def render_collapsed_line(self, subbuffer, max_width: int, fg, bg) -> None:
        """Render the single-line summary for a collapsed message.

        A live thinking line shows its ticking label plus the tail of the
        latest reasoning line; a finalized one reads ``thought for Xs``.
        """
        if isinstance(self.type, (msg_types.CompactionMsg, msg_types.EditRuleMsg)):
            # A rule across the transcript, joined to the ``─`` gutter. While
            # the summary is written: the ticking label and its latest line.
            line = f"─ {self.fold_label or self._compacting_label()} "
            if not self.finalized and self.base_text.strip():
                last = next(l for l in reversed(self.base_text.splitlines()) if l.strip())
                room = max_width + 1 - display_width(line) - 1
                line += " " + _clip(" ".join(last.split()), room, keep_end=True)
            else:
                line += "─" * max(0, max_width + 1 - display_width(line))
            subbuffer.write_str(1, 0, line, fg=fg, bg=bg, max_width=max(0, max_width + 1))
            return
        if not isinstance(self.type, msg_types.ThinkingMsg):
            line = self.type.title or self.type.name
        else:
            line = self._thinking_label()
            revealed = self.base_text[:self._reveal_len]
            if not self.finalized and revealed.strip():
                last = next(
                    (l for l in reversed(revealed.splitlines()) if l.strip()), ""
                )
                room = max_width - 2 - display_width(line) - 2
                preview = _clip(" ".join(last.split()), room, keep_end=True)
                if preview:
                    line += f"  {preview}"
        # After the gutter and the padding (one cell more in a tree).
        col = 1 + self.box.content_pad_left
        subbuffer.write_str(col, 0, line, fg=fg, bg=bg, max_width=max(0, max_width + 2 - col))

    def _format_line_wrap(self, text: Optional[str] = None) -> str:
        """Format the message text with smart word wrapping and padding.

        Uses the provided left and right padding for each line.
        Normalises the text first: strips trailing whitespace on every line
        and collapses runs of blank lines into a single blank line so that
        streaming artefacts (extra \\n from chunk boundaries) don't bloat
        the display.  Existing intentional newlines are preserved.
        """
        if text is None:
            text = self.base_text
        if self.max_width is None or self.max_width <= 0:
            return text

        # ``max_width`` is already the content width (the panel subtracts the
        # gutter and padding); the Box applies the padding at render time.
        content_width = self.max_width
        if content_width < 1:
            content_width = 1
        
        # Convert literal \n escape sequences to real newlines (thinking messages)
        base_text = text.replace('\\n', '\n')
        
        # Strip trailing newlines from the whole block
        base_text = base_text.rstrip('\n')
        
        # Split into raw lines
        raw_lines = base_text.split('\n')
        
        # Normalise: strip trailing whitespace from each line, collapse
        # consecutive blank lines into one, and remove trailing blank lines.
        normalised: list[str] = []
        for line in raw_lines:
            stripped = line.rstrip()
            # Collapse multiple consecutive blank lines into a single one
            if not stripped and normalised and normalised[-1] == "":
                continue
            normalised.append(stripped)
        
        # Strip trailing blank lines
        while normalised and normalised[-1] == "":
            normalised.pop()
        
        # Wrap each normalised line and apply padding
        lines = []
        for line in normalised:
            if not line:
                lines.append("")
                continue
            
            wrapped = wrap_text(line, content_width, padding_width=0, first_line_padding=False)
            for w_line in wrapped.split('\n'):
                lines.append(w_line)
        
        return "\n".join(lines)
    
    def reformat(self, max_width: int, append: bool = False) -> str:
        """Reformat the message with a new maximum width.

        Args:
            max_width: New maximum width for line wrapping
            append: True when the rendered text was only extended (streaming);
                enables the incremental parse/render fast path.

        Returns:
            The newly formatted text (plain-text fallback for markdown)
        """
        self.max_width = max_width
        if self.is_tool_message() and self.tool_name:
            # Tool lines are built for the width (clipped, not wrapped).
            self.rebuild_tool_display()
            return self.formatted_text
        return self._render_revealed(append=append)

    def _render_revealed(self, append: bool = False) -> str:
        """Render ``base_text[:self._reveal_len]`` into the component."""
        self.layout_revision += 1
        text = self.base_text[:self._reveal_len]

        if self._is_markdown():
            # MarkdownComponent handles wrapping internally via set_layout / width
            self.component.update(text, append=append)
            self.box.mark_changed()
            return text
        elif self.is_tool_message():
            # Built line by line for the width; wrapping would strip the
            # indentation of code in diffs and commands.
            self.formatted_text = text
            self.component.update(text)
            self.box.mark_changed()
            return text
        else:
            self.formatted_text = self._format_line_wrap(text)
            self.component.update(self.formatted_text)
            self.box.mark_changed()
            return self.formatted_text

    def get_formatted(self) -> str:
        """Get the current formatted text."""
        return self.formatted_text

    def get_component(self):
        """Get the TUI component for this message."""
        return self.box


    def ingest(self, text: str):
        """Append arrived text without rendering it (streaming).

        Leading whitespace on the very first chunk is dropped (models often
        open with a space; user input is stripped on submit). The rendered
        prefix is advanced separately by ``reveal_to``.
        """
        if not self.base_text:
            text = text.lstrip()
        self.base_text += text

    def reveal_to(self, n: int):
        """Reveal up to ``n`` characters of the arrived text.

        Never reveals past ``base_text``. Uses the append-only fast path when
        the prefix grows.
        """
        n = max(0, min(n, len(self.base_text)))
        grew = n >= self._reveal_len
        self._reveal_len = n
        self._render_revealed(append=grew)

    def append(self, text: str):
        """Append text and reveal it all (non-streamed callers).

        Leading whitespace on the very first chunk is dropped (models often
        open with a space; user input is stripped on submit).
        """
        self.ingest(text)
        self.reveal_to(len(self.base_text))
    
    def replace_text(self, text: str) -> None:
        """Show ``text`` instead of the current text (a redrawn form)."""
        self.base_text = text
        self._reveal_len = len(text)
        self._render_revealed()

    def rebuild_tool_display(self):
        """Rebuild the tool message from its metadata.

        The header is ``name target metric trailing``: no status glyph; the
        name color and a trailing word carry the state (``running 12s``, an
        error reason). While the model is still writing
        the call the same line grows live. Expanded ([o], ``box.compact``
        off) it adds a readable body (edit diff, write head, full command) and
        the output; focus changes nothing. A running command shows its last
        output lines.
        """
        if not self.tool_name:
            return
        state = self.tool_state()
        drafting = state == "drafting"
        completed_output = self.tool_output if state == "completed" else None
        width = max(10, self.max_width or 80)

        # Parse/summarize at most once per distinct args/output: ticks rebuild
        # a running message, and re-parsing a huge ``write`` body is O(n).
        cache_key = (id(self.tool_args), self.tool_name, id(completed_output), drafting,
                     id(self.tool_diff))
        if getattr(self, "_tool_display_cache_key", None) != cache_key:
            # A draft's args are partial: never full-parse them, or a ``"}"``
            # inside the streamed content would scan the whole buffer.
            args = _parse_tool_args(self.tool_args, full=not drafting)
            self._tool_display_cache_key = cache_key
            self._tool_display_parts = _tool_target_metric(
                self.tool_name, args, raw=self.tool_args,
                output=completed_output, drafting=drafting)
            self._tool_display_body = (_tool_body(self.tool_name, args, self.tool_diff)
                                       if not drafting else [])
        target, metric = self._tool_display_parts

        name_color = {
            "drafting": theme.WARNING,
            "asking": theme.PERMISSION,
            "running": theme.WARNING,
            "completed": theme.SUCCESS,
            "error": theme.ERROR,
            "denied": theme.ERROR,
            "cancelled": theme.ERROR,
        }.get(state, theme.TOOL)
        # A bash command can "complete" with a non-zero status; that is a
        # failure even though the tool call itself returned normally.
        if (state == "completed" and self.tool_name == "bash"
                and _bash_exit_code(self.tool_output)):
            name_color = theme.ERROR
        name = self.tool_name
        # Waiting for approval: unfolded (the diff or command being asked
        # about), its prefix in PERMISSION.
        asking = state == "asking"
        self.box.gutter_color = theme.PERMISSION if asking else theme.MUTED
        is_compact = self.box.compact and not asking
        # Expanded bash shows the whole command wrapped below, so the header
        # does not repeat a cut-off copy of it.
        wrap_body = self.tool_name == "bash" and not is_compact
        if wrap_body:
            target = ""
        trailing = self._tool_trailing()
        if state == "running":
            trailing_color = theme.WARNING
        elif state == "cancelled":
            trailing_color = theme.WARNING
        elif (state == "completed" and self.tool_name == "bash"
              and _bash_exit_code(self.tool_output) == 0):
            trailing_color = theme.SUCCESS
        else:
            trailing_color = theme.ERROR
        trailing = _clip(trailing, width // 2)

        # Single spaces; the parts read apart by color. Only the name (and
        # colored counts/states) stand out: the rest is muted activity.
        fixed = display_width(name) + 1
        if metric:
            fixed += display_width(strip_ansi(metric)) + 1
        if trailing:
            fixed += display_width(trailing) + 1
        target = _clip(target, max(8, width - fixed), keep_end=self.tool_name != "bash")

        if wrap_body and self._tool_display_body:
            lines = self._focused_bash_lines(
                width, name_color, trailing, trailing_color)
        else:
            header = f"{name_color}{name}{theme.reset()}"
            if target:
                header += f" {theme.MUTED}{target}{theme.reset()}"
            if metric:
                header += f" {metric}"
            if trailing:
                header += f" {trailing_color}{trailing}{theme.reset()}"
            lines = [header]

            if not is_compact:
                for color, prefix, text in self._tool_display_body:
                    room = width - display_width(prefix)
                    clipped = _clip(text, room)
                    if prefix.rstrip().endswith(("+", "-")):
                        # Added/removed lines are colored whole, not just the sign.
                        lines.append(f"{color}{prefix}{clipped}{theme.reset()}")
                    else:
                        lines.append(f"{color}{prefix}{theme.reset()}{clipped}")

        if not is_compact and self.tool_message:
            # What the user wrote when allowing or denying the call.
            for i, line in enumerate(self.tool_message.splitlines()):
                prefix = "✎ " if i == 0 else "  "
                lines.append(f"{theme.USER_TEXT}{prefix}{_clip(line, width - 2)}{theme.reset()}")

        if state == "running" and self.live_output:
            tail = [line for line in self.live_output if line.strip()][-_LIVE_TAIL:]
            lines += [f"{theme.MUTED}{_clip(line, width)}{theme.reset()}" for line in tail]

        if self.show_output and self.tool_output and not is_compact:
            for line in _output_lines(self.tool_name, self.tool_output):
                lines.append(f"{theme.MUTED}{_clip(line, width)}{theme.reset()}")

        self.base_text = '\n'.join(lines)
        self._reveal_len = len(self.base_text)
        self._render_revealed()

    def _focused_bash_lines(self, width: int, name_color, trailing: str,
                            trailing_color) -> list[str]:
        """Header and full command share lines; the exit word ends the last.

        A short command stays on one row (``bash ls exit 0``); a multiline or
        wrapped one continues with two-space indentation.
        """
        body = self._tool_display_body
        name = self.tool_name
        reset = theme.reset()
        tail_width = display_width(" " + trailing) if trailing else 0
        lines: list[str] = []
        first_physical = True
        for index, (_color, prefix, text) in enumerate(body):
            last_body = index == len(body) - 1
            if first_physical:
                first_room = max(
                    1, width - display_width(name) - 1 - display_width(prefix))
            else:
                first_room = max(1, width - display_width(prefix))
            cont_room = max(1, width - 2)
            tail = tail_width if last_body else 0
            if display_width(text) <= first_room - tail:
                chunks = [text]
            else:
                chunks = _hard_wrap(text, cont_room)
                if chunks and display_width(chunks[0]) > first_room:
                    chunks[:1] = _hard_wrap(chunks[0], first_room)
                if tail and chunks and display_width(chunks[-1]) + tail > cont_room:
                    chunks[-1:] = _hard_wrap(
                        chunks[-1], max(1, cont_room - tail))
            for chunk_index, chunk in enumerate(chunks):
                if first_physical:
                    lines.append(f"{name_color}{name}{reset} "
                                 f"{theme.MUTED}{prefix}{chunk}{reset}")
                    first_physical = False
                elif chunk_index == 0:
                    lines.append(f"{theme.MUTED}{prefix}{chunk}{reset}")
                else:
                    lines.append(f"{theme.MUTED}  {chunk}{reset}")
        if trailing and lines:
            base = lines[-1][:-len(reset)] if lines[-1].endswith(reset) else lines[-1]
            lines[-1] = f"{base} {trailing_color}{trailing}{reset}"
        return lines

    def _tool_trailing(self) -> str:
        """Plain trailing word: only when it is news (running, failed)."""
        state = self.tool_state()
        if state == "running":
            if self._run_started_at is None:
                return ""
            elapsed = time.perf_counter() - self._run_started_at
            return f"running {int(elapsed)}s" if elapsed >= _RUNNING_AFTER else ""
        if state == "denied":
            return f"denied · rule {self.tool_rule}" if self.tool_rule else "denied"
        if state == "cancelled":
            return "cancelled"
        if state == "error":
            reason = next(
                (line.strip() for line in (self.tool_output or "").splitlines() if line.strip()),
                "error",
            )
            return reason
        if state == "completed" and self.tool_name == "bash":
            code = _bash_exit_code(self.tool_output)
            if code is not None:
                return f"exit {code}"
        return ""
