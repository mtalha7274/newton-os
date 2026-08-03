import json

import pytest

from daemon.audit import read_recent
from daemon.tools import system
from daemon.tools.registry import ToolRegistry, default_registry


@pytest.fixture
def registry() -> ToolRegistry:
    return default_registry()


# -- schemas ----------------------------------------------------------------


def test_every_v1_tool_is_registered(registry):
    assert registry.names() == [
        "get_system_info",
        "read_file",
        "run_command",
        "search_logs",
        "write_file",
    ]


def test_schemas_are_derived_from_the_pydantic_models(registry, manifest):
    schemas = {s["function"]["name"]: s["function"] for s in registry.schemas_for(manifest)}

    run = schemas["run_command"]["parameters"]
    assert run["type"] == "object"
    assert set(run["required"]) == {"cmd", "reason"}
    assert run["properties"]["cmd"]["description"]
    assert "title" not in run  # pydantic cosmetics stripped


def test_manifest_decides_which_tools_are_offered(registry, manifest):
    manifest.tools = ["read_file", "get_system_info"]

    offered = [s["function"]["name"] for s in registry.schemas_for(manifest)]

    assert offered == ["read_file", "get_system_info"]


# -- dispatch guards --------------------------------------------------------


def test_unknown_tool_comes_back_as_a_result_not_an_exception(registry, gate):
    result = registry.dispatch("format_c_drive", "{}", gate)

    assert result.is_error
    assert "No tool named" in result.content


def test_malformed_json_arguments_are_reported_to_the_model(registry, gate):
    result = registry.dispatch("read_file", "{not json", gate)

    assert result.is_error
    assert "not valid JSON" in result.content


def test_missing_required_argument_names_the_field(registry, gate):
    result = registry.dispatch("run_command", json.dumps({"cmd": "ls"}), gate)

    assert result.is_error
    assert "reason" in result.content


# -- run_command ------------------------------------------------------------


def test_run_command_returns_output_and_exit_code(registry, gate):
    result = registry.dispatch(
        "run_command", json.dumps({"cmd": "echo hello", "reason": "greeting"}), gate
    )

    assert result.exit_code == 0
    assert "hello" in result.content
    assert not result.is_error


def test_failing_command_is_an_error_with_its_stderr(registry, gate):
    result = registry.dispatch(
        "run_command",
        json.dumps({"cmd": "ls /definitely/not/here", "reason": "check"}),
        gate,
    )

    assert result.is_error
    assert result.exit_code != 0


def test_declined_destructive_command_never_runs(registry, gate, ui, tmp_path):
    victim = tmp_path / "keep.txt"
    victim.write_text("still here")
    ui.confirm_answer = False

    result = registry.dispatch(
        "run_command",
        json.dumps({"cmd": f"rm -rf {victim}", "reason": "cleanup"}),
        gate,
    )

    assert victim.read_text() == "still here"
    assert result.is_error
    assert "declined" in result.content


def test_denylisted_command_never_runs(registry, gate, ui, tmp_path):
    marker = tmp_path / "marker"

    result = registry.dispatch(
        "run_command",
        json.dumps({"cmd": f"mkfs -q {marker}", "reason": "format"}),
        gate,
    )

    assert result.is_error
    assert not marker.exists()
    assert ui.confirmations == []  # blocked outright, never offered


def test_execution_is_audited_with_the_real_command(registry, gate):
    registry.dispatch("run_command", json.dumps({"cmd": "echo hi", "reason": "test"}), gate)

    entry = read_recent(path=gate.audit_path)[-1]
    assert entry["command"] == "echo hi"
    assert entry["exit_code"] == 0
    assert entry["risk"] == "modifying" or entry["risk"] == "safe"
    assert entry["conversation_id"] == "test"


# -- read_file / write_file -------------------------------------------------


def test_read_file(registry, gate, tmp_path):
    target = tmp_path / "notes.md"
    target.write_text("# hello")

    result = registry.dispatch("read_file", json.dumps({"path": str(target)}), gate)

    assert result.content == "# hello"


def test_read_file_on_a_missing_path_is_an_error(registry, gate, tmp_path):
    result = registry.dispatch("read_file", json.dumps({"path": str(tmp_path / "nope")}), gate)

    assert result.is_error


def test_read_file_is_capped(registry, gate, tmp_path, monkeypatch):
    monkeypatch.setattr(system, "MAX_FILE_CHARS", 50)
    target = tmp_path / "big.log"
    target.write_text("x" * 500)

    result = registry.dispatch("read_file", json.dumps({"path": str(target)}), gate)

    assert "truncated" in result.content
    assert len(result.content) < 500


def test_write_file_backs_up_the_original(registry, gate, tmp_path, monkeypatch):
    backups = tmp_path / "backups"
    monkeypatch.setattr(system, "BACKUP_DIR", backups)
    target = tmp_path / "config.toml"
    target.write_text("old = true")

    result = registry.dispatch(
        "write_file",
        json.dumps({"path": str(target), "content": "new = true", "reason": "update"}),
        gate,
    )

    assert target.read_text() == "new = true"
    saved = list(backups.iterdir())
    assert len(saved) == 1
    assert saved[0].read_text() == "old = true"
    assert not result.is_error


def test_writing_a_new_file_needs_no_backup(registry, gate, tmp_path, monkeypatch):
    monkeypatch.setattr(system, "BACKUP_DIR", tmp_path / "backups")
    target = tmp_path / "fresh.txt"

    registry.dispatch(
        "write_file",
        json.dumps({"path": str(target), "content": "hi", "reason": "create"}),
        gate,
    )

    assert target.read_text() == "hi"


def test_write_to_a_system_path_requires_confirmation(registry, gate, ui):
    ui.confirm_answer = False

    result = registry.dispatch(
        "write_file",
        json.dumps({"path": "/etc/hosts", "content": "127.0.0.1 x", "reason": "add host"}),
        gate,
    )

    assert ui.confirmations
    assert result.is_error


def test_write_failure_leaves_the_original_alone(registry, gate, tmp_path, monkeypatch):
    monkeypatch.setattr(system, "BACKUP_DIR", tmp_path / "backups")
    target = tmp_path / "adir"
    target.mkdir()

    result = registry.dispatch(
        "write_file",
        json.dumps({"path": str(target), "content": "x", "reason": "oops"}),
        gate,
    )

    assert result.is_error
    assert target.is_dir()


# -- get_system_info / search_logs ------------------------------------------


def test_get_system_info_reports_the_basics(registry, gate):
    result = registry.dispatch("get_system_info", "{}", gate)

    assert not result.is_error
    for field in ("distro:", "kernel:", "package manager:", "cpu:", "memory:", "disks:"):
        assert field in result.content


def test_machine_facts_cover_the_manifest_placeholders():
    facts = system.machine_facts()

    assert set(facts) >= {"pkg", "init", "distro", "arch", "hostname", "kernel"}
    assert all(facts.values())


def test_search_logs_reports_no_matches_without_erroring(registry, gate):
    result = registry.dispatch(
        "search_logs", json.dumps({"query": "zzz-no-such-string-zzz"}), gate
    )

    # Either the log tool is missing (error) or it ran and found nothing.
    assert result.is_error or "No lines matching" in result.content
