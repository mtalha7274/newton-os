"""The REPL's command surface: slash commands and the `!` escape hatch.

Kept out of main.py so the Textual TUI can drive exactly the same commands
without duplicating them.
"""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from daemon import audit, config as cfg
from daemon.agent import Agent
from daemon.memory import Memory
from daemon.ui import UI

#: What `!cmd` shows and feeds back into context.
BANG_OUTPUT_LIMIT = 4_000
BANG_TIMEOUT_SECONDS = 120

HELP = [
    ("/help", "this message"),
    ("/new", "clear the conversation (distils it into memory first)"),
    ("/model", "show or switch the model — /model <id> [provider]"),
    ("/memory", "what this machine has taught the AI — /memory forget <id>"),
    ("/cost", "tokens and spend, this session and all time"),
    ("/config", "provider, model, manifest, tools"),
    ("/key", "replace the stored API key — /key <value>"),
    ("/audit", "recent commands, including blocked ones"),
    ("!<cmd>", "run a command yourself; the AI sees it and its output"),
    ("/quit", "exit (or Ctrl-D)"),
]


@dataclass
class Commands:
    """Everything the user can type that is not a message to the model."""

    ui: UI
    agent: Agent
    config: cfg.Config
    memory: Memory | None = None
    config_path: Path | None = None
    credentials_path: Path | None = None

    def handle(self, line: str) -> bool:
        """Run a `/command` or `!command`. Returns False to exit the REPL."""
        if line.startswith("!"):
            self.run_bang(line[1:].strip())
            return True

        command, _, argument = line.partition(" ")
        argument = argument.strip()

        match command.lower():
            case "/quit" | "/exit":
                return False
            case "/help":
                self.show_help()
            case "/new":
                self.new_conversation()
            case "/model":
                self.switch_model(argument)
            case "/memory":
                self.show_memory(argument)
            case "/cost":
                self.show_cost()
            case "/config":
                self.show_config()
            case "/key":
                self.set_key(argument)
            case "/audit":
                self.show_audit()
            case _:
                self.ui.warn(f"unknown command {command} — try /help")
        return True

    # -- the escape hatch ----------------------------------------------------

    def run_bang(self, command: str) -> None:
        """Run a command as the user, not as the AI.

        No safety gate: the user typed it, and this is the hatch for when the
        AI is in the way. It is still audited, and the output is fed back into
        the conversation so the AI sees the same terminal the user does.
        """
        if not command:
            self.ui.warn("nothing after ! — try `!ls`")
            return

        try:
            proc = subprocess.run(
                command,
                shell=True,
                executable=shutil.which("bash") or "/bin/sh",
                capture_output=True,
                text=True,
                timeout=BANG_TIMEOUT_SECONDS,
                cwd=Path.home(),
            )
            output = (proc.stdout + proc.stderr).rstrip()
            exit_code = proc.returncode
        except subprocess.TimeoutExpired:
            output = f"(timed out after {BANG_TIMEOUT_SECONDS}s)"
            exit_code = 124
        except OSError as exc:
            output = f"(could not run: {exc})"
            exit_code = None

        audit.record(
            command,
            exit_code=exit_code,
            risk="user",
            reason="run directly by the user",
            conversation_id=self.agent.conversation_id,
        )

        if len(output) > BANG_OUTPUT_LIMIT:
            output = output[:BANG_OUTPUT_LIMIT] + "\n[... truncated ...]"

        self.ui.show_command_output(output, exit_code)
        self.agent.observe(command, output or "(no output)")

    # -- commands ------------------------------------------------------------

    def show_help(self) -> None:
        width = max(len(name) for name, _ in HELP)
        self.ui.info(
            "\n".join(f"  [cyan]{name:<{width}}[/]  {description}" for name, description in HELP)
        )

    def new_conversation(self) -> None:
        facts, faults = self.agent.remember()
        self.agent.reset(distil=False)
        learned = _describe_learned(facts, faults)
        self.ui.dim(f"conversation cleared{learned}")

    def switch_model(self, argument: str) -> None:
        if not argument:
            self.ui.info(
                f"model:    {self.agent.provider.model_string}\n"
                f"provider: {self.config.provider}\n"
                f"switch with: /model <model-id> [provider]\n"
                f"providers: {', '.join(cfg.PROVIDERS)}"
            )
            return

        parts = argument.split()
        model = parts[0]
        provider = parts[1] if len(parts) > 1 else self.config.provider

        if provider not in cfg.PROVIDERS:
            self.ui.error(f"unknown provider {provider} — one of {', '.join(cfg.PROVIDERS)}")
            return

        info = cfg.PROVIDERS[provider]
        updated = self.config.model_copy(
            update={
                "provider": provider,
                "model": model,
                # Follow the provider's key when switching away from its default.
                "api_key_env": (
                    info.api_key_env
                    if self.config.api_key_env == self.config.provider_info.api_key_env
                    else self.config.api_key_env
                ),
            }
        )

        self.config = updated
        self.agent.provider.config = updated
        cfg.save_config(updated, self.config_path)

        self.ui.info(f"now using [cyan]{self.agent.provider.model_string}[/]")
        if problem := self.agent.provider.check_ready():
            self.ui.warn(problem)

    def show_memory(self, argument: str) -> None:
        if not self.memory:
            self.ui.dim("memory is disabled")
            return

        if argument.startswith("forget"):
            _, _, target = argument.partition(" ")
            if not target.strip().isdigit():
                self.ui.warn("usage: /memory forget <id>")
                return
            if self.memory.forget(int(target)):
                self.ui.dim(f"forgot fact {target}")
            else:
                self.ui.warn(f"no fact with id {target}")
            return

        rows = self.memory.fact_rows()
        if not rows:
            self.ui.dim("nothing learned yet — memory is distilled when a session ends")
            return

        for row in rows:
            marker = "[yellow]fault[/]" if row["kind"] == "fault" else "[green]fact [/]"
            detail = f" [dim]→ {row['detail']}[/]" if row["detail"] else ""
            self.ui.info(f"  [dim]{row['id']:>3}[/] {marker} {row['text']}{detail}")

    def show_cost(self) -> None:
        session = self.agent.usage
        lines = [f"this session: {session.render()}"]
        if self.memory:
            lines.append(
                f"all time:     {self.memory.session_count()} sessions, "
                f"${self.memory.total_spend():.4f}"
            )
        self.ui.info("\n".join(lines))

    def show_config(self) -> None:
        enabled = ", ".join(t["function"]["name"] for t in self.agent.tools) or "none"
        self.ui.info(
            f"provider: {self.config.provider}\n"
            f"model:    {self.agent.provider.model_string}\n"
            f"key env:  {self.config.api_key_env} "
            f"({'set' if self.agent.provider.api_key else 'not set'})\n"
            f"manifest: {self.config.manifest}"
            f"{'' if self.agent.manifest else ' [red](failed to load)[/]'}\n"
            f"tools:    {enabled}\n"
            f"max tokens: {self.config.max_tokens}\n"
            f"confirm destructive: {self.config.confirm_destructive}"
        )

    def set_key(self, argument: str) -> None:
        """Replace the stored API key without leaving the REPL.

        `LLMProvider.api_key` reads the environment on every call, so storing
        the new value is enough — no restart, no separate terminal needed.
        """
        if not argument:
            self.ui.info(
                f"env var: {self.config.api_key_env}\n"
                f"status:  {'set' if self.agent.provider.api_key else 'not set'}\n"
                f"replace with: /key <value>"
            )
            return

        path = cfg.store_credential(self.config.api_key_env, argument, self.credentials_path)
        self.ui.info(f"stored in {path} — the next message will use it")
        if problem := self.agent.provider.check_ready():
            self.ui.warn(problem)

    def show_audit(self) -> None:
        entries = audit.read_recent()
        if not entries:
            self.ui.dim("nothing executed yet")
        for entry in entries:
            self.ui.show_audit_entry(entry)


def _describe_learned(facts: int, faults: int) -> str:
    parts = []
    if facts:
        parts.append(f"{facts} fact{'s' if facts != 1 else ''}")
    if faults:
        parts.append(f"{faults} fault{'s' if faults != 1 else ''}")
    return f" — learned {' and '.join(parts)}" if parts else ""
