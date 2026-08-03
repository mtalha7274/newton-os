"""Full-screen Textual interface.

Same daemon, different skin: `TuiUI` implements the UI interface the agent and
the safety gate already talk to, so nothing below this file knows the TUI
exists. No decoration — the interest comes from real telemetry and real
commands.
"""

from __future__ import annotations

import os
import threading
from typing import Any

from rich.markup import escape
from textual import work
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label, RichLog, Static

from daemon import __version__, audit
from daemon.repl import Commands
from daemon.tools.system import disks, machine_facts, memory_gb

REFRESH_SECONDS = 5.0


class ConfirmScreen(ModalScreen[bool]):
    """The typed-confirmation gate, as a modal. Same rule: only 'y' runs it."""

    BINDINGS = [("escape", "deny", "cancel")]

    def __init__(self, command: str, reason: str, why: str) -> None:
        super().__init__()
        self.command = command
        self.reason = reason
        self.why = why

    def compose(self) -> ComposeResult:
        with Vertical(id="confirm-box"):
            yield Label(f"DESTRUCTIVE — {self.why}", id="confirm-title")
            yield Static(self.command, id="confirm-command")
            if self.reason:
                yield Label(self.reason, id="confirm-reason")
            yield Label("type y to confirm")
            yield Input(placeholder="y", id="confirm-input")
            with Horizontal():
                yield Button("Run", variant="error", id="confirm-run")
                yield Button("Cancel", variant="primary", id="confirm-cancel")

    def on_mount(self) -> None:
        self.query_one("#confirm-input", Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value.strip() == "y")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "confirm-run")

    def action_deny(self) -> None:
        self.dismiss(False)


class TuiUI:
    """The UI interface, rendered into the Textual app.

    The agent runs on a worker thread, so every method here hops back to the
    event loop before touching a widget.
    """

    def __init__(self, app: "AiOsApp") -> None:
        self.app = app

    def _write(self, markup: str) -> None:
        self.app.call_from_thread(self.app.write_line, markup)

    def prompt(self) -> str:  # the Input widget drives the loop instead
        raise NotImplementedError("the TUI reads input through its Input widget")

    def stream_text(self, delta: str) -> None:
        self.app.call_from_thread(self.app.stream_delta, delta)

    def end_stream(self) -> None:
        self.app.call_from_thread(self.app.end_stream)

    def show_action(self, command: str, reason: str, risk: str, *, dim: bool = False) -> None:
        style = "dim" if dim else "yellow"
        self._write(f"  [{style}]$ {escape(command)}[/]")
        if reason and not dim:
            self._write(f"  [dim]{escape(reason)}[/]")

    def show_result(self, summary: str, *, ok: bool = True, dim: bool = False) -> None:
        self._write(f"  [{'dim' if ok else 'red'}]{escape(summary)}[/]")

    def show_blocked(self, command: str, explanation: str | None) -> None:
        self._write(f"  [bold red]blocked[/] {escape(command)}")
        if explanation:
            self._write(f"  [red]{escape(explanation)}[/]")

    def show_command_output(self, output: str, exit_code: int | None) -> None:
        if output:
            self._write(escape(output))
        if exit_code:
            self._write(f"  [red]exit {exit_code}[/]")

    def show_audit_entry(self, entry: dict) -> None:
        outcome = entry.get("outcome", "executed")
        marker = {"blocked": " [red]BLOCKED[/]", "declined": " [yellow]DECLINED[/]"}.get(outcome, "")
        self._write(
            f"[dim]{entry['ts']}[/] [dim]{entry.get('risk') or '?'}[/]"
            f"{marker} {escape(entry['command'])}"
        )

    def info(self, message: str) -> None:
        self._write(message)

    def dim(self, message: str) -> None:
        self._write(f"[dim]{escape(message)}[/]")

    def warn(self, message: str) -> None:
        self._write(f"[yellow]{escape(message)}[/]")

    def error(self, message: str) -> None:
        self._write(f"[red]{escape(message)}[/]")

    def confirm_destructive(self, command: str, reason: str, why: str) -> bool:
        """Block the agent's thread until the user answers the modal.

        The wait is polled rather than indefinite: if the app goes away while a
        confirmation is pending — the user quit, the terminal closed — nothing
        will ever set the event, and an un-interruptible wait would strand the
        agent thread and hang shutdown. An unanswered prompt is a no.
        """
        answered = threading.Event()
        box: dict[str, bool] = {}

        def ask() -> None:
            def done(result: bool | None) -> None:
                box["answer"] = bool(result)
                answered.set()

            self.app.push_screen(ConfirmScreen(command, reason, why), done)

        self.app.call_from_thread(ask)

        while not answered.wait(0.1):
            if not self.app.is_running:
                return False
        return box.get("answer", False)


