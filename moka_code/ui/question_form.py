"""The form the ``ask`` tool's questions are answered in.

A run of adjacent ``ask`` calls (``events.Questions``) is one form, drawn in a
selector above the input (like the ``@`` file menu): the tabs in its top
border, the question wrapped above the options, a kept own answer in its
bottom border. The user's own answer is typed in the input (its placeholder
says so). The keys go to the input line as usual and the app routes the
form's keys here (``handle_key``).
One tab per question, plus a last ``Send`` tab when there are several; Enter on
it answers every call (``Harness.answer_questions``) and the transcript gets
one line per question. Esc first asks whether to dismiss them.

A tool call waiting for approval is the same form with one question, Allow /
Deny (``open_permission``): typed text denies it with that reason, dismissing
denies it, and the tool line itself is the record.
"""

from typing import Callable, Dict, List, Optional

from moka_code.harness import events
from moka_code.ui.tui.colors import theme
from moka_code.ui.tui.components.menu import SelectionMenu
from moka_code.ui.tui.layout_utils import strip_ansi

_SEND = "Send"
_KEEP, _DISMISS = "Keep answering", "Dismiss"
_ALLOW, _DENY = "Allow", "Deny"
# The only row of a question without options.
_WRITE = "(type your answer below)"


def record_line(question: str, answer: str, answered: bool) -> tuple:
    """One ``question → answer`` line of the transcript record and its spans
    (theme color names): the question in the form's color, ``→`` muted, the
    answer in the user's text color (muted when there is none)."""
    q = len(question)
    line = f"{question} → {answer}"
    return line, [(0, q, "PERMISSION"), (q, q + 3, "MUTED"),
                  (q + 3, len(line), "USER_TEXT" if answered else "MUTED")]


def answer_summary(answer: Optional[events.Answer]) -> str:
    """An answer in a few words: the options picked, then ``✎`` own text."""
    parts = [", ".join(answer.choices)] if answer and answer.choices else []
    if answer and answer.text:
        parts.append(f"✎ {answer.text}")
    return " · ".join(parts) or "— no answer"


