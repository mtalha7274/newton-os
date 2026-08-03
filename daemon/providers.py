"""Provider layer — one LiteLLM call site for Anthropic, OpenAI, and Gemini.

Everything above this module speaks OpenAI-shaped message dicts; swapping
providers is a config change, not a code change.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator

from daemon.config import Config


class ProviderError(Exception):
    """A model call failed, with a message worth showing the user."""


@dataclass
class ToolCall:
    """One tool the model asked for, reassembled from streamed fragments."""

    id: str
    name: str
    arguments: str  # raw JSON; the registry validates it


@dataclass
class Usage:
    """What a turn cost. Zeros when the provider does not report it."""

    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0

    def __add__(self, other: "Usage") -> "Usage":
        return Usage(
            self.input_tokens + other.input_tokens,
            self.output_tokens + other.output_tokens,
            self.cost_usd + other.cost_usd,
        )

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    def render(self) -> str:
        if not self.total_tokens:
            return "usage not reported"
        cost = f", ${self.cost_usd:.4f}" if self.cost_usd else ""
        return f"{self.input_tokens} in / {self.output_tokens} out{cost}"


@dataclass
class AssistantTurn:
    """One assistant message: prose, tool calls, or both."""

    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)

    def as_message(self) -> dict[str, Any]:
        """The conversation-history form. LiteLLM translates this per provider."""
        message: dict[str, Any] = {"role": "assistant", "content": self.text or None}
        if self.tool_calls:
            message["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {"name": call.name, "arguments": call.arguments},
                }
                for call in self.tool_calls
            ]
        elif message["content"] is None:
            message["content"] = ""
        return message


def tool_result_message(call: ToolCall, content: str) -> dict[str, Any]:
    return {
        "role": "tool",
        "tool_call_id": call.id,
        "name": call.name,
        "content": content,
    }


class LLMProvider:
    def __init__(self, config: Config) -> None:
        self.config = config

    @property
    def model_string(self) -> str:
        """The LiteLLM model id, e.g. 'anthropic/claude-sonnet-5'.

        The prefix comes from the configured provider, never from guessing at
        the model id: OpenRouter's ids are themselves '<vendor>/<model>', so
        'anthropic/claude-sonnet-5' means two entirely different routes
        depending on which provider is configured.
        """
        prefix = self.config.provider_info.litellm_prefix
        model = self.config.model
        if model.startswith(f"{prefix}/"):
            return model
        return f"{prefix}/{model}"

    @property
    def api_key(self) -> str | None:
        return os.environ.get(self.config.api_key_env)

    def check_ready(self) -> str | None:
        """Return a human-readable problem, or None if we can make a call."""
        if not self.api_key:
            return (
                f"No API key: {self.config.api_key_env} is not set. "
                f"Export it, or re-run with --setup to store one."
            )
        return None

    def stream(self, messages: list[dict[str, Any]]) -> Iterator[str]:
        """Yield response text chunks as they arrive."""
        litellm = _load_litellm()
        try:
            response = litellm.completion(
                model=self.model_string,
                messages=messages,
                api_key=self.api_key,
                max_tokens=self.config.max_tokens,
                stream=True,
            )
            for chunk in response:
                delta = chunk.choices[0].delta
                text = getattr(delta, "content", None)
                if text:
                    yield text
        except Exception as exc:  # litellm raises a wide family of provider errors
            raise ProviderError(_explain(exc, self.model_string)) from exc

    def stream_turn(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        on_text: Callable[[str], None] | None = None,
    ) -> AssistantTurn:
        """Stream one assistant turn, reassembling any tool calls it contains.

        Text is handed to `on_text` as it arrives; tool-call fragments are
        accumulated by index (or id) because providers split the arguments
        JSON across chunks.
        """
        litellm = _load_litellm()
        kwargs: dict[str, Any] = {
            "model": self.model_string,
            "messages": messages,
            "api_key": self.api_key,
            "max_tokens": self.config.max_tokens,
            "stream": True,
            # Ask for a usage summary on the final chunk. Providers that do not
            # support it have the param dropped by litellm.drop_params.
            "stream_options": {"include_usage": True},
        }
        if tools:
            kwargs["tools"] = tools

        text_parts: list[str] = []
        pending: dict[Any, dict[str, str]] = {}
        usage = Usage()

        try:
            for chunk in litellm.completion(**kwargs):
                if reported := getattr(chunk, "usage", None):
                    usage = self._price(litellm, reported)
                choices = getattr(chunk, "choices", None)
                if not choices:
                    continue
                delta = getattr(choices[0], "delta", None)
                if delta is None:
                    continue

                if text := getattr(delta, "content", None):
                    text_parts.append(text)
                    if on_text:
                        on_text(text)

                for fragment in getattr(delta, "tool_calls", None) or []:
                    index = getattr(fragment, "index", None)
                    key = index if index is not None else (getattr(fragment, "id", None) or len(pending))
                    slot = pending.setdefault(key, {"id": "", "name": "", "arguments": ""})
                    if call_id := getattr(fragment, "id", None):
                        slot["id"] = call_id
                    function = getattr(fragment, "function", None)
                    if function is not None:
                        if name := getattr(function, "name", None):
                            slot["name"] = name
                        if arguments := getattr(function, "arguments", None):
                            slot["arguments"] += arguments
        except Exception as exc:
            raise ProviderError(_explain(exc, self.model_string)) from exc

        calls = [
            ToolCall(
                id=slot["id"] or f"call_{position}",
                name=slot["name"],
                arguments=slot["arguments"],
            )
            for position, (_, slot) in enumerate(sorted(pending.items(), key=lambda kv: str(kv[0])))
            if slot["name"]
        ]
        return AssistantTurn(text="".join(text_parts), tool_calls=calls, usage=usage)

    def pricing_candidates(self) -> list[str]:
        """Model ids to try against LiteLLM's price table, best first.

        Gateway ids are usually absent from it — nothing prices
        `openrouter/google/gemini-2.5-flash-lite` — but the vendor's own id
        underneath it is there. The result is an estimate at list price, which
        is worth more than silently reporting $0.00 on a real spend.
        """
        candidates = [self.model_string]

        prefix = self.config.provider_info.litellm_prefix
        if prefix == "openrouter":
            _, _, rest = self.model_string.partition("/")
            vendor, _, model = rest.partition("/")
            if model:
                aliases = {"google": "gemini", "meta-llama": "meta_llama"}
                candidates.append(f"{aliases.get(vendor, vendor)}/{model}")

        return candidates

    def _price(self, litellm, reported: Any) -> Usage:
        """Turn a provider usage object into tokens and dollars."""
        input_tokens = int(getattr(reported, "prompt_tokens", 0) or 0)
        output_tokens = int(getattr(reported, "completion_tokens", 0) or 0)

        for candidate in self.pricing_candidates():
            try:
                prompt_cost, completion_cost = litellm.cost_per_token(
                    model=candidate,
                    prompt_tokens=input_tokens,
                    completion_tokens=output_tokens,
                )
            except Exception:
                continue
            total = float(prompt_cost) + float(completion_cost)
            if total:
                return Usage(input_tokens, output_tokens, total)

        # Unknown model: report the tokens, which are real, and no price.
        return Usage(input_tokens, output_tokens, 0.0)

    def complete(self, messages: list[dict[str, Any]]) -> str:
        """Non-streaming call. Used by short internal prompts, not the REPL."""
        litellm = _load_litellm()
        try:
            response = litellm.completion(
                model=self.model_string,
                messages=messages,
                api_key=self.api_key,
                max_tokens=self.config.max_tokens,
            )
            return response.choices[0].message.content or ""
        except Exception as exc:
            raise ProviderError(_explain(exc, self.model_string)) from exc


def _load_litellm():
    """Import LiteLLM lazily — it is slow to import and noisy by default."""
    try:
        import litellm
    except ImportError as exc:  # pragma: no cover - depends on install state
        raise ProviderError(
            "litellm is not installed. Run: pip install -e ."
        ) from exc

    litellm.drop_params = True  # tolerate params a given provider doesn't accept
    litellm.suppress_debug_info = True

    # LiteLLM chats to stderr about things the user cannot act on — most
    # visibly a timeout fetching its remote price map, which only costs us a
    # cost estimate. Anything that actually matters is raised as an exception.
    logging.getLogger("LiteLLM").setLevel(logging.ERROR)

    return litellm


def _explain(exc: Exception, model: str) -> str:
    text = str(exc)
    lowered = text.lower()
    if "api key" in lowered or "authentication" in lowered or "401" in text:
        return f"Provider rejected the API key for {model}: {text}"
    if "credit" in lowered or "quota" in lowered or "402" in text or "billing" in lowered:
        return (
            f"Out of credit for a request this size on {model}. Lower max_tokens in "
            f"config.yaml, switch to a cheaper model, or top the account up."
        )
    if "rate limit" in lowered or "429" in text:
        return f"Rate limited by the provider on {model} — wait a moment and try again."
    if "not found" in lowered or "404" in text:
        return f"Model {model} was not found — check the model id in config.yaml: {text}"
    if "connection" in lowered or "timeout" in lowered:
        return f"Could not reach the provider (no internet?): {text}"
    return f"Model call failed ({model}): {text}"
