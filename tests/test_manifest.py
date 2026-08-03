import pytest

from daemon.tools.registry import (
    ManifestError,
    ToolRegistry,
    available_manifests,
    load_manifest,
)


def test_laptop_manifest_ships_and_parses():
    manifest = load_manifest("laptop")

    assert manifest.machine_class == "laptop"
    assert "run_command" in manifest.tools
    assert manifest.denylist  # a manifest with no denylist is a bug, not a choice


def test_laptop_is_listed():
    assert "laptop" in available_manifests()


def test_unknown_manifest_names_the_alternatives(tmp_path):
    (tmp_path / "drone.yaml").write_text("machine_class: drone\n")

    with pytest.raises(ManifestError, match="drone"):
        load_manifest("laptop", tmp_path)


def test_malformed_manifest_raises(tmp_path):
    (tmp_path / "broken.yaml").write_text("machine_class: [not, a, string]\n")

    with pytest.raises(ManifestError):
        load_manifest("broken", tmp_path)


def test_registry_reports_tools_the_daemon_does_not_implement():
    manifest = load_manifest("laptop")
    registry = ToolRegistry()

    # Phase 0 registers nothing, so every manifest tool is still missing.
    assert registry.missing_for(manifest) == manifest.tools
