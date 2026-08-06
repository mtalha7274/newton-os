"""First-boot hardware adaptation."""

from __future__ import annotations

import subprocess

import pytest

from daemon import adapt
from daemon.adapt import Probe


@pytest.fixture
def hardware_path(tmp_path):
    return tmp_path / "hardware.yaml"


# --------------------------------------------------------------------------
# collecting the snapshot
# --------------------------------------------------------------------------


def test_snapshot_labels_each_probe(monkeypatch):
    monkeypatch.setattr(adapt, "_run_probe", lambda probe: f"output of {probe.argv[0]}")
    probes = (Probe("PCI devices", ["lspci"]), Probe("USB devices", ["lsusb"]))

    snapshot = adapt.collect_snapshot(probes)

    assert "## PCI devices" in snapshot
    assert "output of lspci" in snapshot
    assert "## USB devices" in snapshot


def test_snapshot_skips_probes_that_produced_nothing(monkeypatch):
    monkeypatch.setattr(adapt, "_run_probe", lambda probe: None if probe.argv[0] == "lsusb" else "pci")
    probes = (Probe("PCI devices", ["lspci"]), Probe("USB devices", ["lsusb"]))

    snapshot = adapt.collect_snapshot(probes)

    assert "PCI devices" in snapshot
    assert "USB devices" not in snapshot


def test_snapshot_is_still_usable_when_no_tool_exists(monkeypatch):
    monkeypatch.setattr(adapt, "_run_probe", lambda probe: None)

    assert "No hardware probes" in adapt.collect_snapshot()


def test_probe_returns_none_when_binary_is_missing(monkeypatch):
    monkeypatch.setattr(adapt.shutil, "which", lambda name: None)

    assert adapt._run_probe(Probe("PCI", ["lspci"])) is None


def test_probe_survives_a_crashing_tool(monkeypatch):
    monkeypatch.setattr(adapt.shutil, "which", lambda name: "/usr/bin/lspci")

    def explode(*args, **kwargs):
        raise subprocess.SubprocessError("boom")

    monkeypatch.setattr(adapt.subprocess, "run", explode)

    assert adapt._run_probe(Probe("PCI", ["lspci"])) is None


def test_probe_output_is_capped(monkeypatch):
    monkeypatch.setattr(adapt.shutil, "which", lambda name: "/usr/bin/lspci")
    monkeypatch.setattr(
        adapt.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout="x" * 50_000, stderr=""),
    )

    output = adapt._run_probe(Probe("PCI", ["lspci"]))

    assert len(output) < 50_000
    assert "truncated" in output


# --------------------------------------------------------------------------
# the task sent to the model
# --------------------------------------------------------------------------


def test_task_carries_the_snapshot_and_the_target_path(hardware_path):
    task = adapt.build_task("## PCI devices\n00:02.0 VGA", hardware_path)

    assert "00:02.0 VGA" in task
    assert str(hardware_path) in task


def test_task_forbids_inventing_hardware(hardware_path):
    task = adapt.build_task("snapshot", hardware_path)

    assert "never invent" in task.lower()


# --------------------------------------------------------------------------
# the run-once marker
# --------------------------------------------------------------------------


def test_has_adapted_follows_the_manifest(hardware_path):
    assert not adapt.has_adapted(hardware_path)
    hardware_path.write_text("model: ThinkPad\n")
    assert adapt.has_adapted(hardware_path)


# --------------------------------------------------------------------------
# loading the manifest back into later sessions
# --------------------------------------------------------------------------


def test_hardware_context_round_trips(hardware_path):
    hardware_path.write_text("model: ThinkPad X220\nwifi: Intel 6205\n")

    context = adapt.load_hardware_context(hardware_path)

    assert "ThinkPad X220" in context
    assert "Intel 6205" in context


def test_missing_manifest_gives_no_context(hardware_path):
    assert adapt.load_hardware_context(hardware_path) is None


def test_corrupt_manifest_degrades_instead_of_raising(hardware_path):
    hardware_path.write_text("model: [unclosed\n  bracket: :\n")

    assert adapt.load_hardware_context(hardware_path) is None