class QuestionForm:
    """Tabs, highlights, picks and own text of one form (no drawing)."""

    #: The selector's title for a lone question.
    title = "question"
    #: What the user's own text is (the input's placeholder, the hint).
    own = "your own answer"
    #: What Enter does with typed text.
    keep = "keep your answer"
    #: What dismissing tells the model.
    dismiss_note = "The model is told you declined to answer."
    #: ``on_close(outcome)`` in place of the transcript record and
    #: ``answer_questions`` (a permission form).
    on_close: Optional[Callable[[str], None]] = None

    def __init__(self, items: List[events.Question]):
        self.items = list(items)
        self.tab = 0
        self.highlight = [0] * len(self.items)
        self.picked: List[List[int]] = [[] for _ in self.items]
        self.texts = [""] * len(self.items)
        self.confirming = False     # Esc was pressed: dismiss?
        self.confirm_index = 0      # 0 keep answering, 1 dismiss

    # -- state -------------------------------------------------------------

    @property
    def on_send(self) -> bool:
        return self.tab == len(self.items)

    def _tabs(self) -> int:
        """Tab count: a lone question has no Send tab (Enter sends it)."""
        return len(self.items) + (1 if len(self.items) > 1 else 0)

    def answered(self, index: int) -> bool:
        return bool(self.picked[index] or self.texts[index])

    def label(self, index: int) -> str:
        return self.items[index].label or f"Q{index + 1}"

    def summary(self, index: int) -> str:
        """The answer of question ``index`` in a few words."""
        return answer_summary(self._answer(index))

    def _answer(self, index: int) -> events.Answer:
        options = self.items[index].options
        return events.Answer(choices=[options[i] for i in self.picked[index]],
                             text=self.texts[index])

    def answers(self) -> Dict[str, events.Answer]:
        return {question.id: self._answer(index)
                for index, question in enumerate(self.items) if self.answered(index)}

    # -- moves -------------------------------------------------------------

    def move_tab(self, step: int) -> None:
        self.tab = (self.tab + step) % self._tabs()

    def move_option(self, step: int) -> None:
        if self.confirming:
            self.confirm_index = 1 - self.confirm_index
        elif not self.on_send and self.items[self.tab].options:
            rows = len(self.items[self.tab].options)
            self.highlight[self.tab] = (self.highlight[self.tab] + step) % rows

    def toggle(self) -> None:
        """Space on a ``multiple`` question: pick or unpick the highlight."""
        if self.on_send or not self.items[self.tab].options:
            return
        option = self.highlight[self.tab]
        picked = self.picked[self.tab]
        if option in picked:
            picked.remove(option)
        else:
            picked.append(option)
            picked.sort()

    def enter(self, text: str) -> str:
        """Enter with the input's ``text``. Returns ``"send"`` (Enter on Send,
        or on a lone question), ``"write"`` (no options and nothing typed or
        kept: the user must type first) or ``""`` (answered: on to the next tab)."""
        if self.on_send:
            return "send"
        question, index = self.items[self.tab], self.tab
        text = text.strip()
        if text:
            self.texts[index] = text
            if not question.multiple:
                self.picked[index] = []         # their own answer instead of one offered
        elif not question.options:
            if not self.texts[index]:
                return "write"
        elif not question.multiple:
            self.picked[index] = [self.highlight[index]]
            self.texts[index] = ""
        elif not self.picked[index]:
            self.picked[index] = [self.highlight[index]]
        if len(self.items) == 1:
            return "send"
        self.tab = self._next_tab(index)
        return ""

    def _next_tab(self, index: int) -> int:
        """The next unanswered question after ``index`` (wrapping), else Send."""
        count = len(self.items)
        for offset in range(1, count):
            other = (index + offset) % count
            if not self.answered(other):
                return other
        return count

    # -- drawing -----------------------------------------------------------

    def tab_strip(self) -> str:
        """The menu title: the tabs, the current one in brackets."""
        if self._tabs() == 1:
            return self.title
        names = [self.label(i) + (" ✓" if self.answered(i) else "")
                 for i in range(len(self.items))] + [_SEND]
        return " · ".join(f"[{name}]" if i == self.tab else name
                          for i, name in enumerate(names))

    def show(self, menu, typing: bool = False) -> None:
        """Draw the current tab (or the dismiss warning) into the selector;
        while the user is ``typing`` no option is highlighted (Enter keeps
        their text)."""
        menu.frame_color = theme.WARNING if self.confirming else theme.PERMISSION
        menu.status_text = ""
        if self.confirming:
            menu.title = "dismiss?"
            count = "this question" if len(self.items) == 1 else "these questions"
            menu.header = f"Dismiss {count}? {self.dismiss_note}"
            menu.set_items([_KEEP, _DISMISS], descriptions={})
            menu.selected_index = self.confirm_index
            return
        menu.title = self.tab_strip()
        if self.on_send:
            menu.header = "Send these answers?"
            labels = [self.label(i) for i in range(len(self.items))]
            menu.set_items(labels, descriptions={label: self.summary(i)
                                                 for i, label in enumerate(labels)})
            menu.selected_index = -1
            return
        question = self.items[self.tab]
        menu.header = question.question + ("\n(several answers: [SPACE] picks)"
                                           if question.multiple else "")
        rows = [self.row(i) for i in range(len(question.options))] or [_WRITE]
        menu.set_items(rows, descriptions={})
        menu.selected_index = (self.highlight[self.tab]
                               if question.options and not typing else -1)
        text = self.texts[self.tab]
        menu.status_text = f" ✎ {text} " if text else ""

    def row(self, option: int) -> str:
        """An option's row: numbered, or a checkbox on a ``multiple`` question."""
        question, index = self.items[self.tab], self.tab
        if question.multiple:
            box = "[x]" if option in self.picked[index] else "[ ]"
            return f"{box} {question.options[option]}"
        check = "  ✓" if option in self.picked[index] else ""
        return f"{option + 1}. {question.options[option]}{check}"

    def hint(self, typing: bool = False) -> str:
        """The action line while the form is open."""
        if self.confirming:
            return "↑↓ choose · [ENTER] confirm · [ESC] keep answering"
        tabs = "←→ question · " if self._tabs() > 1 else ""
        if self.on_send:
            return f"{tabs}[ENTER] send all · [ESC] dismiss"
        question = self.items[self.tab]
        if typing:
            return f"[ENTER] {self.keep} · [ESC] dismiss"
        if not question.options:
            return f"{tabs}type {self.own} · [ENTER] keep it · [ESC] dismiss"
        space = "[SPACE] toggle · " if question.multiple else ""
        return (f"{tabs}↑↓ option · [ENTER] pick · {space}"
                f"or type {self.own} · [ESC] dismiss")


