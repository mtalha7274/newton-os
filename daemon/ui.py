"""Every byte the user sees goes through here.

The agent, the gate, and the REPL never touch a Console directly, so the
phase 3 Textual TUI replaces this file and nothing else. No decoration: the
sci-fi feel comes from showing real telemetry and real commands.
"""

from __future__ import annotations

from rich.console import Console
from rich.markup import escape


class UI:
    def __init__(self, console: Console | None = None) -> None:
        # highlight=False: rich would otherwise colour numbers and paths inside
        # ordinary prose, which reads as markup the daemon did not intend.
        self.console = console or Console(highlight=False)
        self._mid_stream = False

    # -- input ---------------------------------------------------------------

    def prompt(self) -> str:
        return self.console.input("[bold cyan]›[/] ").strip()

    def confirm_destructive(self, command: str, reason: str, why: str) -> bool:
        """Destructive commands print in red and wait for a typed y."""
        self._break_stream()
        self.console.print()
        self.console.print(f"  [bold red]DESTRUCTIVE[/] [dim]{escape(why)}[/]")
        self.console.print(f"  [bold red]{escape(command)}[/]", highlight=False)
        if reason:
            self.console.print(f"  [dim]{escape(reason)}[/]")
        answer = self.console.input("  run it? type [bold]y[/] to confirm: ").strip()
        if answer == "y":
            return True
        self.console.print("  [dim]declined[/]")
        return False

    # -- assistant output ----------------------------------------------------

    def stream_text(self, delta: str) -> None:
        self._mid_stream = True
        self.console.print(delta, end="", markup=False, highlight=False, soft_wrap=True)

    def end_stream(self) -> None:
        if self._mid_stream:
            self.console.print()
            self._mid_stream = False

    # -- tool activity -------------------------------------------------------

    def show_action(self, command: str, reason: str, risk: str, *, dim: bool = False) -> None:
        self._break_stream()
        if dim:
            self.console.print(f"  [dim]$ {escape(command)}[/]", highlight=False)
            return
        self.console.print(f"  [yellow]$[/] {escape(command)}", highlight=False)
        if reason:
            self.console.print(f"  [dim]{escape(reason)}[/]")

    def show_result(self, summary: str, *, ok: bool = True, dim: bool = False) -> None:
        self._break_stream()
        style = "dim" if (dim or ok) else "red"
        self.console.print(f"  [{style}]{escape(summary)}[/]", highlight=False)

    def show_command_output(self, output: str, exit_code: int | None) -> None:
        """Output of a command the user ran themselves, shown in full."""
        self._break_stream()
        if output:
            self.console.print(escape(output), highlight=False)
        if exit_code:
            self.console.print(f"  [red]exit {exit_code}[/]")

    def show_audit_entry(self, entry: dict) -> None:
        self._break_stream()
        outcome = entry.get("outcome", "executed")
        marker = {"blocked": " [red]BLOCKED[/]", "declined": " [yellow]DECLINED[/]"}.get(outcome, "")
        exit_code = entry.get("exit_code")
        tail = f" (exit {exit_code})" if exit_code is not None else ""
        self.console.print(
            f"[dim]{entry['ts']}[/] [dim]{entry.get('risk') or '?'}[/]"
            f"{marker} {escape(entry['command'])}[dim]{tail}[/]",
            highlight=False,
        )

    def show_blocked(self, command: str, explanation: str | None) -> None:
        self._break_stream()
        self.console.print(f"  [bold red]blocked[/] {escape(command)}", highlight=False)
        if explanation:
            self.console.print(f"  [red]{escape(explanation)}[/]")

    # -- messages ------------------------------------------------------------

    def info(self, message: str) -> None:
        self._break_stream()
        self.console.print(message)

    def dim(self, message: str) -> None:
        self._break_stream()
        self.console.print(f"[dim]{message}[/]")

    def warn(self, message: str) -> None:
        self._break_stream()
        self.console.print(f"[yellow]{message}[/]")

    def error(self, message: str) -> None:
        self._break_stream()
        self.console.print(f"[red]{message}[/]")

    def _break_stream(self) -> None:
        """Close off a half-written assistant line before printing anything else."""
        if self._mid_stream:
            self.console.print()
            self._mid_stream = False
