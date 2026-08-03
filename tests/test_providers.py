import json
import sys
import types

import pytest

from daemon.config import Config
from daemon.providers import LLMProvider, ProviderError


def make_provider(**overrides) -> LLMProvider:
    base = {
        "provider": "anthropic",
        "model": "claude-sonnet-5",
        "api_key_env": "AI_OS_TEST_KEY",
    }
    return LLMProvider(Config(**{**base, **overrides}))


def install_fake_litellm(monkeypatch, *, chunks=None, error=None):
    """Swap in a stub litellm so tests never touch the network."""
    calls = {}

    def completion(**kwargs):
        calls.update(kwargs)
        if error is not None:
            raise error
        if kwargs.get("stream"):
            return [
                types.SimpleNamespace(
                    choices=[types.SimpleNamespace(delta=types.SimpleNamespace(content=c))]
                )
                for c in (chunks or [])
            ]
        return types.SimpleNamespace(
            choices=[
                types.SimpleNamespace(
                    message=types.SimpleNamespace(content="".join(chunks or []))
                )
            ]
        )

    fake = types.ModuleType("litellm")
    fake.completion = completion
    fake.drop_params = False
    fake.suppress_debug_info = False
    monkeypatch.setitem(sys.modules, "litellm", fake)
    return calls


def test_model_string_gets_the_provider_prefix():
    assert make_provider().model_string == "anthropic/claude-sonnet-5"
    assert make_provider(provider="gemini", model="gemini-2.5-pro").model_string == (
        "gemini/gemini-2.5-pro"
    )


def test_openrouter_model_ids_keep_their_vendor_segment():
    provider = make_provider(provider="openrouter", model="anthropic/claude-sonnet-5")

    assert provider.model_string == "openrouter/anthropic/claude-sonnet-5"


def test_the_prefix_is_never_doubled():
    provider = make_provider(provider="openrouter", model="openrouter/anthropic/claude-sonnet-5")

    assert provider.model_string == "openrouter/anthropic/claude-sonnet-5"


def test_the_configured_provider_decides_the_route_not_the_model_id():
    """'anthropic/claude-sonnet-5' means Anthropic direct under one provider
    and an OpenRouter passthrough under another. The config decides."""
    direct = make_provider(provider="anthropic", model="claude-sonnet-5")
    via_openrouter = make_provider(provider="openrouter", model="anthropic/claude-sonnet-5")

    assert direct.model_string == "anthropic/claude-sonnet-5"
    assert via_openrouter.model_string == "openrouter/anthropic/claude-sonnet-5"


def test_check_ready_reports_the_missing_env_var(monkeypatch):
    monkeypatch.delenv("AI_OS_TEST_KEY", raising=False)

    assert "AI_OS_TEST_KEY" in make_provider().check_ready()


def test_check_ready_passes_when_key_is_set(monkeypatch):
    monkeypatch.setenv("AI_OS_TEST_KEY", "sk-test")

    assert make_provider().check_ready() is None


def test_stream_yields_text_and_forwards_the_key(monkeypatch):
    monkeypatch.setenv("AI_OS_TEST_KEY", "sk-test")
    calls = install_fake_litellm(monkeypatch, chunks=["Hel", "lo"])

    text = "".join(make_provider().stream([{"role": "user", "content": "hi"}]))

    assert text == "Hello"
    assert calls["model"] == "anthropic/claude-sonnet-5"
    assert calls["api_key"] == "sk-test"
    assert calls["stream"] is True


def test_complete_returns_the_message(monkeypatch):
    monkeypatch.setenv("AI_OS_TEST_KEY", "sk-test")
    install_fake_litellm(monkeypatch, chunks=["done"])

    assert make_provider().complete([{"role": "user", "content": "hi"}]) == "done"


def _delta(content=None, tool_calls=None):
    return types.SimpleNamespace(
        choices=[
            types.SimpleNamespace(
                delta=types.SimpleNamespace(content=content, tool_calls=tool_calls)
            )
        ]
    )


def _fragment(index, *, call_id=None, name=None, arguments=None):
    return types.SimpleNamespace(
        index=index,
        id=call_id,
        function=types.SimpleNamespace(name=name, arguments=arguments),
    )


def install_streaming_chunks(monkeypatch, chunks):
    fake = types.ModuleType("litellm")
    fake.completion = lambda **kwargs: iter(chunks)
    fake.drop_params = False
    fake.suppress_debug_info = False
    monkeypatch.setitem(sys.modules, "litellm", fake)


