"""Config file handling, credential storage, and the first-run wizard.

Config lives at ~/.config/newton-os/config.yaml. Mutable state (audit log, backups,
memory db, hardware manifest) lives under ~/.newton-os/. Both are overridable with
NEWTON_CONFIG_DIR / NEWTON_STATE_DIR, which is what the tests use.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, ValidationError
from rich.console import Console
from rich.prompt import Confirm, Prompt

Provider = Literal["openrouter", "anthropic", "openai", "gemini"]

CONFIG_DIR = Path(os.environ.get("NEWTON_CONFIG_DIR", Path.home() / ".config" / "newton-os"))
CONFIG_PATH = CONFIG_DIR / "config.yaml"

STATE_DIR = Path(os.environ.get("NEWTON_STATE_DIR", Path.home() / ".newton-os"))
CREDENTIALS_PATH = STATE_DIR / "credentials.env"


class ConfigError(Exception):
    """Raised when the config file exists but cannot be used."""


@dataclass(frozen=True)
class ProviderInfo:
    label: str
    litellm_prefix: str
    default_model: str
    api_key_env: str
    keys_url: str


# Model IDs are passed through to LiteLLM as "<prefix>/<model>". The Anthropic
# default tracks the current Sonnet generation; the OpenAI/Gemini defaults are
# starting points — check the provider's docs and edit config.yaml if they have
# moved on.
#
# OpenRouter is listed first because one key reaches every vendor, which is the
# path of least resistance on a fresh machine. Its model ids are themselves
# "<vendor>/<model>", so the full string ends up "openrouter/anthropic/...".
PROVIDERS: dict[str, ProviderInfo] = {
    "openrouter": ProviderInfo(
        label="OpenRouter (one key, every vendor)",
        litellm_prefix="openrouter",
        default_model="anthropic/claude-sonnet-5",
        api_key_env="OPENROUTER_API_KEY",
        keys_url="https://openrouter.ai/keys",
    ),
    "anthropic": ProviderInfo(
        label="Anthropic (Claude)",
        litellm_prefix="anthropic",
        default_model="claude-sonnet-5",
        api_key_env="ANTHROPIC_API_KEY",
        keys_url="https://console.anthropic.com/settings/keys",
    ),
    "openai": ProviderInfo(
        label="OpenAI",
        litellm_prefix="openai",
        default_model="gpt-5",
        api_key_env="OPENAI_API_KEY",
        keys_url="https://platform.openai.com/api-keys",
    ),
    "gemini": ProviderInfo(
        label="Google Gemini",
        litellm_prefix="gemini",
        default_model="gemini-2.5-pro",
        api_key_env="GEMINI_API_KEY",
        keys_url="https://aistudio.google.com/apikey",
    ),
}


class Config(BaseModel):
    """The contents of config.yaml."""

    model_config = {"extra": "forbid"}

    provider: Provider = "anthropic"
    model: str = Field(min_length=1)
    api_key_env: str = Field(min_length=1)
    confirm_destructive: bool = True
    manifest: str = "laptop"
    #: Cap on a single reply. Left unset, LiteLLM asks for the model's ceiling
    #: (65k+), which gateways price as worst-case up front and reject on a
    #: small balance. A shell assistant never needs that much in one turn.
    max_tokens: int = Field(default=4096, gt=0)

    @property
    def provider_info(self) -> ProviderInfo:
        return PROVIDERS[self.provider]


def config_exists(path: Path | None = None) -> bool:
    return (path or CONFIG_PATH).exists()


def load_config(path: Path | None = None) -> Config:
    """Read and validate config.yaml. Raises ConfigError on anything unusable."""
    path = path or CONFIG_PATH
    try:
        raw = yaml.safe_load(path.read_text()) or {}
    except FileNotFoundError as exc:
        raise ConfigError(f"No config at {path}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path} is not valid YAML: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError(f"{path} should contain a mapping, got {type(raw).__name__}")

    try:
        return Config(**raw)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in e['loc']) or 'config'}: {e['msg']}"
            for e in exc.errors()
        )
        raise ConfigError(f"{path} is invalid — {problems}") from exc


def save_config(config: Config, path: Path | None = None) -> Path:
    path = path or CONFIG_PATH
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    body = yaml.safe_dump(config.model_dump(), sort_keys=False)
    path.write_text(f"# newton-os config — edit freely, the daemon re-reads it on start\n{body}")
    return path


def load_credentials(path: Path | None = None) -> None:
    """Load KEY=value lines from the credentials file into os.environ.

    Values already present in the environment win, so an exported key always
    overrides the stored one.
    """
    path = path or CREDENTIALS_PATH
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, _, value = line.partition("=")
        os.environ.setdefault(name.strip(), value.strip())


def store_credential(env_var: str, value: str, path: Path | None = None) -> Path:
    """Persist an API key to the 0600 credentials file and export it now."""
    path = path or CREDENTIALS_PATH
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)

    lines = []
    if path.exists():
        lines = [
            line
            for line in path.read_text().splitlines()
            if not line.strip().startswith(f"{env_var}=")
        ]
    lines.append(f"{env_var}={value}")
    path.write_text("\n".join(lines) + "\n")
    path.chmod(0o600)
    os.environ[env_var] = value
    return path


def run_first_run_wizard(console: Console, path: Path | None = None) -> Config:
    """Ask for a provider, model, and key; write config.yaml; return the config."""
    path = path or CONFIG_PATH

    console.print()
    console.print("[bold]First run.[/] Let's point this machine at a model.")
    console.print()
    for key, info in PROVIDERS.items():
        console.print(f"  [cyan]{key:<10}[/] {info.label}")
    console.print()

    provider = Prompt.ask(
        "Provider", choices=list(PROVIDERS), default="openrouter", console=console
    )
    info = PROVIDERS[provider]

    model = Prompt.ask("Model", default=info.default_model, console=console)
    api_key_env = Prompt.ask(
        "Read the API key from which environment variable?",
        default=info.api_key_env,
        console=console,
    )

    if not os.environ.get(api_key_env):
        console.print()
        console.print(f"[yellow]{api_key_env} is not set.[/] Get a key at {info.keys_url}")
        key = Prompt.ask(
            f"Paste your {info.label} key (blank to skip)",
            password=True,
            default="",
            show_default=False,
            console=console,
        ).strip()
        if key:
            stored = store_credential(api_key_env, key)
            console.print(f"[dim]Stored in {stored} (mode 600).[/]")
        else:
            console.print(f"[dim]Skipped — export {api_key_env} before chatting.[/]")

    confirm_destructive = Confirm.ask(
        "Require typed confirmation before destructive commands?",
        default=True,
        console=console,
    )

    config = Config(
        provider=provider,
        model=model,
        api_key_env=api_key_env,
        confirm_destructive=confirm_destructive,
        manifest="laptop",
    )
    saved = save_config(config, path)
    console.print(f"[green]Wrote {saved}[/]")
    console.print()
    return config
