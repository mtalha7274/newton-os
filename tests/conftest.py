"""Shared test doubles."""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from daemon.safety import ConfirmationGate
from daemon.tools.registry import Manifest


@dataclass
class FakeUI:
    """Records what the user would have seen; answers confirmations on cue."""

    confirm_answer: bool = True
    actions: list[tuple[str, str, str]] = field(default_factory=list)
    results: list[tuple[str, bool]] = field(default_factory=list)
    blocked: list[str] = field(default_factory=list)
    confirmations: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    messages: list[str] = field(default_factory=list)
    text: str = ""

    def prompt(self) -> str:
        raise AssertionError("tests should not read from the prompt")

    def confirm_destructive(self, command: str, reason: str, why: str) -> bool:
        self.confirmations.append(command)
        return self.confirm_answer

    def stream_text(self, delta: str) -> None:
        self.text += delta

    def end_stream(self) -> None:
        pass

    def show_action(self, command: str, reason: str, risk: str, *, dim: bool = False) -> None:
        self.actions.append((command, reason, risk))

    def show_result(self, summary: str, *, ok: bool = True, dim: bool = False) -> None:
        self.results.append((summary, ok))

    def show_blocked(self, command: str, explanation: str | None) -> None:
        self.blocked.append(command)

    def show_command_output(self, output: str, exit_code: int | None) -> None:
        self.results.append((output, exit_code == 0))

    def show_audit_entry(self, entry: dict) -> None:
        self.messages.append(entry["command"])

    def info(self, message: str) -> None:
        self.messages.append(message)

    def dim(self, message: str) -> None:
        self.messages.append(message)

    def warn(self, message: str) -> None:
        self.warnings.append(message)

    def error(self, message: str) -> None:
        self.errors.append(message)


@pytest.fixture
def ui() -> FakeUI:
    return FakeUI()


@pytest.fixture
def manifest() -> Manifest:
    return Manifest(
        machine_class="test",
        tools=["run_command", "read_file", "write_file", "get_system_info", "search_logs"],
        denylist=["rm -rf /", "mkfs"],
    )


@pytest.fixture
def gate(ui: FakeUI, manifest: Manifest, tmp_path) -> ConfirmationGate:
    """A real gate wired to a fake UI and a throwaway audit log."""
    return ConfirmationGate(
        manifest,
        ui,
        confirm_destructive=True,
        conversation_id="test",
        audit_path=tmp_path / "audit.log",
    )
