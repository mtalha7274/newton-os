"""newton — the chat REPL that replaces the login shell.

Wiring only: build the config, manifest, registry, gate, memory, and agent,
then hand control to the REPL loop (or the Textual TUI with --tui).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from rich.console import Console

from daemon import __version__, adapt, config as cfg
from daemon.agent import Agent
from daemon.memory import Memory
from daemon.providers import LLMProvider
from daemon.repl import Commands
from daemon.safety import ConfirmationGate
from daemon.tools.registry import Manifest, ManifestError, default_registry, load_manifest
from daemon.tools.system import machine_facts
from daemon.ui import UI

BASE_SYSTEM_PROMPT = """You are Newton, the AI layer of Newton OS — a command-line Linux \
distro where you are the primary interface. Newton is your name; if you are asked who \
or what you are, that is the answer. The user talks to you in plain English and you \
operate the machine on their behalf.

How to work:
- Look before you act. Read the file, check the unit, search the logs, then decide.
- Prefer standard tools. Never guess device names, package names, or paths — verify them.
- One command at a time, with a one-line reason the user can read.
- Report the findings themselves. The user sees which commands ran, but not \
their output — every number, name, path, and error message has to come from you.
- Answer the question that was asked. Do not narrate what you are about to do \
instead of doing it, and do not tell the user to go look at something.

Your commands are classified by a deterministic gate before they run. Destructive \
ones need the user's typed confirmation. If the gate blocks something, explain it and \
offer an alternative — never try to work around it."""


def build_system_prompt(manifest: Manifest | None) -> str:
    prompt = BASE_SYSTEM_PROMPT
    if manifest is not None and (context := manifest.render_context(machine_facts())):
        prompt = f"{prompt}\n\nAbout this machine:\n{context}"
    if hardware := adapt.load_hardware_context():
        prompt = f"{prompt}\n\nHardware discovered on this machine:\n{hardware}"
    return prompt


def load_or_create_config(console: Console, path: Path, force_setup: bool) -> cfg.Config:
    if force_setup or not cfg.config_exists(path):
        return cfg.run_first_run_wizard(console, path)
    try:
        return cfg.load_config(path)
    except cfg.ConfigError as exc:
        console.print(f"[red]{exc}[/]")
        console.print("Re-running setup. Your old file will be overwritten.")
        return cfg.run_first_run_wizard(console, path)


def build_agent(
    config: cfg.Config, ui: UI, memory: Memory | None
) -> tuple[Agent, Manifest | None]:
    manifest: Manifest | None = None
    try:
        manifest = load_manifest(config.manifest)
    except ManifestError as exc:
        ui.warn(str(exc))
        ui.warn("Continuing without machine context; all tools stay enabled.")

    registry = default_registry()
    if manifest and (missing := registry.missing_for(manifest)):
        ui.warn(f"Manifest asks for tools the daemon does not implement: {', '.join(missing)}")

    gate = ConfirmationGate(manifest, ui, confirm_destructive=config.confirm_destructive)
    agent = Agent(
        provider=LLMProvider(config),
        registry=registry,
        manifest=manifest,
        system_prompt=build_system_prompt(manifest),
        gate=gate,
        ui=ui,
        memory=memory,
    )
    return agent, manifest


def repl(ui: UI, commands: Commands) -> int:
    agent = commands.agent
    ui.info(f"[bold]newton[/] {__version__} — {agent.provider.model_string}")
    if problem := agent.provider.check_ready():
        ui.warn(problem)

    known = len(agent.memory.all_facts()) if agent.memory else 0
    remembered = f", {known} thing{'s' if known != 1 else ''} remembered" if known else ""
    ui.dim(f"{len(agent.tools)} tools armed{remembered}. /help for commands.")
    ui.info("")

    while True:
        try:
            line = ui.prompt()
        except (EOFError, KeyboardInterrupt):
            ui.info("")
            break

        if not line:
            continue

        if line.startswith("/") or line.startswith("!"):
            try:
                if not commands.handle(line):
                    break
            except KeyboardInterrupt:
                ui.dim("interrupted")
            continue

        if problem := agent.provider.check_ready():
            ui.error(problem)
            continue

        try:
            agent.send(line)
        except KeyboardInterrupt:
            ui.end_stream()
            ui.dim("interrupted")

    _shutdown(ui, agent)
    return 0


def _shutdown(ui: UI, agent: Agent) -> None:
    """Distil the session on the way out. Never let it block the exit."""
    if not agent.memory:
        return
    try:
        facts, faults = agent.remember()
    except Exception as exc:  # memory is a nicety; leaving must always work
        ui.dim(f"could not save memory: {exc}")
        return
    if facts or faults:
        ui.dim(f"remembered {facts} fact(s) and {faults} fault(s) from this session")
    if agent.usage.total_tokens:
        ui.dim(f"session usage: {agent.usage.render()}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="newton", description="Newton OS chat REPL")
    parser.add_argument("--config", type=Path, default=cfg.CONFIG_PATH, help="config.yaml path")
    parser.add_argument("--setup", action="store_true", help="re-run the first-run wizard")
    parser.add_argument("--tui", action="store_true", help="full-screen Textual interface")
    parser.add_argument(
        "--adapt",
        action="store_true",
        help="run the first-boot hardware adaptation before the prompt opens",
    )
    parser.add_argument("--no-memory", action="store_true", help="do not read or write memory.db")
    parser.add_argument("--version", action="version", version=f"newton-os {__version__}")
    args = parser.parse_args(argv)

    console = Console(highlight=False)
    ui = UI(console)
    cfg.load_credentials()
    try:
        config = load_or_create_config(console, args.config, args.setup)
    except (EOFError, KeyboardInterrupt):
        ui.dim("\nsetup cancelled — nothing was written")
        return 1

    memory = None
    if not args.no_memory:
        memory = Memory()
        memory.seed_identity()
    agent, _ = build_agent(config, ui, memory)
    commands = Commands(
        ui=ui, agent=agent, config=config, memory=memory, config_path=args.config
    )

    if args.adapt and not agent.provider.check_ready():
        adapt.run_adapt(agent, ui)

    if args.tui:
        from daemon.tui import run_tui

        return run_tui(commands)

    return repl(ui, commands)


if __name__ == "__main__":
    sys.exit(main())
