"""Manifest loading, tool schemas, and tool dispatch.

The daemon is hardware-agnostic; the manifest says what this machine can do.
A laptop loads system tools. A Pi on a drone would load MAVLink tools. Same
daemon, different manifest.

Dispatch is the one door between the model and the machine: arguments are
validated against the tool's Pydantic model, the gate reviews the action, the
handler runs, and the audit log gets the result — in that order, always.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import yaml
from pydantic import BaseModel, Field, ValidationError

MANIFEST_DIR = Path(__file__).parent / "manifests"


class ManifestError(Exception):
    """Raised when a manifest is missing or malformed."""


class Manifest(BaseModel):
    """One machine class: which tools exist, what the AI should know, what's banned."""

    model_config = {"extra": "forbid"}

    machine_class: str
    tools: list[str] = Field(default_factory=list)
    context: str = ""
    denylist: list[str] = Field(default_factory=list)

    def render_context(self, facts: dict[str, str]) -> str:
        """Fill {pkg}-style placeholders from detected machine facts.

        Unknown placeholders are left as-is rather than raising: a manifest
        that mentions a fact this daemon cannot detect should still load.
        """
        return self.context.format_map(_LenientFacts(facts)).strip()


class _LenientFacts(dict):
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def available_manifests(directory: Path | None = None) -> list[str]:
    directory = directory or MANIFEST_DIR
    if not directory.exists():
        return []
    return sorted(p.stem for p in directory.glob("*.yaml"))


def load_manifest(name: str, directory: Path | None = None) -> Manifest:
    directory = directory or MANIFEST_DIR
    path = directory / f"{name}.yaml"
    try:
        raw = yaml.safe_load(path.read_text()) or {}
    except FileNotFoundError as exc:
        known = ", ".join(available_manifests(directory)) or "none"
        raise ManifestError(f"No manifest named '{name}' in {directory} (have: {known})") from exc
    except yaml.YAMLError as exc:
        raise ManifestError(f"{path} is not valid YAML: {exc}") from exc

    try:
        return Manifest(**raw)
    except ValidationError as exc:
        raise ManifestError(f"{path} is invalid: {exc}") from exc


@dataclass
class ToolResult:
    """What a handler gives back: content for the model, a line for the user."""

    content: str
    exit_code: int | None = None
    is_error: bool = False
    summary: str = ""


@dataclass
class ToolSpec:
    """A tool the daemon can run.

    `review` is what makes an action gated: it returns the gate's Verdict and
    is responsible for showing the user what is about to happen. Tools without
    one are read-only by construction.
    """

    name: str
    description: str
    input_model: type[BaseModel]
    handler: Callable[[BaseModel], ToolResult]
    review: Callable[[BaseModel, Any], Any] | None = None
    label: Callable[[BaseModel], str] | None = None

    def schema(self) -> dict[str, Any]:
        """The provider-facing tool schema, derived from the input model."""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": _clean_schema(self.input_model.model_json_schema()),
            },
        }

    def describe(self, args: BaseModel) -> str:
        if self.label:
            return self.label(args)
        payload = args.model_dump(exclude_none=True)
        compact = ", ".join(f"{k}={_short(v)}" for k, v in payload.items())
        return f"{self.name}({compact})"


def _short(value: Any, limit: int = 200) -> str:
    """Bounded, but generous: this string is what lands in the audit log, and a
    truncated path is useless when you are working out what touched what."""
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[:limit] + "…"


def _clean_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Drop Pydantic's cosmetic keys; providers only need the shape."""
    cleaned = {k: v for k, v in schema.items() if k != "title"}
    if properties := cleaned.get("properties"):
        cleaned["properties"] = {
            name: {k: v for k, v in prop.items() if k != "title"}
            for name, prop in properties.items()
        }
    return cleaned


class ToolRegistry:
    """Holds the tool implementations, and is the only path from model to machine."""

    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec) -> None:
        self._tools[spec.name] = spec

    def names(self) -> list[str]:
        return sorted(self._tools)

    def missing_for(self, manifest: Manifest) -> list[str]:
        """Tools the manifest asks for that the daemon does not implement."""
        return [name for name in manifest.tools if name not in self._tools]

    def schemas_for(self, manifest: Manifest | None) -> list[dict[str, Any]]:
        """Schemas for the tools this manifest enables, in manifest order."""
        if manifest is None:
            return [spec.schema() for _, spec in sorted(self._tools.items())]
        return [self._tools[name].schema() for name in manifest.tools if name in self._tools]

    def dispatch(self, name: str, arguments: str, gate) -> ToolResult:
        """Validate, review, execute, audit. Errors come back as tool results,
        not exceptions, so the model can see what it got wrong and retry."""
        spec = self._tools.get(name)
        if spec is None:
            return ToolResult(
                content=f"No tool named {name!r}. Available: {', '.join(self.names())}.",
                is_error=True,
                summary=f"unknown tool {name}",
            )

        try:
            payload = json.loads(arguments) if arguments.strip() else {}
        except json.JSONDecodeError as exc:
            return ToolResult(
                content=f"Arguments for {name} were not valid JSON: {exc}",
                is_error=True,
                summary="bad arguments",
            )
        if not isinstance(payload, dict):
            return ToolResult(
                content=f"Arguments for {name} must be a JSON object.",
                is_error=True,
                summary="bad arguments",
            )

        try:
            args = spec.input_model(**payload)
        except ValidationError as exc:
            problems = "; ".join(
                f"{'.'.join(str(p) for p in e['loc']) or 'input'}: {e['msg']}"
                for e in exc.errors()
            )
            return ToolResult(
                content=f"Invalid arguments for {name} — {problems}",
                is_error=True,
                summary="bad arguments",
            )

        label = spec.describe(args)
        reason = getattr(args, "reason", None)

        verdict = spec.review(args, gate) if spec.review else None
        if verdict is not None and not verdict.allowed:
            return ToolResult(
                content=(
                    f"Not executed — {verdict.explanation}. "
                    "Do not try to work around this; explain or offer an alternative."
                ),
                is_error=True,
                summary="blocked by the safety gate",
            )

        result = spec.handler(args)
        gate.record(
            label,
            verdict.risk if verdict is not None else "safe",
            reason,
            exit_code=result.exit_code,
        )
        return result


def default_registry() -> ToolRegistry:
    """The v1 tool set from the plan."""
    from daemon.tools import system  # local import: system imports this module

    return system.register_all(ToolRegistry())