# -- the app side -------------------------------------------------------------

class FormMenu(SelectionMenu):
    """The selector above the input (where ``@`` files show); placed again on
    every draw so it follows the input."""

    def __init__(self, app):
        super().__init__(compositor=app.compositor, frame_color=theme.PERMISSION,
                         content_color=theme.DEFAULT)
        self.fill_width = True
        self.max_height = 16
        self._input = app.input_component

    def render(self, buffer) -> None:
        if self.is_visible:
            self._input.place_menu_above_input(self)
        super().render(buffer)


def open_form(app, items, form: Optional[QuestionForm] = None) -> None:
    """Show the form for ``items`` (or ``form``); the input keeps the keys
    (and its cursor: the menu is one of its own, typing still reaches it) and
    shows the placeholder."""
    form = form or QuestionForm(items)
    menu = FormMenu(app)
    menu.on_click = lambda: _click(app)
    app.input_component._own_menus.append(menu)
    app.input_component.placeholder = f"{form.own}…"
    app.question_form, app.question_menu = form, menu
    app.chat_history_panel.clear_focus()
    app._set_app_focus("input")
    _refresh(app)


class PermissionForm(QuestionForm):
    """Allow / Deny for one tool call, with a message the user may type: it is
    sent to the model with either choice. ``ui.permission_default`` is the
    choice highlighted when the form opens, ``ui.permission_typing`` the one
    highlighted once something is typed (``none``: Enter waits for ↑↓)."""

    title = "permission"
    own = "a message for the model (optional)"
    dismiss_note = "The call is denied."

    def __init__(self, header: str, rule: str = ""):
        from moka_code import settings

        question = f"{header} — allow?" + (f"\nasked by rule: {rule}" if rule else "")
        super().__init__([events.Question(id="permission", question=question,
                                          options=[_ALLOW, _DENY])])
        config = settings.config
        self.highlight[0] = 0 if config.ui_permission_default == "allow" else 1
        self._typing_default = {"allow": 0, "deny": 1}.get(config.ui_permission_typing)
        # While a message is typed: the choice highlighted (None: none yet).
        self.typing_pick: Optional[int] = None
        self.typing = False

    def show(self, menu, typing: bool = False) -> None:
        if typing and not self.typing:
            self.typing_pick = self._typing_default    # typing started
        self.typing = typing
        super().show(menu, typing)
        if typing and not self.confirming:
            menu.selected_index = -1 if self.typing_pick is None else self.typing_pick

    def move_option(self, step: int) -> None:
        if self.typing and not self.confirming:
            self.typing_pick = (0 if step < 0 else 1) if self.typing_pick is None else 1 - self.typing_pick
        else:
            super().move_option(step)

    def enter(self, text: str) -> str:
        """Enter applies the highlighted choice with the typed message;
        ``"pick"`` when a message is typed and nothing is highlighted."""
        text = text.strip()
        choice = self.typing_pick if text else self.highlight[0]
        if choice is None:
            return "pick"
        self.picked[0], self.texts[0] = [choice], text
        return "send"

    def hint(self, typing: bool = False) -> str:
        if self.confirming or not typing:
            return ("↑↓ choose · [ENTER] confirm · [ESC] keep answering" if self.confirming
                    else "↑↓ allow / deny · [ENTER] confirm · or type a message · [ESC] dismiss")
        return "↑↓ allow / deny · [ENTER] send with your message · [ESC] dismiss"


def open_permission(app, message, rule: str = "") -> None:
    """Ask whether the tool call on ``message`` (waiting, ``asking``) may run
    (``rule``: the ``[bash.rules]`` pattern that asked). Allow runs it, Deny or
    dismissing denies it; a typed message goes to the model with either. A
    stopped turn answers nothing."""
    header = strip_ansi(message.base_text).split("\n", 1)[0]
    form = PermissionForm(header, rule)

    def answer(outcome: str) -> None:
        if outcome == "stopped":
            return
        allowed = outcome == "sent" and form.picked[0] == [0]
        if allowed:
            message.set_tool_status("running")
            message.rebuild_tool_display()
        app.agent.set_user_response(allowed, form.texts[0] if outcome == "sent" else "")

    form.on_close = answer
    open_form(app, None, form)


