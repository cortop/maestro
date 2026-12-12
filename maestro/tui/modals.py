"""Modal input dialogs (answer, command palette, create, inbox, confirm, schedule)."""
from __future__ import annotations

import json
from pathlib import Path
from typing import NamedTuple

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import (
    Button, Checkbox, Input, Label, OptionList, Select, SelectionList, Static, TextArea,
)
from textual.widgets.option_list import Option
from textual.widgets.selection_list import Selection

from .. import depgraph, dispatcher, fleet, gates, ops, schedule, store
from ..events import without_bodies
from ..providers import ollama as ollama_mod
from ..providers import pi as pi_mod
from ..statemachine import Phase


# Sentinel dismissal value meaning "accept the shown recommendation for every
# remaining question in the round that carries one" -- distinct from a normal
# typed-answer string (which is always non-empty, see on_input_submitted) or
# None (cancel), so the caller (`MaestroTUI._walk_questions`) can tell the three
# apart without a wrapper type.
_ACCEPT_ALL = object()


class _AcceptedRecommendation(str):
    """T-140: what `action_accept_recommendation` (Ctrl+R) dismisses with --
    a plain `str` subclass equal to the recommendation text, but
    distinguishable via `isinstance` from an identical TYPED answer (which
    dismisses as a bare `str`). Lets the caller (`MaestroTUI._walk_questions`)
    carry the accept marker onto the queued `ans` command only for a real
    Ctrl+R/Ctrl+G accept, never for a human who happened to type the same
    words as the recommendation."""


class _AnswerModal(ModalScreen):
    """Single-question input modal; dismisses with the answer string, `_ACCEPT_ALL`,
    or None on cancel."""

    BINDINGS = [
        ("escape", "cancel", "Cancel"),
        ("ctrl+s", "submit", "Submit"),
        ("ctrl+r", "accept_recommendation", "Accept recommendation"),
        ("ctrl+g", "accept_all_remaining", "Accept all remaining"),
    ]

    DEFAULT_CSS = """
    _AnswerModal {
        align: center middle;
    }
    #answer-dialog {
        width: 80%;
        max-height: 85%;
        border: solid $accent;
        padding: 1 2;
        background: $surface;
    }
    #spec-scroll {
        max-height: 12;
        border: solid $panel;
        margin-bottom: 1;
    }
    #question-scroll {
        max-height: 8;
        margin-bottom: 1;
    }
    #recommend-scroll {
        max-height: 4;
        margin-bottom: 1;
    }
    #answer-buttons {
        height: auto;
        align: right middle;
        margin-top: 1;
    }
    """

    def __init__(self, key: str, qid: str, position: int | None, total: int | None,
                 question_text: str, recommend: str | None, remaining: int, home: Path,
                 initial: str = "") -> None:
        super().__init__()
        self._initial = initial
        self._key = key
        self._qid = qid
        self._position = position
        self._total = total
        self._question_text = question_text
        self._recommend = recommend
        self._remaining = remaining
        self._home = home

    def compose(self) -> ComposeResult:
        header = f"[bold]{self._key}[/bold]"
        if self._position and self._total:
            header += f" — {self._position} of {self._total}"
        header += f" ({self._remaining} remaining)"
        spec_path = self._home / "tickets" / self._key / "spec.md"
        spec_text = spec_path.read_text() if spec_path.exists() else ""
        with Vertical(id="answer-dialog"):
            yield Label(header)
            if spec_text:
                yield Label("[dim]── Spec ──[/dim]")
                with VerticalScroll(id="spec-scroll"):
                    yield Static(spec_text, markup=False)
            yield Label("[dim]── Question ──[/dim]")
            with VerticalScroll(id="question-scroll"):
                yield Static(self._question_text, markup=False)
            if self._recommend:
                yield Label("[dim]── Recommended ──[/dim]")
                with VerticalScroll(id="recommend-scroll"):
                    yield Static(self._recommend, markup=False)
                yield Label(
                    "[dim]Ctrl+R accept this recommendation · "
                    "Ctrl+G accept all remaining recommendations[/dim]"
                )
            yield TextArea(self._initial, id="answer-input")
            with Horizontal(id="answer-buttons"):
                yield Button("Submit", id="answer-submit-button", variant="primary")
            yield Label("[dim]Enter → newline · Ctrl+S or button → submit · Esc → cancel[/dim]")

    def on_mount(self) -> None:
        self.query_one("#answer-input", TextArea).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "answer-submit-button":
            self.action_submit()

    def action_submit(self) -> None:
        text = self.query_one("#answer-input", TextArea).text.strip()
        if text:
            self.dismiss(text)

    def action_cancel(self) -> None:
        self.dismiss(None)

    def action_accept_recommendation(self) -> None:
        if not self._recommend:
            self.notify("No recommendation for this question", severity="warning")
            return
        self.dismiss(_AcceptedRecommendation(self._recommend))

    def action_accept_all_remaining(self) -> None:
        self.dismiss(_ACCEPT_ALL)


# Phase-aware command reference shown in _CmdModal.
_PHASE_COMMANDS: dict[str, list[tuple[str, str]]] = {
    Phase.DEGRADED.value: [
        ("retry", "re-enter ready"),
        ("discard", "drop this ticket permanently"),
    ],
    Phase.AWAITING_HUMAN.value: [
        ("ans <text>", "answer the only open question; several open → use `a`"),
        ("approve", "approve and advance"),
        ("yes", "shorthand approve"),
        ("no", "reject the plan"),
        ("reject", "reject and discard"),
        ("discard", "drop this ticket permanently"),
    ],
}
_DEFAULT_COMMANDS: list[tuple[str, str]] = [
    ("retry", "re-enter ready"),
    ("discard", "drop this ticket permanently"),
]


def _commands_for(phase: str) -> list[tuple[str, str]]:
    """The reference list `_CmdModal` shows for *phase*."""
    return _PHASE_COMMANDS.get(phase, _DEFAULT_COMMANDS)


class MenuRow(NamedTuple):
    """One row of the `m` action menu: what to show, which key it mirrors, the App
    action it runs, and (when not enabled) why it doesn't apply."""
    label: str
    hotkey: str
    action: str
    enabled: bool
    reason: str


# Pseudo-action for the proposal row: not an App action (DetailScreen's `p` is
# screen-local), so the app pushes ProposalScreen itself.
MENU_PROPOSAL = "menu_proposal"


