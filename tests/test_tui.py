"""The Textual TUI, driven headlessly with Pilot.

The point of these tests is the seam: the agent runs on a worker thread and
must reach the widgets safely, and the destructive gate must still stop a
command dead until someone types y.
"""

import asyncio
import json

import pytest
from textual.widgets import Input, RichLog

from daemon.config import Config
from daemon.memory import Memory
from daemon.providers import AssistantTurn, ToolCall
from daemon.repl import Commands
from daemon.tools.registry import default_registry
from daemon.tui import AiOsApp, ConfirmScreen

from test_agent import ScriptedProvider, build_agent

TIMEOUT = 30


def make_app(turns, gate, ui, manifest, tmp_path, **provider_kwargs) -> AiOsApp:
    config = Config(provider="openrouter", model="test/model", api_key_env="AI_OS_TEST_KEY")
    provider = ScriptedProvider(turns, config=config, **provider_kwargs)
    agent = build_agent(provider, gate, ui, manifest)
    agent.memory = Memory(tmp_path / "memory.db")
    commands = Commands(
        ui=ui, agent=agent, config=config, memory=agent.memory,
        config_path=tmp_path / "config.yaml",
    )
    return AiOsApp(commands)


def log_text(app: AiOsApp) -> str:
    return "\n".join(strip.text for strip in app.query_one("#chat", RichLog).lines)


async def submit(pilot, text: str) -> None:
    pilot.app.query_one("#input", Input).value = text
    await pilot.press("enter")
    await pilot.app.workers.wait_for_complete()
    await pilot.pause()


async def wait_for_modal(pilot) -> ConfirmScreen:
    for _ in range(200):
        await pilot.pause()
        if isinstance(pilot.app.screen, ConfirmScreen):
            return pilot.app.screen
    raise AssertionError("the gate never asked")


async def answer_modal(pilot, typed: str) -> None:
    """Type into the modal and submit it the way the handler sees it.

    Queried off the active screen, not the app: the modal's widgets do not
    exist on the default screen.
    """
    confirm = pilot.app.screen.query_one("#confirm-input", Input)
    confirm.value = typed
    await confirm.action_submit()
    await settle(pilot)


async def settle(pilot) -> None:
    """Pause until the modal is gone and the agent worker is idle."""
    for _ in range(200):
        await pilot.pause()
        if not isinstance(pilot.app.screen, ConfirmScreen) and not pilot.app.busy:
            return


def drive(scenario):
    """Run an async Pilot scenario with a hard timeout so a stuck worker fails
    the test instead of hanging the suite."""
    asyncio.run(asyncio.wait_for(scenario(), TIMEOUT))


# -- basics -----------------------------------------------------------------


def test_it_starts_and_shows_what_is_armed(gate, ui, manifest, tmp_path):
    app = make_app([], gate, ui, manifest, tmp_path)

    async def scenario():
        async with app.run_test() as pilot:
            await pilot.pause()
            text = log_text(app)
            assert "newton" in text
            assert "5 tools armed" in text

    drive(scenario)


def test_a_message_reaches_the_agent_and_the_reply_reaches_the_log(
    gate, ui, manifest, tmp_path
):
    app = make_app([AssistantTurn(text="Nothing is wrong.\n")], gate, ui, manifest, tmp_path)

    async def scenario():
        async with app.run_test() as pilot:
            await submit(pilot, "how are the logs?")
            text = log_text(app)
            assert "how are the logs?" in text
            assert "Nothing is wrong." in text

    drive(scenario)


def test_slash_commands_work_the_same_as_in_the_repl(gate, ui, manifest, tmp_path):
    app = make_app([], gate, ui, manifest, tmp_path)

    async def scenario():
        async with app.run_test() as pilot:
            await submit(pilot, "/help")
            assert "/model" in log_text(app)

    drive(scenario)


def test_the_bang_hatch_works(gate, ui, manifest, tmp_path):
    app = make_app([], gate, ui, manifest, tmp_path)

    async def scenario():
        async with app.run_test() as pilot:
            await submit(pilot, "!echo from-the-hatch")
            assert "from-the-hatch" in log_text(app)

    drive(scenario)


def test_the_machine_panel_toggles(gate, ui, manifest, tmp_path):
    app = make_app([], gate, ui, manifest, tmp_path)

    async def scenario():
        async with app.run_test() as pilot:
            panel = app.query_one("#machine")
            assert not panel.has_class("visible")

            await pilot.press("ctrl+t")
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert panel.has_class("visible")
            assert "machine" in str(panel.render())

            await pilot.press("ctrl+t")
            await pilot.pause()
            assert not panel.has_class("visible")

    drive(scenario)


def test_the_status_bar_reports_the_model_and_usage(gate, ui, manifest, tmp_path):
    from daemon.providers import Usage

    app = make_app(
        [AssistantTurn(text="ok\n", usage=Usage(10, 5, 0.02))], gate, ui, manifest, tmp_path
    )

    async def scenario():
        async with app.run_test() as pilot:
            await submit(pilot, "hi")
            app.refresh_status()
            await pilot.pause()
            status = str(app.query_one("#status").render())
            assert "openrouter/test/model" in status
            assert "15 tok" in status
            assert "$0.02" in status

    drive(scenario)


# -- the gate, through the modal --------------------------------------------


def rm_call(path):
    return ToolCall(
        id="rm1",
        name="run_command",
        arguments=json.dumps({"cmd": f"rm -rf {path}", "reason": "you asked"}),
    )


def test_destructive_command_waits_for_the_modal_and_runs_on_y(
    gate, ui, manifest, tmp_path
):
    victim = tmp_path / "scratch.txt"
    victim.write_text("delete me")
    app = make_app(
        [AssistantTurn(tool_calls=[rm_call(victim)]), AssistantTurn(text="done\n")],
        gate, ui, manifest, tmp_path,
    )

    async def scenario():
        async with app.run_test() as pilot:
            app.query_one("#input", Input).value = "delete the scratch file"
            await pilot.press("enter")

            await wait_for_modal(pilot)
            assert victim.exists(), "command ran before the user answered"

            await answer_modal(pilot, "y")

            assert not victim.exists()

    drive(scenario)


def test_anything_other_than_y_declines(gate, ui, manifest, tmp_path):
    victim = tmp_path / "scratch.txt"
    victim.write_text("keep me")
    app = make_app(
        [AssistantTurn(tool_calls=[rm_call(victim)]), AssistantTurn(text="left it\n")],
        gate, ui, manifest, tmp_path,
    )

    async def scenario():
        async with app.run_test() as pilot:
            app.query_one("#input", Input).value = "delete it"
            await pilot.press("enter")

            await wait_for_modal(pilot)
            await answer_modal(pilot, "yes please")

            assert victim.read_text() == "keep me"
            assert "blocked by the safety gate" in log_text(app)

    drive(scenario)


def test_escape_declines_too(gate, ui, manifest, tmp_path):
    victim = tmp_path / "scratch.txt"
    victim.write_text("keep me")
    app = make_app(
        [AssistantTurn(tool_calls=[rm_call(victim)]), AssistantTurn(text="left it\n")],
        gate, ui, manifest, tmp_path,
    )

    async def scenario():
        async with app.run_test() as pilot:
            app.query_one("#input", Input).value = "delete it"
            await pilot.press("enter")

            await wait_for_modal(pilot)
            await pilot.press("escape")
            await settle(pilot)

            assert victim.read_text() == "keep me"

    drive(scenario)