class AiOsApp(App[int]):
    """Status bar, chat pane, toggleable machine panel, input bar."""

    CSS = """
    Screen { layout: vertical; }
    #status { height: 1; background: $panel; color: $text; padding: 0 1; }
    #body { height: 1fr; }
    #chat { width: 1fr; padding: 0 1; }
    #machine { width: 34; border-left: solid $panel; padding: 0 1; display: none; }
    #machine.visible { display: block; }
    #input { dock: bottom; }
    #confirm-box {
        width: 70%; height: auto; padding: 1 2;
        background: $surface; border: thick $error;
    }
    #confirm-title { color: $error; text-style: bold; }
    #confirm-command { color: $error; padding: 1 0; }
    ConfirmScreen { align: center middle; }
    """

    BINDINGS = [
        ("ctrl+c", "quit", "quit"),
        ("ctrl+t", "toggle_machine", "machine panel"),
        ("ctrl+l", "clear_log", "clear"),
    ]

    def __init__(self, commands: Commands) -> None:
        super().__init__()
        self.commands = commands
        self.agent = commands.agent
        self.busy = False
        self._streaming = False

    # -- layout --------------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Static(id="status")
        with Horizontal(id="body"):
            yield RichLog(id="chat", wrap=True, markup=True, highlight=False)
            yield Static(id="machine")
        yield Input(placeholder="ask, /command, or !shell", id="input")

    def on_mount(self) -> None:
        self.commands.ui = TuiUI(self)
        self.agent.ui = self.commands.ui
        self.agent.gate.ui = self.commands.ui

        self.refresh_status()
        self.refresh_machine()
        self.set_interval(REFRESH_SECONDS, self.refresh_machine)
        self.set_interval(REFRESH_SECONDS, self.refresh_status)

        known = len(self.agent.memory.all_facts()) if self.agent.memory else 0
        self.write_line(f"[bold]newton[/] {__version__} — {self.agent.provider.model_string}")
        self.write_line(
            f"[dim]{len(self.agent.tools)} tools armed, {known} remembered. "
            "ctrl+t machine panel · /help[/]"
        )
        if problem := self.agent.provider.check_ready():
            self.write_line(f"[yellow]{escape(problem)}[/]")
        self.query_one("#input", Input).focus()

    # -- rendering (always on the event loop) --------------------------------

    def write_line(self, markup: str) -> None:
        self._streaming = False
        self.query_one("#chat", RichLog).write(markup)

    def stream_delta(self, delta: str) -> None:
        """Textual's log is line-based, so buffer until a newline arrives."""
        log = self.query_one("#chat", RichLog)
        self._stream_buffer = getattr(self, "_stream_buffer", "") + delta
        while "\n" in self._stream_buffer:
            line, _, self._stream_buffer = self._stream_buffer.partition("\n")
            log.write(escape(line))
        self._streaming = True

    def end_stream(self) -> None:
        buffered = getattr(self, "_stream_buffer", "")
        if buffered:
            self.query_one("#chat", RichLog).write(escape(buffered))
            self._stream_buffer = ""
        self._streaming = False

    def refresh_status(self) -> None:
        usage = self.agent.usage
        health = "[green]●[/]" if not self.agent.provider.check_ready() else "[red]●[/]"
        spend = f"${usage.cost_usd:.4f}" if usage.cost_usd else "—"
        facts = machine_facts()
        state = "working" if self.busy else "ready"
        self.query_one("#status", Static).update(
            f"{health} newton · {self.agent.provider.model_string} · {facts['hostname']} · "
            f"{usage.total_tokens} tok · {spend} · {state}"
        )

    @work(thread=True, exclusive=True, group="machine")
    def refresh_machine(self) -> None:
        """Sample the machine off the event loop — some probes shell out."""
        if not self.query_one("#machine", Static).has_class("visible"):
            return

        memory = memory_gb()
        try:
            load = ", ".join(f"{value:.2f}" for value in os.getloadavg())
        except OSError:
            load = "unknown"

        lines = [
            "[bold]machine[/]",
            f"load    {load}",
            f"memory  {memory['total_gb']}GB total",
        ]
        if memory["available_gb"] is not None:
            lines.append(f"free    {memory['available_gb']}GB")
        for disk in disks():
            lines.append(f"{disk['mount']:<7} {disk['free_gb']}GB free ({disk['used_pct']}%)")

        lines += ["", "[bold]last actions[/]"]
        entries = audit.read_recent(limit=8)
        lines += [f"[dim]{e['ts'][11:19]}[/] {escape(e['command'][:24])}" for e in entries] or [
            "[dim]nothing yet[/]"
        ]

        self.call_from_thread(self.query_one("#machine", Static).update, "\n".join(lines))

    # -- input ---------------------------------------------------------------

    def on_input_submitted(self, event: Input.Submitted) -> None:
        line = event.value.strip()
        event.input.value = ""
        if not line or self.busy:
            return

        self.write_line(f"[bold cyan]›[/] {escape(line)}")

        if line.startswith("/") or line.startswith("!"):
            self.run_command(line)
        else:
            self.send_to_agent(line)

    @work(thread=True, exclusive=True, group="agent")
    def run_command(self, line: str) -> None:
        self.busy = True
        try:
            if not self.commands.handle(line):
                self.call_from_thread(self.exit, 0)
        finally:
            self.busy = False
            self.call_from_thread(self.refresh_status)

    @work(thread=True, exclusive=True, group="agent")
    def send_to_agent(self, line: str) -> None:
        self.busy = True
        self.call_from_thread(self.refresh_status)
        try:
            if problem := self.agent.provider.check_ready():
                self.commands.ui.error(problem)
                return
            self.agent.send(line)
        finally:
            self.busy = False
            self.call_from_thread(self.refresh_status)

    # -- actions -------------------------------------------------------------

    def action_toggle_machine(self) -> None:
        panel = self.query_one("#machine", Static)
        panel.toggle_class("visible")
        if panel.has_class("visible"):
            self.refresh_machine()

    def action_clear_log(self) -> None:
        self.query_one("#chat", RichLog).clear()

    def action_quit(self) -> None:
        self.exit(0)


def run_tui(commands: Commands) -> int:
    app = AiOsApp(commands)
    app.run()

    # Distil on the way out, same as the REPL does.
    agent = commands.agent
    if agent.memory:
        try:
            agent.remember()
        except Exception:
            pass
    return 0