def test_tool_call_arguments_are_reassembled_across_chunks(monkeypatch):
    monkeypatch.setenv("AI_OS_TEST_KEY", "sk-test")
    install_streaming_chunks(
        monkeypatch,
        [
            _delta(content="Checking"),
            _delta(tool_calls=[_fragment(0, call_id="c1", name="run_command", arguments='{"cmd"')]),
            _delta(tool_calls=[_fragment(0, arguments=': "ls", "reason"')]),
            _delta(tool_calls=[_fragment(0, arguments=': "look"}')]),
        ],
    )
    streamed = []

    turn = make_provider().stream_turn([], tools=[], on_text=streamed.append)

    assert turn.text == "Checking"
    assert streamed == ["Checking"]
    assert len(turn.tool_calls) == 1
    call = turn.tool_calls[0]
    assert call.id == "c1"
    assert call.name == "run_command"
    assert json.loads(call.arguments) == {"cmd": "ls", "reason": "look"}


def test_parallel_tool_calls_stay_separate(monkeypatch):
    monkeypatch.setenv("AI_OS_TEST_KEY", "sk-test")
    install_streaming_chunks(
        monkeypatch,
        [
            _delta(tool_calls=[_fragment(0, call_id="a", name="read_file", arguments="{}")]),
            _delta(tool_calls=[_fragment(1, call_id="b", name="get_system_info", arguments="{}")]),
        ],
    )

    turn = make_provider().stream_turn([])

    assert [(c.id, c.name) for c in turn.tool_calls] == [
        ("a", "read_file"),
        ("b", "get_system_info"),
    ]


def test_turn_serialises_back_into_conversation_history(monkeypatch):
    monkeypatch.setenv("AI_OS_TEST_KEY", "sk-test")
    install_streaming_chunks(
        monkeypatch,
        [_delta(content="on it", tool_calls=[_fragment(0, call_id="a", name="read_file", arguments="{}")])],
    )

    message = make_provider().stream_turn([]).as_message()

    assert message["role"] == "assistant"
    assert message["content"] == "on it"
    assert message["tool_calls"][0]["function"]["name"] == "read_file"
    assert message["tool_calls"][0]["type"] == "function"


def test_text_only_turn_has_no_tool_calls_key(monkeypatch):
    monkeypatch.setenv("AI_OS_TEST_KEY", "sk-test")
    install_streaming_chunks(monkeypatch, [_delta(content="all good")])

    message = make_provider().stream_turn([]).as_message()

    assert "tool_calls" not in message
    assert message["content"] == "all good"


def test_max_tokens_is_always_bounded(monkeypatch):
    """Unset, LiteLLM asks for the model ceiling, which gateways price as
    worst-case up front and reject on a small balance."""
    monkeypatch.setenv("AI_OS_TEST_KEY", "sk-test")
    calls = install_fake_litellm(monkeypatch, chunks=["hi"])

    make_provider(max_tokens=2048).stream_turn([])

    assert calls["max_tokens"] == 2048


def test_tools_are_only_sent_when_there_are_some(monkeypatch):
    monkeypatch.setenv("AI_OS_TEST_KEY", "sk-test")
    calls = install_fake_litellm(monkeypatch, chunks=["hi"])

    make_provider().stream_turn([], tools=None)

    assert "tools" not in calls


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("invalid api key", "API key"),
        ("model not found", "not found"),
        ("connection refused", "reach the provider"),
    ],
)
def test_provider_errors_are_explained(monkeypatch, raw, expected):
    monkeypatch.setenv("AI_OS_TEST_KEY", "sk-test")
    install_fake_litellm(monkeypatch, error=RuntimeError(raw))

    with pytest.raises(ProviderError, match=expected):
        list(make_provider().stream([{"role": "user", "content": "hi"}]))


def test_openrouter_falls_back_to_the_vendor_price_table():
    """Nothing prices 'openrouter/google/...', but 'gemini/...' is in the table."""
    provider = make_provider(provider="openrouter", model="google/gemini-2.5-flash-lite")

    assert provider.pricing_candidates() == [
        "openrouter/google/gemini-2.5-flash-lite",
        "gemini/gemini-2.5-flash-lite",
    ]


def test_openrouter_anthropic_models_need_no_alias():
    provider = make_provider(provider="openrouter", model="anthropic/claude-sonnet-5")

    assert provider.pricing_candidates()[-1] == "anthropic/claude-sonnet-5"


def test_direct_providers_have_a_single_candidate():
    provider = make_provider(provider="anthropic", model="claude-sonnet-5")

    assert provider.pricing_candidates() == ["anthropic/claude-sonnet-5"]


def test_a_real_price_is_found_for_the_configured_model(monkeypatch):
    """Guards the whole chain against litellm's table moving under us."""
    import litellm

    monkeypatch.setenv("AI_OS_TEST_KEY", "sk-test")
    provider = make_provider(provider="openrouter", model="google/gemini-2.5-flash-lite")

    usage = provider._price(litellm, types.SimpleNamespace(prompt_tokens=1000, completion_tokens=100))

    assert usage.input_tokens == 1000
    assert usage.cost_usd > 0