def menu_actions(phase: str, *, open_questions: int, has_pr: bool, claim: bool,
                 has_acs: bool, has_proposal: bool, runner_editable: bool,
                 extras: tuple[tuple[str, str, str], ...] = ()) -> list[MenuRow]:
    """The `m` menu for a ticket: every human action, enabled or dimmed with a reason.

    Pure. Rows only name existing App actions (plus `MENU_PROPOSAL`), so the menu adds
    no write path of its own. *extras* are (label, hotkey, action) rows for actions
    other tickets add; the caller passes only those present on the App."""
    degraded = phase == Phase.DEGRADED.value
    no_q = "" if open_questions else "no open questions"
    only_degraded = "" if degraded else "only for degraded tickets"
    rows = [
        ("Answer", "a", "answer", no_q),
        ("Approve", "a", "answer_approve", no_q),
        ("Reject", "a", "answer_reject", no_q),
        ("Message", "i", "inbox_message", ""),
        ("Command", "c", "cmd", ""),
        ("Retry", "ctrl+r", "retry", only_degraded),
        ("Discard", "ctrl+d", "discard", only_degraded),
        ("Spec", "s", "show_spec", ""),
        ("Edit spec", "E", "edit_spec", ""),
        ("Logs", "l", "view_logs", ""),
        ("Inbox log", "I", "view_inbox", ""),
        ("Runner", "o", "runner", "" if runner_editable else "a session is live"),
        ("Add AC", "A", "add_ac", ""),
        ("Suggest ACs", "g", "suggest_acs", "spec already has ACs" if has_acs else ""),
        ("AC matrix", "v", "ac_matrix", ""),
        ("Post-QA", "Q", "trigger_post_qa", "" if has_pr else "no PR open"),
        ("Compact", "x", "compact", ""),
        ("Release claim", "z", "release", "" if claim else "no claim"),
        ("Detail", "enter", "focus_detail", ""),
        ("Deps", "D", "deps_panel", ""),
        ("Proposal", "p", MENU_PROPOSAL, "" if has_proposal else "no proposal.md"),
    ]
    out = [MenuRow(label, hk, act, not why, why) for label, hk, act, why in rows]
    out += [MenuRow(label, hk, act, True, "") for label, hk, act in extras]
    return out


class _ActionMenu(ModalScreen):
    """The `m` menu (T-178): an OptionList of `MenuRow`s titled `<KEY> · <phase>`.
    Dismisses with the chosen row (enabled or dimmed -- the app decides what a dimmed
    one does) or None on Esc. It writes nothing itself."""

    DEFAULT_CSS = """
    _ActionMenu {
        align: center middle;
    }
    #menu-dialog {
        width: 60;
        height: auto;
        max-height: 90%;
        border: solid $accent;
        padding: 1 2;
        background: $surface;
    }
    #menu-list { height: auto; max-height: 30; }
    """

    BINDINGS = [("escape", "cancel", "Cancel")]

    def __init__(self, key: str, phase: str, rows: list[MenuRow]) -> None:
        super().__init__()
        self._key = key
        self._phase = phase
        self.rows = rows
        self.title = f"{key} · {phase}"

    def compose(self) -> ComposeResult:
        with Vertical(id="menu-dialog"):
            yield Label(f"[bold]{self._key}[/bold] · {self._phase}", id="menu-title")
            yield OptionList(*[self._option(r) for r in self.rows], id="menu-list")
            yield Label("[dim]Enter runs the row · Esc closes[/dim]")

    @staticmethod
    def _option(row: MenuRow) -> Option:
        text = Text(f"{row.hotkey:<7} {row.label}")
        if not row.enabled:
            text.stylize("dim")
            text.append(f"  ({row.reason})", style="dim italic")
        return Option(text)

    def on_mount(self) -> None:
        self.query_one("#menu-list", OptionList).focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self.dismiss(self.rows[event.option_index])

    def action_cancel(self) -> None:
        self.dismiss(None)


