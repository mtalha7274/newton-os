import pytest
import yaml

from daemon.config import (
    PROVIDERS,
    Config,
    ConfigError,
    load_config,
    load_credentials,
    save_config,
    store_credential,
)


def make_config(**overrides) -> Config:
    base = {
        "provider": "anthropic",
        "model": "claude-sonnet-5",
        "api_key_env": "ANTHROPIC_API_KEY",
    }
    return Config(**{**base, **overrides})


def test_save_load_round_trip(tmp_path):
    path = tmp_path / "config.yaml"
    original = make_config(manifest="laptop", confirm_destructive=False)

    save_config(original, path)

    assert load_config(path) == original


def test_saved_file_is_readable_yaml(tmp_path):
    path = tmp_path / "config.yaml"
    save_config(make_config(), path)

    raw = yaml.safe_load(path.read_text())

    assert raw["provider"] == "anthropic"
    assert raw["confirm_destructive"] is True


def test_every_provider_default_builds_a_valid_config():
    for name, info in PROVIDERS.items():
        config = Config(
            provider=name, model=info.default_model, api_key_env=info.api_key_env
        )
        assert config.provider_info is info


def test_missing_file_raises_config_error(tmp_path):
    with pytest.raises(ConfigError):
        load_config(tmp_path / "nope.yaml")


def test_unknown_provider_is_rejected(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("provider: ollama\nmodel: llama3\napi_key_env: X\n")

    with pytest.raises(ConfigError):
        load_config(path)


def test_typo_in_key_is_rejected_not_ignored(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        "provider: anthropic\nmodel: claude-sonnet-5\n"
        "api_key_env: ANTHROPIC_API_KEY\nconfirm_destructve: false\n"
    )

    with pytest.raises(ConfigError):
        load_config(path)


def test_credentials_are_stored_private_and_loaded(tmp_path, monkeypatch):
    path = tmp_path / "credentials.env"
    monkeypatch.delenv("AI_OS_TEST_KEY", raising=False)

    store_credential("AI_OS_TEST_KEY", "sk-secret", path)

    assert path.stat().st_mode & 0o777 == 0o600
    monkeypatch.delenv("AI_OS_TEST_KEY")
    load_credentials(path)
    import os

    assert os.environ["AI_OS_TEST_KEY"] == "sk-secret"


def test_exported_key_wins_over_stored_key(tmp_path, monkeypatch):
    path = tmp_path / "credentials.env"
    path.write_text("AI_OS_TEST_KEY=stored\n")
    monkeypatch.setenv("AI_OS_TEST_KEY", "exported")

    load_credentials(path)

    import os

    assert os.environ["AI_OS_TEST_KEY"] == "exported"