def close_form(app, outcome: str) -> None:
    """Close the form; ``"sent"`` answers the questions, ``"dismissed"``
    answers them as dismissed, ``"stopped"`` (the turn ended) answers nothing.
    The transcript record is drawn from the answered calls (``TranscriptWriter``),
    as on resume. A form with ``on_close`` (permission) hands it the outcome
    instead."""
    form, menu = app.question_form, app.question_menu
    if form is None:
        return
    app.question_form = app.question_menu = None
    menu.hide()
    if menu in app.input_component._own_menus:
        app.input_component._own_menus.remove(menu)
    app.input_component.placeholder = ""
    app.input_box.mark_changed()
    if form.on_close is not None:
        form.on_close(outcome)
    elif outcome != "stopped":
        app.agent.answer_questions(form.answers() if outcome == "sent" else None)
    app._update_action_strip()


def reserved_rows(app) -> int:
    """The history rows the open form would cover (``ChatScreen``'s reserved
    rows): its height, less the rows already between the history and the
    input line (the action line, the input box's top edge). 0 when closed."""
    menu = app.question_menu
    if app.question_form is None or menu is None:
        return 0
    input_line, box = app.input_component, app.input_box
    between = (input_line.y - box.y) + app.action_bar.get_preferred_height(box.width)
    return max(0, input_line.menu_rows(menu) - between)


def input_changed(app) -> None:
    """The input's text changed (``InputComponent.on_change``): typing takes
    the highlight off the options."""
    if app.question_form is not None:
        _refresh(app)


def _typing(app) -> bool:
    return bool(app.input_component.buffer.text.strip())


def _click(app) -> None:
    """A click on an option: like Enter on it (Space on a ``multiple`` one)."""
    form, menu = app.question_form, app.question_menu
    if form is None or form.on_send:
        return
    if form.confirming:
        form.confirm_index = menu.selected_index
        _confirm(app)
        return
    if not form.items[form.tab].options:
        return
    form.highlight[form.tab] = menu.selected_index
    if form.items[form.tab].multiple:
        form.toggle()
        _refresh(app)
    else:
        _enter(app)


def _confirm(app) -> None:
    form = app.question_form
    if form.confirm_index == 1:
        close_form(app, "dismissed")
        return
    form.confirming = False
    _refresh(app)


def _enter(app) -> None:
    form = app.question_form
    result = form.enter(app.input_component.buffer.expanded_text())
    if result in ("write", "pick"):
        app.flash_hint("type your answer first" if result == "write"
                       else "pick Allow or Deny (↑↓)")
        return
    app.input_component.clear()
    if result == "send":
        close_form(app, "sent")
    else:
        _refresh(app)


def handle_key(app, key: str) -> bool:
    """A key while the form is open and the input focused; True when used.

    ←/→ change question only on an empty input (otherwise they move the text
    cursor); a ``/`` line still runs as a command. Esc asks before
    dismissing; while it asks, only ↑↓, Enter and Esc do anything."""
    form = app.question_form
    text = app.input_component.buffer.text
    if form.confirming:
        if key == "\x1b":
            form.confirming = False
        elif key in ("\x1b[A", "\x1b[B"):
            form.move_option(1)
        elif key in ("\r", "\n"):
            _confirm(app)
            return True
        _refresh(app)
        return True
    if key == "\x1b":
        form.confirming, form.confirm_index = True, 0
    elif key in ("\t", "\x1b[Z") or (key in ("\x1b[C", "\x1b[D") and not text):
        form.move_tab(-1 if key in ("\x1b[Z", "\x1b[D") else 1)
    elif key in ("\x1b[A", "\x1b[B"):
        form.move_option(-1 if key == "\x1b[A" else 1)
    elif key == " " and not text and not form.on_send and form.items[form.tab].multiple:
        form.toggle()
    elif key in ("\r", "\n") and not text.startswith("/"):
        _enter(app)
        return True
    else:
        return False
    _refresh(app)
    return True


def _refresh(app) -> None:
    if app.question_form is not None:
        app.question_form.show(app.question_menu, _typing(app))
        app.question_menu.mark_changed()
        if app.compositor is not None:
            app.compositor.request_render()
    app._update_action_strip()