def test_empty_manifest_gives_no_context(hardware_path):
    hardware_path.write_text("")

    assert adapt.load_hardware_context(hardware_path) is None


def test_non_mapping_manifest_gives_no_context(hardware_path):
    hardware_path.write_text("- just\n- a list\n")

    assert adapt.load_hardware_context(hardware_path) is None


def test_hardware_context_is_capped(hardware_path):
    hardware_path.write_text("notes: " + "x" * 40_000 + "\n")

    context = adapt.load_hardware_context(hardware_path)

    assert len(context) <= adapt.MAX_HARDWARE_CHARS


# --------------------------------------------------------------------------
# running the sequence
# --------------------------------------------------------------------------


class FakeAgent:
    def __init__(self, on_send=None):
        self.sent: list[str] = []
        self._on_send = on_send

    def send(self, message: str) -> None:
        self.sent.append(message)
        if self._on_send:
            self._on_send()


def test_adapt_runs_once_and_not_again(monkeypatch, ui, hardware_path):
    monkeypatch.setattr(adapt, "collect_snapshot", lambda: "snapshot")
    agent = FakeAgent(on_send=lambda: hardware_path.write_text("model: test\n"))

    assert adapt.run_adapt(agent, ui, hardware_path) is True
    assert len(agent.sent) == 1

    assert adapt.run_adapt(agent, ui, hardware_path) is False
    assert len(agent.sent) == 1


def test_adapt_warns_when_no_manifest_was_written(monkeypatch, ui, hardware_path):
    monkeypatch.setattr(adapt, "collect_snapshot", lambda: "snapshot")

    adapt.run_adapt(FakeAgent(), ui, hardware_path)

    assert any("hardware manifest" in w for w in ui.warnings)


def test_adapt_is_skipped_entirely_once_the_manifest_exists(monkeypatch, ui, hardware_path):
    hardware_path.write_text("model: test\n")

    def should_not_run():
        raise AssertionError("the snapshot must not be collected a second time")

    monkeypatch.setattr(adapt, "collect_snapshot", should_not_run)

    assert adapt.run_adapt(FakeAgent(), ui, hardware_path) is False


def test_adapt_never_stops_the_repl_opening(monkeypatch, ui, hardware_path):
    monkeypatch.setattr(adapt, "collect_snapshot", lambda: "snapshot")

    def explode():
        raise RuntimeError("API unreachable")

    ran = adapt.run_adapt(FakeAgent(on_send=explode), ui, hardware_path)

    assert ran is True
    assert any("did not finish" in w for w in ui.warnings)


# --------------------------------------------------------------------------
# what later sessions are told
# --------------------------------------------------------------------------


def test_system_prompt_carries_the_hardware_into_later_sessions(monkeypatch, hardware_path):
    from daemon import main

    hardware_path.write_text("model: ThinkPad X220\nwifi: Intel Centrino 6205\n")
    monkeypatch.setattr(adapt, "HARDWARE_PATH", hardware_path)

    prompt = main.build_system_prompt(None)

    assert "ThinkPad X220" in prompt
    assert "Intel Centrino 6205" in prompt


def test_system_prompt_says_nothing_about_hardware_before_first_adapt(monkeypatch, hardware_path):
    from daemon import main

    monkeypatch.setattr(adapt, "HARDWARE_PATH", hardware_path)

    prompt = main.build_system_prompt(None)

    assert "Hardware discovered" not in prompt


def test_manifest_context_and_hardware_context_coexist(monkeypatch, hardware_path, manifest):
    from daemon import main

    hardware_path.write_text("model: ThinkPad X220\n")
    monkeypatch.setattr(adapt, "HARDWARE_PATH", hardware_path)
    monkeypatch.setattr(manifest, "context", "This machine is a {distro} laptop.")

    prompt = main.build_system_prompt(manifest)

    assert "About this machine" in prompt
    assert "Hardware discovered" in prompt
    assert "ThinkPad X220" in prompt
