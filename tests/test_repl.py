import json

import pytest

from daemon.audit import read_recent
from daemon.config import Config, load_config
from daemon.memory import Memory
from daemon.providers import AssistantTurn
from daemon.repl import Commands
from daemon.tools.registry import default_registry

from test_agent import ScriptedProvider, build_agent


@pytest.fixture
def config() -> Config:
    return Config(
        provider="openrouter",
        model="google/gemini-2.5-flash-lite",
        api_key_env="OPENROUTER_API_KEY",
    )


@pytest.fixture
def commands(gate, ui, manifest, config, tmp_path, monkeypatch) -> Commands:
    monkeypatch.setattr("daemon.audit.AUDIT_PATH", tmp_path / "audit.log")
    memory = Memory(tmp_path / "memory.db")
    provider = ScriptedProvider([AssistantTurn(text="ok")], config=config)
    agent = build_agent(provider, gate, ui, manifest)
    agent.memory = memory
    return Commands(
        ui=ui,
        agent=agent,
        config=config,
        memory=memory,
        config_path=tmp_path / "config.yaml",
        credentials_path=tmp_path / "credentials.env",
    )


# -- the ! escape hatch -----------------------------------------------------


def test_bang_runs_a_command_and_shows_the_output(commands, ui):
    commands.handle("!echo hello")

    assert any("hello" in str(output) for output, _ in ui.results)


def test_bang_feeds_the_command_into_the_conversation(commands):
    commands.handle("!echo hello")

    last = commands.agent.messages[-1]
    assert last["role"] == "user"
    assert "echo hello" in last["content"]
    assert "hello" in last["content"]
    assert "ran this themselves" in last["content"]


def test_bang_is_audited_as_the_users_own_command(commands, tmp_path):
    commands.handle("!echo audited")

    entry = read_recent(path=tmp_path / "audit.log")[-1]
    assert entry["command"] == "echo audited"
    assert entry["risk"] == "user"
    assert entry["exit_code"] == 0


def test_bang_bypasses_the_gate_because_the_user_typed_it(commands, ui):
    """The hatch exists for when the AI is in the way. No confirmation."""
    commands.handle("!echo not-a-real-rm")

    assert ui.confirmations == []


def test_bang_reports_a_failing_command(commands, ui):
    commands.handle("!exit 3")

    assert ui.results[-1][1] is False


def test_bare_bang_is_a_warning_not_a_shell(commands, ui):
    commands.handle("!")

    assert ui.warnings
    assert commands.agent.messages == []


# -- /model -----------------------------------------------------------------


def test_model_with_no_argument_shows_the_current_one(commands, ui):
    commands.handle("/model")

    assert any("google/gemini-2.5-flash-lite" in m for m in ui.messages)


def test_model_switches_and_persists(commands, ui, tmp_path):
    commands.handle("/model anthropic/claude-sonnet-5")

    assert commands.agent.provider.model_string == "openrouter/anthropic/claude-sonnet-5"
    assert load_config(tmp_path / "config.yaml").model == "anthropic/claude-sonnet-5"


def test_model_can_switch_provider_too(commands, ui, tmp_path):
    commands.handle("/model claude-sonnet-5 anthropic")

    assert commands.agent.provider.model_string == "anthropic/claude-sonnet-5"
    saved = load_config(tmp_path / "config.yaml")
    assert saved.provider == "anthropic"
    assert saved.api_key_env == "ANTHROPIC_API_KEY"  # follows the new provider


def test_switching_provider_keeps_a_customised_key_variable(commands, tmp_path):
    """Only a default key env follows the provider. A deliberate choice stays."""
    commands.config = commands.config.model_copy(update={"api_key_env": "MY_OWN_KEY"})
    commands.agent.provider.config = commands.config

    commands.handle("/model claude-sonnet-5 anthropic")

    assert load_config(tmp_path / "config.yaml").api_key_env == "MY_OWN_KEY"


def test_model_rejects_an_unknown_provider(commands, ui):
    commands.handle("/model some-model ollama")

    assert ui.errors
    assert commands.config.provider == "openrouter"


# -- /key --------------------------------------------------------------------


def test_key_with_no_argument_shows_status(commands, ui):
    commands.handle("/key")

    rendered = " ".join(ui.messages)
    assert commands.config.api_key_env in rendered
    assert "not set" in rendered


def test_key_stores_the_value_and_it_takes_effect_immediately(commands, ui, tmp_path, monkeypatch):
    monkeypatch.delenv(commands.config.api_key_env, raising=False)

    commands.handle("/key sk-new-value")

    import os

    assert os.environ[commands.config.api_key_env] == "sk-new-value"
    assert (tmp_path / "credentials.env").exists()
    assert commands.agent.provider.check_ready() is None


def test_key_is_private_on_disk(commands, tmp_path):
    commands.handle("/key sk-new-value")

    assert (tmp_path / "credentials.env").stat().st_mode & 0o777 == 0o600


def test_key_never_reaches_the_audit_log(commands, tmp_path):
    commands.handle("/key sk-super-secret")

    audit_log = tmp_path / "audit.log"
    if audit_log.exists():
        assert "sk-super-secret" not in audit_log.read_text()


# -- /memory ----------------------------------------------------------------


def test_memory_lists_what_was_learned(commands, ui):
    commands.memory.add_fact("the user prefers ripgrep")
    commands.memory.add_fact("wifi drops", kind="fault", detail="reload the module")

    commands.handle("/memory")

    rendered = " ".join(ui.messages)
    assert "ripgrep" in rendered
    assert "wifi drops" in rendered
    assert "reload the module" in rendered


def test_memory_says_so_when_empty(commands, ui):
    commands.handle("/memory")

    assert any("nothing learned yet" in m for m in ui.messages)


def test_memory_forget_removes_one(commands, ui):
    commands.memory.add_fact("wrong thing")
    fact_id = commands.memory.conn.execute("SELECT id FROM facts").fetchone()[0]

    commands.handle(f"/memory forget {fact_id}")

    assert commands.memory.all_facts() == []


def test_memory_forget_needs_an_id(commands, ui):
    commands.handle("/memory forget everything")

    assert ui.warnings


# -- the rest ---------------------------------------------------------------


def test_quit_ends_the_loop(commands):
    assert commands.handle("/quit") is False
    assert commands.handle("/exit") is False


def test_other_commands_continue_the_loop(commands):
    assert commands.handle("/help") is True


def test_unknown_command_warns(commands, ui):
    assert commands.handle("/wat") is True
    assert ui.warnings


def test_cost_reports_session_and_lifetime(commands, ui):
    commands.handle("/cost")

    rendered = " ".join(ui.messages)
    assert "this session" in rendered
    assert "all time" in rendered


def test_new_clears_the_conversation(commands):
    commands.agent.messages.append({"role": "user", "content": "hi"})

    commands.handle("/new")

    assert commands.agent.messages == []