class _CmdModal(ModalScreen):
    """Command palette modal; dismisses with (command, args_text) or None on cancel."""

    DEFAULT_CSS = """
    _CmdModal {
        align: center middle;
    }
    #cmd-dialog {
        width: 70%;
        border: solid $accent;
        padding: 1 2;
        background: $surface;
    }
    """

    BINDINGS = [("escape", "cancel", "Cancel")]

    def __init__(self, key: str, phase: str) -> None:
        super().__init__()
        self._key = key
        self._phase = phase

    def compose(self) -> ComposeResult:
        header = f"[bold]{self._key}[/bold] — {self._phase}"
        commands = _commands_for(self._phase)
        with Vertical(id="cmd-dialog"):
            yield Label(header)
            yield Label("[dim]── Commands ──[/dim]")
            for cmd, desc in commands:
                yield Label(
                    f"  [bold]{cmd}[/bold]  [dim]{desc}[/dim]",
                    classes="cmd-row",
                )
            yield Input(
                placeholder="command (e.g. retry, discard)  [Enter to send, Esc to cancel]",
                id="cmd-input",
            )
            yield Input(
                placeholder="args text (optional)",
                id="cmd-args",
            )

    def on_mount(self) -> None:
        self.query_one("#cmd-input", Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "cmd-input":
            self.query_one("#cmd-args", Input).focus()
            return
        # args field submitted — send
        self._submit()

    def _submit(self) -> None:
        command = self.query_one("#cmd-input", Input).value.strip()
        args_text = self.query_one("#cmd-args", Input).value.strip()
        if command:
            self.dismiss((command, args_text))
        else:
            self.dismiss(None)

    def action_cancel(self) -> None:
        self.dismiss(None)


class _AddAcModal(ModalScreen):
    """Type a new acceptance-criterion line for one ticket (T-112); dismisses
    with the typed text, or ``None`` on cancel/blank. Copies `_CmdModal`'s
    single-`Input`, minimalist shape (T-112 Q5: an AC is one checkbox line).
    All state mutation happens in the caller's `_on_dismiss` (via
    `ops.add_ac`) -- this modal only collects the text, it never touches the
    spec file itself."""

    DEFAULT_CSS = """
    _AddAcModal {
        align: center middle;
    }
    #add-ac-dialog {
        width: 70%;
        border: solid $accent;
        padding: 1 2;
        background: $surface;
    }
    """

    BINDINGS = [("escape", "cancel", "Cancel")]

    def __init__(self, key: str) -> None:
        super().__init__()
        self._key = key

    def compose(self) -> ComposeResult:
        with Vertical(id="add-ac-dialog"):
            yield Label(f"[bold]{self._key}[/bold] — add acceptance criterion")
            yield Input(
                placeholder="AC text, optionally ending '(test: ...)'/'(check: ...)'  "
                            "[Enter to send, Esc to cancel]",
                id="add-ac-input",
            )

    def on_mount(self) -> None:
        self.query_one("#add-ac-input", Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self._submit()

    def _submit(self) -> None:
        text = self.query_one("#add-ac-input", Input).value.strip()
        self.dismiss(text if text else None)

    def action_cancel(self) -> None:
        self.dismiss(None)


class _SuggestAcsModal(ModalScreen):
    """T-113: review a batch of Claude-drafted acceptance-criteria suggestions
    for one AC-less ticket, one checkbox per suggestion (all checked by
    default). Dismisses with the list of accepted (checked) suggestion
    strings on accept -- possibly empty, if the human unchecked every box --
    or ``None`` on cancel. Net-new shape: every other modal in this module
    collects a single value; this is the first multi-item selection, hence
    `Checkbox` (new import above) rather than an `Input`/`Select`.

    The caller (`MaestroTUI._open_suggest_acs_modal`) is the only place that
    writes -- one `ops.add_ac` call per accepted string. This modal never
    touches spec.md itself, same posture as every other modal here."""

    DEFAULT_CSS = """
    _SuggestAcsModal {
        align: center middle;
    }
    #suggest-acs-dialog {
        width: 80%;
        max-height: 85%;
        border: solid $accent;
        padding: 1 2;
        background: $surface;
    }
    #suggest-acs-scroll {
        max-height: 16;
        border: solid $panel;
        margin: 1 0;
    }
    #suggest-acs-buttons {
        height: auto;
        align: right middle;
    }
    """

    BINDINGS = [
        ("escape", "cancel", "Cancel"),
        ("ctrl+enter", "submit", "Submit"),
    ]

    def __init__(self, key: str, suggestions: list[str]) -> None:
        super().__init__()
        self._key = key
        self._suggestions = suggestions

    def compose(self) -> ComposeResult:
        with Vertical(id="suggest-acs-dialog"):
            yield Label(f"[bold]{self._key}[/bold] — suggested acceptance criteria")
            yield Label("[dim]Space toggles · Ctrl+Enter accepts checked · Esc cancels[/dim]")
            with VerticalScroll(id="suggest-acs-scroll"):
                for i, text in enumerate(self._suggestions):
                    yield Checkbox(text, value=True, id=f"suggest-ac-{i}")
            with Horizontal(id="suggest-acs-buttons"):
                yield Button("Accept checked", id="suggest-accept-button", variant="primary")
                yield Button("Cancel", id="suggest-cancel-button")

    def on_mount(self) -> None:
        checkboxes = self.query(Checkbox)
        if checkboxes:
            checkboxes.first().focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "suggest-accept-button":
            self._submit()
        elif event.button.id == "suggest-cancel-button":
            self.dismiss(None)

    def action_submit(self) -> None:
        self._submit()

    def action_cancel(self) -> None:
        self.dismiss(None)

    def _submit(self) -> None:
        accepted = [
            text for i, text in enumerate(self._suggestions)
            if self.query_one(f"#suggest-ac-{i}", Checkbox).value
        ]
        self.dismiss(accepted)


class _IntervalModal(ModalScreen):
    """Prompt for a dispatch interval (seconds) before calling fleet up.

    Blank means 300; a non-integer shows an inline error and keeps the modal open.
    """

    BINDINGS = [("escape", "cancel", "Cancel")]

    def compose(self) -> ComposeResult:
        with Vertical(id="answer-dialog"):
            yield Label("[bold]Fleet up[/bold] — set dispatch interval")
            yield Input(placeholder=f"Seconds (blank = 300; minimum {fleet.MIN_INTERVAL})",
                        id="interval-input")
            yield Label("", id="interval-error")

    def on_mount(self) -> None:
        self.query_one("#interval-input", Input).focus()

    def on_input_changed(self, event: Input.Changed) -> None:
        note = ""
        try:
            val = int(event.value.strip()) if event.value.strip() else None
        except ValueError:
            val = None
        if val is not None and val < fleet.MIN_INTERVAL:
            note = f"[yellow]will be clamped to {fleet.MIN_INTERVAL}s[/yellow]"
        self.query_one("#interval-error", Label).update(note)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        raw = event.value.strip()
        try:
            interval = int(raw) if raw else 300
        except ValueError:
            self.query_one("#interval-error", Label).update(
                f"[red]not an integer: {raw!r}[/red]")
            return
        self.dismiss(interval)

    def action_cancel(self) -> None:
        self.dismiss(None)


class _PauseModal(ModalScreen):
    """Pause the fleet: a duration (blank = until resumed, parsed by
    `schedule.parse_every`) and an optional reason. ``top_keys`` (FleetScreen only)
    lists the busiest keys of the last hour. Enter with both fields empty pauses
    at once. Dismisses with ``(seconds_or_None, reason_or_None)``, or None on cancel."""

    BINDINGS = [("escape", "cancel", "Cancel")]

    def __init__(self, top_keys: list[tuple[str, int]] | None = None) -> None:
        super().__init__()
        self._top_keys = top_keys or []

    def compose(self) -> ComposeResult:
        with Vertical(id="answer-dialog"):
            yield Label("[bold]Pause the fleet[/bold] — no new sessions spawn until resumed")
            if self._top_keys:
                yield Label("[dim]busiest last hour: "
                            + ", ".join(f"{k} ({n})" for k, n in self._top_keys) + "[/dim]")
            yield Input(placeholder="Duration (30m / 2h / 7d; blank = until resumed)",
                        id="pause-duration")
            yield Label("", id="pause-error")
            yield Input(placeholder="Reason (optional)", id="pause-reason")

    def on_mount(self) -> None:
        self.query_one("#pause-duration", Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        raw = self.query_one("#pause-duration", Input).value.strip()
        reason = self.query_one("#pause-reason", Input).value.strip()
        seconds = None
        if raw:
            try:
                seconds = schedule.parse_every(raw)
            except ValueError as e:
                self.query_one("#pause-error", Label).update(f"[red]{e}[/red]")
                self.query_one("#pause-duration", Input).focus()
                return
        self.query_one("#pause-error", Label).update("")
        if event.input.id == "pause-duration" and (raw or reason):
            self.query_one("#pause-reason", Input).focus()
            return
        self.dismiss((seconds, reason or None))

    def action_cancel(self) -> None:
        self.dismiss(None)


class _ImportLinearModal(ModalScreen):
    """T-103: prompt for a Linear issue URL or bare identifier; dismisses with
    the raw string (or None on cancel/blank). Parsing/minting itself happens
    in `ops.import_linear`, called by the app after dismissal -- this modal
    is just the input surface."""

    BINDINGS = [("escape", "cancel", "Cancel")]

    def compose(self) -> ComposeResult:
        with Vertical(id="answer-dialog"):
            yield Label("[bold]Import from Linear[/bold] — paste an issue URL or identifier")
            yield Input(placeholder="https://linear.app/<org>/issue/ENG-123/... or ENG-123",
                        id="import-linear-input")

    def on_mount(self) -> None:
        self.query_one("#import-linear-input", Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        raw = event.value.strip()
        self.dismiss(raw or None)

    def action_cancel(self) -> None:
        self.dismiss(None)


class _CreateModal(ModalScreen):
    """Multi-field form to queue a new ticket; dismisses with a result dict or None on cancel."""

    BINDINGS = [
        ("escape", "cancel", "Cancel"),
        ("ctrl+enter", "submit", "Submit"),
    ]

    _NEW_PREFIX = "(new)"

    def __init__(self, existing_prefixes: list[str] | None = None) -> None:
        super().__init__()
        self._prefixes = existing_prefixes or []

    def compose(self) -> ComposeResult:
        options = [(p, p) for p in self._prefixes] + [(self._NEW_PREFIX, self._NEW_PREFIX)]
        default_prefix = "M" if "M" in self._prefixes else Select.NULL
        with Vertical(id="create-dialog"):
            yield Label("[bold]New Ticket[/bold]")
            yield Label("Title [bold red]*[/bold red]")
            yield Input(placeholder="required", id="create-title")
            yield Label("Prefix [bold red]*[/bold red]")
            yield Select(options=options, id="create-prefix", allow_blank=False, value=default_prefix)
            yield Input(placeholder="new prefix, e.g. FEAT", id="create-prefix-new")
            yield Label("Kind")
            yield Select(options=[("implementation", "implementation"), ("research", "research")], id="create-kind", allow_blank=False, value="implementation")
            yield Label("Model")
            yield Input(placeholder="e.g. opus, sonnet (empty = config default)", id="create-model")
            yield Label("Effort")
            yield Input(placeholder="e.g. high, medium, low (empty = config default)", id="create-effort")
            yield Label("Priority")
            yield Input(value="3", id="create-priority")
            yield Label("Intent")
            yield TextArea(id="create-intent")
            yield Label("[dim]Tab/Enter → next · Ctrl+Enter → submit · Esc → cancel[/dim]")

    def on_mount(self) -> None:
        self.query_one("#create-title", Input).focus()
        # show new-prefix input only when (new) is the sole/initial selection
        self.query_one("#create-prefix-new", Input).display = not bool(self._prefixes)

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id == "create-prefix":
            is_new = (event.value == self._NEW_PREFIX)
            new_inp = self.query_one("#create-prefix-new", Input)
            new_inp.display = is_new
            if is_new:
                new_inp.focus()
        elif event.select.id == "create-kind":
            model_inp = self.query_one("#create-model", Input)
            effort_inp = self.query_one("#create-effort", Input)
            if event.value == "research":
                model_inp.value = "opus"
                effort_inp.value = "high"
            else:
                model_inp.value = ""
                effort_inp.value = ""

    def on_input_submitted(self, event: Input.Submitted) -> None:
        visible = [w for w in self.query(Input) if w.display]
        if event.input not in visible:
            return
        idx = visible.index(event.input)
        if idx < len(visible) - 1:
            visible[idx + 1].focus()
        else:
            self.query_one("#create-intent", TextArea).focus()

    def action_submit(self) -> None:
        self._submit()

    def action_cancel(self) -> None:
        self.dismiss(None)

    def _submit(self) -> None:
        title = self.query_one("#create-title", Input).value.strip()
        if not title:
            self.notify("Title is required", severity="warning")
            self.query_one("#create-title", Input).focus()
            return
        select = self.query_one("#create-prefix", Select)
        selected = select.value
        if selected is Select.NULL:
            self.notify("Select a prefix", severity="warning")
            return
        if selected == self._NEW_PREFIX:
            prefix = self.query_one("#create-prefix-new", Input).value.strip().upper()
            if not prefix:
                self.notify("Prefix name is required", severity="warning")
                self.query_one("#create-prefix-new", Input).focus()
                return
        else:
            prefix = str(selected)
        priority_str = self.query_one("#create-priority", Input).value.strip() or "3"
        intent_val = self.query_one("#create-intent", TextArea).text.strip() or None
        try:
            priority = int(priority_str)
        except ValueError:
            self.notify("Priority must be an integer", severity="warning")
            return
        kind_sel = self.query_one("#create-kind", Select)
        kind_val = str(kind_sel.value) if kind_sel.value is not Select.NULL else "implementation"
        model_val = self.query_one("#create-model", Input).value.strip() or None
        effort_val = self.query_one("#create-effort", Input).value.strip() or None
        self.dismiss({
            "title": title,
            "prefix": prefix,
            "priority": priority,
            "intent": intent_val,
            "kind": kind_val,
            "model": model_val,
            "effort": effort_val,
        })


class _TextViewModal(ModalScreen):
    """Read-only scrollable text viewer (review threads, CI timeline, diff); escape closes.
    Plain text, never markup, so a diff or a log excerpt can't be misparsed."""

    BINDINGS = [("escape", "close", "Close")]

    DEFAULT_CSS = """
    _TextViewModal {
        align: center middle;
    }
    #textview-dialog {
        width: 90%;
        height: 85%;
        border: solid $accent;
        padding: 1 2;
        background: $surface;
    }
    """

    def __init__(self, title: str, text: str) -> None:
        super().__init__()
        self._title = title
        self.text = text

    def compose(self) -> ComposeResult:
        with Vertical(id="textview-dialog"):
            yield Label(f"[bold]{self._title}[/bold]  [dim](escape closes)[/dim]")
            with VerticalScroll():
                yield Static(self.text, id="textview-body", markup=False)

    def action_close(self) -> None:
        self.dismiss(None)


class _InboxModal(ModalScreen):
    """Free-form inbox message compose modal; dismisses with the message string or None on cancel."""

    BINDINGS = [("escape", "cancel", "Cancel")]

    DEFAULT_CSS = """
    _InboxModal {
        align: center middle;
    }
    #inbox-dialog {
        width: 70%;
        border: solid $accent;
        padding: 1 2;
        background: $surface;
    }
    """

    def __init__(self, key: str, initial: str = "", *, title: str = "send to inbox",
                 hint: str = "Message will be queued for the next reconciler sweep.",
                 placeholder: str = "Message (Enter to send, Esc to cancel)") -> None:
        super().__init__()
        self._key = key
        self._initial = initial
        self._title = title
        self._hint = hint
        self._placeholder = placeholder

    def compose(self) -> ComposeResult:
        with Vertical(id="inbox-dialog"):
            head = f"[bold]{self._key}[/bold] — " if self._key else ""
            yield Label(f"{head}{self._title}")
            yield Label(f"[dim]{self._hint}[/dim]")
            yield Input(value=self._initial, placeholder=self._placeholder, id="inbox-input")

    def on_mount(self) -> None:
        self.query_one("#inbox-input", Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        text = event.value.strip()
        if text:
            self.dismiss(text)

    def action_cancel(self) -> None:
        self.dismiss(None)


class _DirectionModal(ModalScreen):
    """Prompt for a research direction; dismisses with the text, or None on cancel/empty."""

    BINDINGS = [("escape", "cancel", "Cancel")]

    DEFAULT_CSS = """
    _DirectionModal { align: center middle; }
    #direction-dialog { width: 70%; border: solid $accent; padding: 1 2; background: $surface; }
    """

    def __init__(self, key: str) -> None:
        super().__init__()
        self._key = key

    def compose(self) -> ComposeResult:
        with Vertical(id="direction-dialog"):
            yield Label(f"[bold]{self._key}[/bold] — what should the next research round cover?")
            yield Input(placeholder="Direction (Enter to send, Esc to cancel)", id="direction-input")

    def on_mount(self) -> None:
        self.query_one("#direction-input", Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        text = event.value.strip()
        if text:
            self.dismiss(text)

    def action_cancel(self) -> None:
        self.dismiss(None)


class HoldModal(ModalScreen):
    """Hold one ticket: a duration (blank = until released, parsed by
    `schedule.parse_every`) and an optional reason. Dismisses with
    ``(until_seconds_or_None, reason_or_None)``, or None on cancel."""

    BINDINGS = [("escape", "cancel", "Cancel")]

    def __init__(self, key: str) -> None:
        super().__init__()
        self._key = key

    def compose(self) -> ComposeResult:
        with Vertical(id="answer-dialog"):
            yield Label(f"[bold]Hold {self._key}[/bold] — the dispatcher will not spawn it")
            yield Input(placeholder="Duration (30m / 2h / 7d; blank = until released)",
                        id="hold-duration")
            yield Label("", id="hold-error")
            yield Input(placeholder="Reason (optional)", id="hold-reason")

    def on_mount(self) -> None:
        self.query_one("#hold-duration", Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "hold-duration":
            self.query_one("#hold-reason", Input).focus()
            return
        raw = self.query_one("#hold-duration", Input).value.strip()
        seconds = None
        if raw:
            try:
                seconds = schedule.parse_every(raw)
            except ValueError as e:
                self.query_one("#hold-error", Label).update(f"[red]{e}[/red]")
                self.query_one("#hold-duration", Input).focus()
                return
        reason = self.query_one("#hold-reason", Input).value.strip()
        self.dismiss((seconds, reason or None))

    def action_cancel(self) -> None:
        self.dismiss(None)


class _AcEvidenceModal(ModalScreen):
    """Read-only full evidence for one AC row (T-167): self-attestation, both
    QA evidence strings and the captured check. Escape closes it."""

    BINDINGS = [("escape", "close", "Close")]

    DEFAULT_CSS = """
    _AcEvidenceModal { align: center middle; }
    #ac-evidence-dialog {
        width: 80%; height: 80%; border: solid $accent; padding: 1 2; background: $surface;
    }
    """

    def __init__(self, title: str, body: str) -> None:
        super().__init__()
        self._title = title
        self._body = body

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="ac-evidence-dialog"):
            yield Static(Text(self._title, style="bold"))
            yield Static(Text(self._body))

    def action_close(self) -> None:
        self.dismiss(None)


class _ConfirmModal(ModalScreen):
    """Confirmation modal that defaults to No; dismisses True on confirm, False on cancel.

    Default mode shows [Cancel] [Confirm] buttons with Cancel focused (``default=True``
    focuses Confirm instead) and no Input, so a bare ``y`` / ``n`` reaches ``on_key``.
    ``require=<text>`` adds an Input and keeps Confirm disabled until the stripped text
    equals ``require`` exactly -- for irreversible actions.
    """

    BINDINGS = [("escape", "cancel", "Cancel")]

    DEFAULT_CSS = """
    _ConfirmModal #confirm-input.mismatch { border: tall red; }
    _ConfirmModal #confirm-buttons { height: auto; margin-top: 1; }
    """

    def __init__(self, message: str, *, default: bool = False, require: str | None = None) -> None:
        super().__init__()
        self._message = message
        self._default = default
        self._require = require

    def compose(self) -> ComposeResult:
        with Vertical(id="answer-dialog"):
            yield Label(self._message)
            if self._require is not None:
                yield Label(f"[dim]Type [bold]{self._require}[/bold] to enable Confirm · Esc → cancel[/dim]")
                yield Input(placeholder=self._require, id="confirm-input", classes="mismatch")
            else:
                yield Label("[dim]y → confirm · n / Esc → cancel · Tab + Enter picks a button[/dim]")
            with Horizontal(id="confirm-buttons"):
                yield Button("Cancel", id="confirm-cancel")
                yield Button("Confirm", id="confirm-ok", variant="error",
                             disabled=self._require is not None)

    def on_mount(self) -> None:
        if self._require is not None:
            self.query_one("#confirm-input", Input).focus()
        else:
            self.query_one("#confirm-ok" if self._default else "#confirm-cancel", Button).focus()

    def _matches(self, value: str) -> bool:
        return self._require is not None and value.strip() == self._require

    def on_input_changed(self, event: Input.Changed) -> None:
        ok = self._matches(event.value)
        self.query_one("#confirm-ok", Button).disabled = not ok
        event.input.set_class(not ok, "mismatch")

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if self._matches(event.value):
            self.dismiss(True)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "confirm-ok")

    def on_key(self, event) -> None:
        if self._require is not None:
            return
        if event.key in ("y", "n"):
            # Stop the key here: an unstopped `n` would fall through to the app's
            # own `n` (new-ticket) binding once the modal is dismissed.
            event.stop()
            event.prevent_default()
            self.dismiss(event.key == "y")

    def action_cancel(self) -> None:
        self.dismiss(False)


class _StopModal(ModalScreen):
    """T-176: confirm stopping one live session; Cancel is focused, so a bare Enter is a no-op.

    Dismisses ``(True, note_and_nudge)`` on Stop, ``None`` on Cancel / Esc.
    """

    BINDINGS = [("escape", "cancel", "Cancel")]

    DEFAULT_CSS = """
    _StopModal #stop-buttons { height: auto; margin-top: 1; }
    """

    def __init__(self, key: str, *, pid, age_s, verdict: str, silence_s) -> None:
        super().__init__()
        self._key, self._pid, self._verdict = key, pid, verdict
        self._age = "—" if age_s is None else f"{age_s}s"
        self._silence = "—" if silence_s is None else f"{silence_s}s"

    def compose(self) -> ComposeResult:
        with Vertical(id="answer-dialog"):
            yield Label(f"Stop the live session for [bold]{self._key}[/bold]? (SIGTERM, no Failed event)")
            yield Label(f"pid {self._pid} · age {self._age} · verdict {self._verdict} · silent {self._silence}")
            yield Checkbox("Note the stop in the inbox and nudge", value=False, id="stop-nudge")
            with Horizontal(id="stop-buttons"):
                yield Button("Cancel", id="stop-cancel")
                yield Button("Stop", id="stop-ok", variant="error")

    def on_mount(self) -> None:
        self.query_one("#stop-cancel", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "stop-ok":
            self.dismiss((True, self.query_one("#stop-nudge", Checkbox).value))
        else:
            self.dismiss(None)

    def action_cancel(self) -> None:
        self.dismiss(None)


class _SessionPickModal(ModalScreen):
    """Pick one captured session (newest first); dismisses with its index in *labels*, None on cancel."""

    BINDINGS = [("escape", "cancel", "Cancel")]

    def __init__(self, labels: list[str]) -> None:
        super().__init__()
        self._labels = labels

    def compose(self) -> ComposeResult:
        with Vertical(id="answer-dialog"):
            yield Label("Pick a session")
            yield OptionList(*[Text(label) for label in self._labels], id="session-pick")

    def on_mount(self) -> None:
        self.query_one("#session-pick", OptionList).focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(event.option_index)

    def action_cancel(self) -> None:
        self.dismiss(None)


class _TicketPickModal(ModalScreen):
    """Pick one ticket from titled groups (shared ticket picker); dismisses with its key, None on cancel."""

    BINDINGS = [("escape", "cancel", "Cancel")]

    def __init__(self, title: str, groups: list[tuple[str, list[tuple[str, str]]]]) -> None:
        super().__init__()
        self._title = title
        self._groups = groups

    def compose(self) -> ComposeResult:
        options: list[Option] = []
        for heading, entries in self._groups:
            options.append(Option(Text(heading, style="bold"), disabled=True))
            options.extend(Option(Text.from_markup(label), id=key) for key, label in entries)
        with Vertical(id="answer-dialog"):
            yield Label(self._title)
            yield OptionList(*options, id="ticket-pick")

    def on_mount(self) -> None:
        picker = self.query_one("#ticket-pick", OptionList)
        picker.focus()
        picker.action_first()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(event.option.id)

    def action_cancel(self) -> None:
        self.dismiss(None)


class _ScheduleModal(ModalScreen):
    """Add/edit form for one `[[scheduled]]` task; dismisses with a result dict or None."""

    BINDINGS = [
        ("escape", "cancel", "Cancel"),
        ("ctrl+enter", "submit", "Submit"),
    ]

    def __init__(self, existing: dict | None = None) -> None:
        super().__init__()
        self._existing = existing or {}

    def compose(self) -> ComposeResult:
        t = self._existing
        with Vertical(id="schedule-dialog"):
            yield Label("[bold]Scheduled task[/bold]")
            yield Label("Name [bold red]*[/bold red]")
            yield Input(value=t.get("name", ""), placeholder="required, stable id", id="sched-name")
            yield Label("Title (optional; falls back to name)")
            yield Input(value=t.get("title") or "", placeholder="e.g. Morning PR digest", id="sched-title")
            yield Label("Prompt [bold red]*[/bold red]")
            yield TextArea(t.get("prompt", ""), id="sched-prompt")
            yield Label("Every (e.g. 30m / 6h / 24h / seconds) -- exactly one of Every/Cron")
            yield Input(value=str(t.get("every") or ""), placeholder="30m", id="sched-every")
            yield Label("Cron (5-field, e.g. '0 9 * * 1') -- exactly one of Every/Cron")
            yield Input(value=t.get("cron") or "", placeholder="0 9 * * 1", id="sched-cron")
            yield Label("Timezone (IANA, e.g. America/New_York; default UTC; only used by Cron)")
            yield Input(value=t.get("tz") or "", placeholder="UTC", id="sched-tz")
            yield Label("Repo (optional; must match a [repos.<name>] table)")
            yield Input(value=t.get("repo") or "", placeholder="e.g. alpha", id="sched-repo")
            yield Label("Kind")
            yield Select(options=[("implementation", "implementation"), ("research", "research")],
                        id="sched-kind", allow_blank=False, value=t.get("kind", "implementation"))
            yield Label("Priority")
            yield Input(value=str(t.get("priority", 3)), id="sched-priority")
            yield Label("Prefix (minted keys become PREFIX-1, PREFIX-2, …)")
            yield Input(value=t.get("prefix") or "", placeholder="e.g. S", id="sched-prefix")
            yield Label("Enabled")
            yield Select(options=[("true", "true"), ("false", "false")],
                        id="sched-enabled", allow_blank=False,
                        value="true" if t.get("enabled", True) else "false")
            yield Label("[dim]Tab/Enter → next · Ctrl+Enter → submit · Esc → cancel[/dim]")

    def on_mount(self) -> None:
        self.query_one("#sched-name", Input).focus()

    def action_submit(self) -> None:
        self._submit()

    def action_cancel(self) -> None:
        self.dismiss(None)

    def _submit(self) -> None:
        name = self.query_one("#sched-name", Input).value.strip()
        if not name:
            self.notify("Name is required", severity="warning")
            self.query_one("#sched-name", Input).focus()
            return
        prompt = self.query_one("#sched-prompt", TextArea).text.strip()
        if not prompt:
            self.notify("Prompt is required", severity="warning")
            return
        every = self.query_one("#sched-every", Input).value.strip()
        cron = self.query_one("#sched-cron", Input).value.strip()
        if bool(every) == bool(cron):
            self.notify("Exactly one of Every or Cron is required", severity="warning")
            return
        if every:
            try:
                schedule.parse_every(every)
            except ValueError:
                self.notify("Every must look like 30m / 6h / 24h / seconds", severity="warning")
                return
        else:
            try:
                schedule.parse_cron(cron)
            except ValueError as e:
                self.notify(f"Cron: {e}", severity="warning")
                return
        tz = self.query_one("#sched-tz", Input).value.strip() or None
        if tz:
            try:
                schedule.resolve_tz(tz)
            except ValueError as e:
                self.notify(str(e), severity="warning")
                return
        try:
            priority = int(self.query_one("#sched-priority", Input).value.strip() or "3")
        except ValueError:
            self.notify("Priority must be an integer", severity="warning")
            return
        kind_sel = self.query_one("#sched-kind", Select)
        kind = str(kind_sel.value) if kind_sel.value is not Select.NULL else "implementation"
        prefix = self.query_one("#sched-prefix", Input).value.strip() or None
        enabled_sel = self.query_one("#sched-enabled", Select)
        enabled = str(enabled_sel.value) == "true"
        title = self.query_one("#sched-title", Input).value.strip() or None
        repo = self.query_one("#sched-repo", Input).value.strip() or None
        self.dismiss({
            "name": name, "prompt": prompt, "every": every or None, "cron": cron or None,
            "tz": tz, "kind": kind,
            "priority": priority, "prefix": prefix,
            "enabled": enabled, "title": title, "repo": repo,
        })


class _RunnerModal(ModalScreen):
    """Edit one ticket's `runner:`/`runner_model:` spec front-matter (UX-2);
    dismisses with ``{"runner", "runner_model"}`` or ``None`` on cancel. Copies
    `_ScheduleModal`'s "edit an existing record" shape and
    `_CreateModal.on_select_changed`'s kind -> field reshape. All state
    mutation happens in the caller's `_on_dismiss` (via `ops.set_runner`) --
    this modal only collects the two values, it never touches the spec file
    itself.

    T-61 (PI-9): three runner kinds now, each with its own model catalogue --
    claude has none of its own (the field stays sourced from ollama's for a
    claude-runner ticket too, a pre-existing quirk this ticket doesn't
    change: the label already says "only meaningful for a non-claude
    runner"), opencode's is `providers.ollama`, pi's is `providers.pi`.
    Selecting a runner-kind reshapes `#runner-model` to that kind's own
    catalogue (`_reshape_model_field`) -- a `Select` when the catalogue is
    reachable, an `Input` fallback otherwise, same shape either kind uses."""

    BINDINGS = [
        ("escape", "cancel", "Cancel"),
        ("ctrl+enter", "submit", "Submit"),
    ]

    # UX-1's known runner names (`maestro runners`) -- "claude" is always
    # available; anything else is opt-in via the board's `runner_enabled`.
    _RUNNER_OPTIONS = [("claude", "claude"), ("opencode", "opencode"), ("pi", "pi")]

    def __init__(self, key: str, runner: str | None, runner_model: str | None,
                home: Path | None = None) -> None:
        super().__init__()
        self._key = key
        self._runner = runner or "claude"
        self._runner_model = runner_model or ""
        # `home` resolves pi's own agent dir (`store.pi_agent_dir`) for its
        # catalogue probe -- optional so a caller that never shows a pi
        # ticket (or a test exercising claude/opencode only) doesn't need one.
        self._home = home
        # UX-1's model catalogue (`ollama_mod.fetch_models`) -- fetched once,
        # up front, so both `compose` and `on_select_changed` decide the model
        # field's shape off the same result. Never raises (see ollama.py); a
        # down/unreachable daemon just means an empty catalogue, handled below.
        self._models, self._daemon_reason = ollama_mod.fetch_models()
        # pi's own catalogue is fetched lazily (`_fetch_pi_models`) -- a
        # subprocess probe, unlike ollama's cheap 2s-timeout HTTP call, so it
        # must never run for a modal that never shows a pi-kind selection.
        self._pi_models: list[dict] | None = None
        self._pi_reason: str | None = None
        self._pi_fetched = False

    def _fetch_pi_models(self) -> None:
        if self._pi_fetched:
            return
        pi_agent_dir = store.pi_agent_dir(self._home) if self._home is not None else None
        self._pi_models, self._pi_reason = pi_mod.fetch_models(pi_agent_dir)
        self._pi_fetched = True

    def _catalogue(self, runner: str) -> tuple[list[dict] | None, str | None, list[str]]:
        """``(models, reason, names)`` for *runner*'s own model field -- pi's
        catalogue for a pi selection, ollama's for anything else."""
        if runner == "pi":
            self._fetch_pi_models()
            models, reason = self._pi_models, self._pi_reason
            names = pi_mod.model_names(models) if models else []
        else:
            models, reason = self._models, self._daemon_reason
            names = ollama_mod.model_names(models, tool_capable_only=True) if models else []
        return models, reason, names

    def _model_field_widget(self, runner: str, current: str | None) -> Input | Select:
        models, _reason, names = self._catalogue(runner)
        if models is not None:
            model_options = [(m, m) for m in names]
            default = current if current in dict(model_options) else Select.NULL
            return Select(options=model_options, id="runner-model", allow_blank=True, value=default)
        return Input(value=current or "",
                    placeholder="model name (daemon unreachable)", id="runner-model")

    def compose(self) -> ComposeResult:
        with Vertical(id="runner-dialog"):
            yield Label(f"[bold]{self._key}[/bold] — runner")
            yield Label("Runner")
            yield Select(options=self._RUNNER_OPTIONS, id="runner-kind",
                        allow_blank=False, value=self._runner)
            yield Label("Model (optional; only meaningful for a non-claude runner)")
            yield self._model_field_widget(self._runner, self._runner_model or None)
            yield Label("[dim]Tab/Enter → next · Ctrl+Enter → submit · Esc → cancel[/dim]", id="runner-hint")

    def on_mount(self) -> None:
        models, reason, _names = self._catalogue(self._runner)
        if models is None:
            source = "pi" if self._runner == "pi" else "ollama daemon"
            self.notify(
                f"{source} unreachable ({reason}) -- "
                "type a model name manually", severity="warning",
            )
        self.query_one("#runner-kind", Select).focus()

    async def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id != "runner-kind":
            return
        await self._reshape_model_field(str(event.value))

    async def _reshape_model_field(self, runner: str) -> None:
        """Rebuild `#runner-model` for *runner*'s own catalogue. A
        runner_model override is only ever meaningful for a non-claude
        runner (`ops.set_runner` only validates/warns on it then), so
        `claude` just clears whatever the field holds -- same as before T-61.
        `opencode`/`pi` reshape the field to that kind's own catalogue
        (`_catalogue`), carrying over the current value where it's still a
        valid choice under the new one.

        Async (Textual awaits a coroutine message handler same as a plain
        one): swapping the field's WIDGET TYPE (`Select` <-> `Input`, needed
        whenever reachability differs between the two kinds) must `remove()`
        the old widget and `await` that completion before `mount()`-ing the
        new one under the same id -- `mount()` registers the new widget's id
        synchronously, while `remove()` only schedules the old one's
        deregistration, so an un-awaited remove immediately followed by a
        mount raises `DuplicateIds`."""
        old = self.query_one("#runner-model")
        if isinstance(old, Select):
            current = None if old.value is Select.NULL else str(old.value)
        else:
            current = old.value.strip() or None
        if runner == "claude":
            if isinstance(old, Select):
                old.value = Select.NULL
            else:
                old.value = ""
            return
        models, reason, names = self._catalogue(runner)
        if models is None:
            source = "pi" if runner == "pi" else "ollama daemon"
            self.notify(f"{source} unreachable ({reason}) -- type a model name manually",
                       severity="warning")
        if isinstance(old, Select) and models is not None:
            model_options = [(m, m) for m in names]
            old.set_options(model_options)
            old.value = current if current in dict(model_options) else Select.NULL
            return
        if isinstance(old, Input) and models is None:
            return  # already the right shape -- keep whatever's typed
        new_widget = self._model_field_widget(runner, current)
        hint = self.query_one("#runner-hint")
        await old.remove()
        await self.query_one("#runner-dialog").mount(new_widget, before=hint)

    def action_submit(self) -> None:
        self._submit()

    def action_cancel(self) -> None:
        self.dismiss(None)

    def _submit(self) -> None:
        # runner-kind has allow_blank=False, so .value is always a real option.
        runner = str(self.query_one("#runner-kind", Select).value)
        model_widget = self.query_one("#runner-model")
        if isinstance(model_widget, Select):
            runner_model = None if model_widget.value is Select.NULL else str(model_widget.value)
        else:
            runner_model = model_widget.value.strip() or None
        self.dismiss({"runner": runner, "runner_model": runner_model})


class _EventPayloadModal(ModalScreen):
    """Read-only view of one event's full JSON (markup off: payloads contain ``[``);
    ``c`` copies it to the clipboard, Esc closes."""

    BINDINGS = [
        ("escape", "close", "Close"),
        ("c", "copy", "Copy JSON"),
    ]

    DEFAULT_CSS = """
    _EventPayloadModal { align: center middle; }
    _EventPayloadModal #payload-dialog { width: 90%; height: 85%; border: solid $accent;
                                         padding: 1 2; background: $surface; }
    _EventPayloadModal #payload-scroll { height: 1fr; }
    """

    def __init__(self, event: dict) -> None:
        super().__init__()
        self._event = event
        self._text = json.dumps(without_bodies(event), indent=2, default=str)

    def compose(self) -> ComposeResult:
        with Vertical(id="payload-dialog"):
            yield Label(f"Event #{self._event.get('seq', '?')} {self._event.get('type', '')}"
                        "  [c] copy · [Esc] close", markup=False)
            with VerticalScroll(id="payload-scroll"):
                yield Static(self._text, id="payload-json", markup=False)

    def action_close(self) -> None:
        self.dismiss(None)

    def action_copy(self) -> None:
        self.app.copy_to_clipboard(self._text)
        self.notify("Event JSON copied")


class _SpecFieldsModal(ModalScreen):
    """Edit one ticket's spec `priority:`/`dependsOn:` (T-179). Dismisses with
    ``{"priority": int | None, "depends_on": list[str]}`` or ``None`` on
    cancel; the caller saves through `ops.set_spec_fields`. The picker lists
    open tickets (`depgraph.build`); current deps that are done/archived are
    shown read-only as "kept" and always carried into ``depends_on`` so a
    priority-only save never drops them silently."""

    BINDINGS = [
        ("escape", "cancel", "Cancel"),
        ("ctrl+s", "submit", "Save"),
    ]

    def __init__(self, key: str, home: Path) -> None:
        super().__init__()
        self._key = key
        self._home = home
        spec_file = store.spec_path(home, key)
        text = spec_file.read_text(encoding="utf-8") if spec_file.exists() else ""
        current = dispatcher.parse_depends_on(text)
        self._dep_graph = depgraph.load(home)
        nodes = depgraph.build(home).nodes
        self._dep_choices = [(k, f"{k} ({n.phase}) {n.title}") for k, n in
                         sorted(nodes.items(), key=lambda kv: dispatcher.split_key(kv[0]))
                         if k != key]
        open_keys = {k for k, _ in self._dep_choices}
        self._kept = [d for d in current if d not in open_keys]
        self._dep_nodes = nodes
        self._selected: set[str] = {d for d in current if d in open_keys}
        self._priority = gates.parse_spec_overrides(text).get("priority")
        self._cycle: list[str] | None = None

    def compose(self) -> ComposeResult:
        with Vertical(id="spec-fields-dialog"):
            yield Label(f"[bold]{self._key}[/bold] — priority / dependsOn")
            yield Input(value="" if self._priority is None else str(self._priority),
                        placeholder="Priority (integer >= 0)", id="spec-priority")
            yield Label("", id="spec-priority-error")
            yield Input(placeholder="Filter tickets", id="spec-filter")
            yield SelectionList[str](*self._selections(""), id="spec-deps")
            yield Label("", id="spec-kept")
            yield Label("", id="spec-preview")
            yield Label("[dim]Ctrl+S → save · Esc → cancel[/dim]")

    def _selections(self, needle: str) -> list[Selection]:
        needle = needle.lower()
        return [Selection(label, k, k in self._selected)
                for k, label in self._dep_choices if needle in label.lower()]

    def on_mount(self) -> None:
        self.query_one("#spec-priority", Input).focus()
        if self._kept:
            done = ", ".join(f"{d} ({self._dep_nodes[d].phase if d in self._dep_nodes else 'done'})"
                             for d in self._kept)
            self.query_one("#spec-kept", Label).update(f"kept: {done}")
        self._refresh_preview()

    def _deps(self) -> list[str]:
        return self._kept + sorted(self._selected, key=dispatcher.split_key)

    def _refresh_preview(self) -> None:
        graph = dict(self._dep_graph)
        graph[self._key] = self._deps()
        self._cycle = ops._dep_cycle_through(graph, self._key)
        blockers = [f"{d} ({self._dep_nodes[d].phase})" for d in self._deps() if d in self._dep_nodes]
        lines = []
        if blockers:
            lines.append("blockers: " + ", ".join(blockers))
        if self._cycle:
            lines.append("[red]CYCLE: " + " → ".join(self._cycle) + "[/red]")
        lines.append(f"saving wakes {self._key} (spec-changed, bypasses floor)")
        self.query_one("#spec-preview", Label).update("\n".join(lines))

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "spec-filter":
            sel = self.query_one("#spec-deps", SelectionList)
            sel.clear_options()
            sel.add_options(self._selections(event.value.strip()))
            self._refresh_preview()
        elif event.input.id == "spec-priority":
            self._priority_value()

    def on_selection_list_selected_changed(self, event) -> None:
        visible = {o.value for o in self._visible_options()}
        self._selected = (self._selected - visible) | set(event.selection_list.selected)
        self._refresh_preview()

    def _visible_options(self):
        sel = self.query_one("#spec-deps", SelectionList)
        return [sel.get_option_at_index(i) for i in range(sel.option_count)]

    def _priority_value(self) -> tuple[bool, int | None]:
        """``(ok, value)``; blank means "leave priority alone"."""
        raw = self.query_one("#spec-priority", Input).value.strip()
        err = self.query_one("#spec-priority-error", Label)
        if not raw:
            err.update("")
            return True, None
        try:
            value = int(raw)
        except ValueError:
            value = -1
        if value < 0:
            err.update("[red]priority must be an integer >= 0[/red]")
            return False, None
        err.update("")
        return True, value

    def action_submit(self) -> None:
        ok, priority = self._priority_value()
        if not ok or self._cycle:
            return
        self.dismiss({"priority": priority, "depends_on": self._deps()})

    def action_cancel(self) -> None:
        self.dismiss(None)


class _CheckModal(ModalScreen):
    """T-170: one doctor check -- its full dict as JSON (markup off) plus the remedies that apply.

    *remedies* is ``[(remedy, key, label)]``, built by FleetScreen; *notes* are lines explaining
    why a key offers none. Dismisses with ``(remedy, key)`` for the chosen option, or None."""

    BINDINGS = [("escape", "close", "Close")]

    DEFAULT_CSS = """
    _CheckModal { align: center middle; }
    _CheckModal #check-dialog { width: 90%; height: 85%; border: solid $accent;
                                padding: 1 2; background: $surface; }
    _CheckModal #check-scroll { height: 1fr; }
    _CheckModal #check-remedies { height: auto; max-height: 10; }
    """

    def __init__(self, check: dict, remedies: list[tuple[str, str | None, str]],
                 notes: list[str] | None = None) -> None:
        super().__init__()
        self._check = check
        self._remedies = remedies
        self._notes = notes or []

    def compose(self) -> ComposeResult:
        c = self._check
        with Vertical(id="check-dialog"):
            yield Label(f"{c.get('name')} · {c.get('status')}  [Enter] run remedy · [Esc] close",
                        markup=False)
            with VerticalScroll(id="check-scroll"):
                yield Static(json.dumps(c, indent=2, default=str), id="check-json", markup=False)
            for note in self._notes:
                yield Label(note, markup=False)
            if self._remedies:
                yield OptionList(
                    *(Option(Text(label), id=f"{remedy}|{key or ''}")
                      for remedy, key, label in self._remedies),
                    id="check-remedies")

    def on_mount(self) -> None:
        if self._remedies:
            picker = self.query_one("#check-remedies", OptionList)
            picker.focus()
            picker.action_first()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        remedy, _, key = str(event.option.id).partition("|")
        self.dismiss((remedy, key or None))

    def action_close(self) -> None:
        self.dismiss(None)
