import json

import pytest

from daemon.agent import MAX_TOOL_ITERATIONS, Agent
from daemon.config import Config
from daemon.providers import AssistantTurn, LLMProvider, ProviderError, ToolCall
from daemon.tools.registry import default_registry


class ScriptedProvider(LLMProvider):
    """Replays a fixed list of assistant turns; records what it was sent.

    Subclasses the real provider so model-string resolution, key lookup, and
    readiness behave exactly as in production — only the network is scripted.
    """

    def __init__(self, turns, *, raises=None, config=None, completion=""):
        super().__init__(
            config
            or Config(provider="anthropic", model="test-model", api_key_env="AI_OS_TEST_KEY")
        )
        self.turns = list(turns)
        self.raises = raises
        self.completion = completion
        self.calls = []

    def check_ready(self):
        return None  # no key needed to replay a script

    def complete(self, messages):
        self.calls.append({"messages": messages, "tools": None, "kind": "complete"})
        return self.completion

    def stream_turn(self, messages, tools=None, on_text=None):
        self.calls.append({"messages": [dict(m) for m in messages], "tools": tools})
        if self.raises:
            raise self.raises
        turn = self.turns.pop(0) if self.turns else AssistantTurn(text="done")
        if on_text and turn.text:
            on_text(turn.text)
        return turn


def build_agent(provider, gate, ui, manifest):
    return Agent(
        provider=provider,
        registry=default_registry(),
        manifest=manifest,
        system_prompt="you are a test",
        gate=gate,
        ui=ui,
    )


def echo_call(text="hi", call_id="call_1"):
    return ToolCall(
        id=call_id,
        name="run_command",
        arguments=json.dumps({"cmd": f"echo {text}", "reason": "testing"}),
    )


def test_plain_answer_needs_one_round_trip(gate, ui, manifest):
    provider = ScriptedProvider([AssistantTurn(text="Nothing is wrong.")])
    agent = build_agent(provider, gate, ui, manifest)

    agent.send("how are the logs?")

    assert ui.text == "Nothing is wrong."
    assert len(provider.calls) == 1
    assert [m["role"] for m in agent.messages] == ["user", "assistant"]


def test_tool_call_is_executed_and_fed_back(gate, ui, manifest):
    provider = ScriptedProvider(
        [
            AssistantTurn(text="Let me check.", tool_calls=[echo_call("hello")]),
            AssistantTurn(text="It said hello."),
        ]
    )
    agent = build_agent(provider, gate, ui, manifest)

    agent.send("say hello")

    assert [m["role"] for m in agent.messages] == ["user", "assistant", "tool", "assistant"]
    tool_message = agent.messages[2]
    assert tool_message["tool_call_id"] == "call_1"
    assert "hello" in tool_message["content"]
    # the second request carried the tool result back to the model
    assert provider.calls[1]["messages"][-1]["role"] == "tool"


def test_parallel_tool_calls_all_get_results(gate, ui, manifest):
    provider = ScriptedProvider(
        [
            AssistantTurn(tool_calls=[echo_call("one", "a"), echo_call("two", "b")]),
            AssistantTurn(text="both done"),
        ]
    )
    agent = build_agent(provider, gate, ui, manifest)

    agent.send("do both")

    tool_ids = [m["tool_call_id"] for m in agent.messages if m["role"] == "tool"]
    assert tool_ids == ["a", "b"]


def test_declined_command_reports_back_instead_of_dying(gate, ui, manifest):
    ui.confirm_answer = False
    provider = ScriptedProvider(
        [
            AssistantTurn(
                tool_calls=[
                    ToolCall(
                        id="rm1",
                        name="run_command",
                        arguments=json.dumps({"cmd": "rm -rf ~/notes", "reason": "cleanup"}),
                    )
                ]
            ),
            AssistantTurn(text="Understood, leaving it alone."),
        ]
    )
    agent = build_agent(provider, gate, ui, manifest)

    agent.send("clean up my notes")

    tool_message = next(m for m in agent.messages if m["role"] == "tool")
    assert "declined" in tool_message["content"]
    assert ui.text.endswith("Understood, leaving it alone.")


def test_the_system_prompt_is_sent_but_not_stored(gate, ui, manifest):
    provider = ScriptedProvider([AssistantTurn(text="ok")])
    agent = build_agent(provider, gate, ui, manifest)

    agent.send("hi")

    assert provider.calls[0]["messages"][0] == {"role": "system", "content": "you are a test"}
    assert all(m["role"] != "system" for m in agent.messages)


def test_only_manifest_tools_are_offered(gate, ui, manifest):
    manifest.tools = ["read_file"]
    provider = ScriptedProvider([AssistantTurn(text="ok")])
    agent = build_agent(provider, gate, ui, manifest)

    agent.send("hi")

    offered = [t["function"]["name"] for t in provider.calls[0]["tools"]]
    assert offered == ["read_file"]


def test_runaway_loop_is_capped(gate, ui, manifest):
    provider = ScriptedProvider([AssistantTurn(tool_calls=[echo_call()]) for _ in range(50)])
    agent = build_agent(provider, gate, ui, manifest)

    agent.send("loop forever")

    assert len(provider.calls) == MAX_TOOL_ITERATIONS
    assert any("Stopped after" in w for w in ui.warnings)


def test_provider_failure_is_reported_and_history_stays_valid(gate, ui, manifest):
    provider = ScriptedProvider([], raises=ProviderError("no internet"))
    agent = build_agent(provider, gate, ui, manifest)

    agent.send("what is wrong")

    assert ui.errors == ["no internet"]
    assert agent.messages == []  # the unanswered user turn was rewound


def test_failure_mid_tool_loop_leaves_no_dangling_call(gate, ui, manifest):
    class FailsOnSecondCall(ScriptedProvider):
        def stream_turn(self, messages, tools=None, on_text=None):
            if len(self.calls) == 1:
                self.calls.append({"messages": messages, "tools": tools})
                raise ProviderError("connection dropped")
            return super().stream_turn(messages, tools, on_text)

    provider = FailsOnSecondCall([AssistantTurn(tool_calls=[echo_call()])])
    agent = build_agent(provider, gate, ui, manifest)

    agent.send("run something")

    roles = [m["role"] for m in agent.messages]
    assert "tool" not in roles
    assert not any(m.get("tool_calls") for m in agent.messages)


def test_empty_turn_is_surfaced_not_swallowed(gate, ui, manifest):
    """A provider error mid-stream arrives as a finished turn with nothing in
    it. The user must not be left staring at a blank prompt."""
    provider = ScriptedProvider([AssistantTurn(text="", tool_calls=[])])
    agent = build_agent(provider, gate, ui, manifest)

    agent.send("what is wrong")

    assert any("empty response" in w for w in ui.warnings)
    assert agent.messages == []  # nothing half-written left in the history


def test_empty_turn_mid_loop_leaves_no_dangling_tool_call(gate, ui, manifest):
    provider = ScriptedProvider(
        [AssistantTurn(tool_calls=[echo_call()]), AssistantTurn(text="", tool_calls=[])]
    )
    agent = build_agent(provider, gate, ui, manifest)

    agent.send("run something")

    assert any("empty response" in w for w in ui.warnings)
    assert not any(m.get("tool_calls") for m in agent.messages)
    assert all(m["role"] != "tool" for m in agent.messages)


def test_reset_clears_history_and_starts_a_new_conversation_id(gate, ui, manifest):
    provider = ScriptedProvider([AssistantTurn(text="ok")])
    agent = build_agent(provider, gate, ui, manifest)
    agent.send("hi")
    first_id = agent.conversation_id

    agent.reset()

    assert agent.messages == []
    assert agent.conversation_id != first_id
    assert gate.conversation_id == agent.conversation_id


# -- memory integration -----------------------------------------------------


def test_known_facts_are_injected_into_the_system_prompt(gate, ui, manifest, tmp_path):
    from daemon.memory import Memory

    memory = Memory(tmp_path / "m.db")
    memory.add_fact("the user prefers ripgrep over grep")
    memory.add_fact("wifi drops after suspend", kind="fault", detail="reload iwlwifi")

    provider = ScriptedProvider([AssistantTurn(text="ok")])
    agent = Agent(provider, default_registry(), manifest, "base", gate, ui, memory=memory)
    agent.send("hello")

    system = provider.calls[0]["messages"][0]["content"]
    assert "ripgrep" in system
    assert "wifi drops after suspend" in system
    assert "reload iwlwifi" in system


def test_a_matching_past_fault_is_recalled_for_the_question(gate, ui, manifest, tmp_path):
    from daemon.memory import Memory

    memory = Memory(tmp_path / "m.db")
    memory.add_fact("wifi drops after suspend", kind="fault", detail="reload iwlwifi")

    provider = ScriptedProvider([AssistantTurn(text="ok")])
    agent = Agent(provider, default_registry(), manifest, "base", gate, ui, memory=memory)
    agent.send("my wifi died again after closing the lid")

    recalled = [m for m in agent.messages if "machine memory" in str(m.get("content"))]
    assert len(recalled) == 1
    assert "reload iwlwifi" in recalled[0]["content"]


def test_unrelated_questions_do_not_drag_in_old_faults(gate, ui, manifest, tmp_path):
    from daemon.memory import Memory

    memory = Memory(tmp_path / "m.db")
    memory.add_fact("wifi drops after suspend", kind="fault", detail="reload iwlwifi")

    provider = ScriptedProvider([AssistantTurn(text="ok")])
    agent = Agent(provider, default_registry(), manifest, "base", gate, ui, memory=memory)
    agent.send("what time is it in Tokyo")

    assert not any("machine memory" in str(m.get("content")) for m in agent.messages)


def test_remember_distils_the_session_into_memory(gate, ui, manifest, tmp_path):
    from daemon.memory import Memory

    memory = Memory(tmp_path / "m.db")
    provider = ScriptedProvider(
        [AssistantTurn(text="fixed it")],
        completion='{"facts": ["the user runs zsh"], '
        '"faults": [{"symptom": "fan loud", "fix": "reset the SMC"}]}',
    )
    agent = Agent(provider, default_registry(), manifest, "base", gate, ui, memory=memory)
    agent.send("the fan is loud")

    facts, faults = agent.remember()

    assert (facts, faults) == (1, 1)
    assert "the user runs zsh" in [f.text for f in memory.all_facts(kind="fact")]
    assert memory.all_facts(kind="fault")[0].detail == "reset the SMC"


def test_a_session_with_no_user_turn_is_not_distilled(gate, ui, manifest, tmp_path):
    from daemon.memory import Memory

    memory = Memory(tmp_path / "m.db")
    provider = ScriptedProvider([], completion='{"facts": ["should not be stored"]}')
    agent = Agent(provider, default_registry(), manifest, "base", gate, ui, memory=memory)

    assert agent.remember() == (0, 0)
    assert memory.all_facts() == []


def test_a_broken_distillation_never_takes_the_session_down(gate, ui, manifest, tmp_path):
    from daemon.memory import Memory

    class Exploding(ScriptedProvider):
        def complete(self, messages):
            raise RuntimeError("provider melted")

    memory = Memory(tmp_path / "m.db")
    agent = Agent(
        Exploding([AssistantTurn(text="ok")]),
        default_registry(), manifest, "base", gate, ui, memory=memory,
    )
    agent.send("hi")

    assert agent.remember() == (0, 0)  # no exception escapes


def test_usage_accumulates_over_a_turn(gate, ui, manifest):
    from daemon.providers import Usage

    provider = ScriptedProvider(
        [
            AssistantTurn(tool_calls=[echo_call()], usage=Usage(10, 5, 0.01)),
            AssistantTurn(text="done", usage=Usage(20, 7, 0.02)),
        ]
    )
    agent = build_agent(provider, gate, ui, manifest)

    agent.send("run something")

    assert agent.usage.input_tokens == 30
    assert agent.usage.output_tokens == 12
    assert agent.usage.cost_usd == pytest.approx(0.03)


# -- trimming ---------------------------------------------------------------


def test_long_conversations_are_trimmed_from_the_front(gate, ui, manifest):
    from daemon.agent import MAX_HISTORY_MESSAGES

    provider = ScriptedProvider([AssistantTurn(text="ok") for _ in range(200)])
    agent = build_agent(provider, gate, ui, manifest)

    for i in range(MAX_HISTORY_MESSAGES):
        agent.send(f"message {i}")

    assert len(agent.messages) <= MAX_HISTORY_MESSAGES + 2


def test_trimming_never_orphans_a_tool_result(gate, ui, manifest):
    provider = ScriptedProvider(
        [AssistantTurn(tool_calls=[echo_call()]), AssistantTurn(text="ok")] * 100
    )
    agent = build_agent(provider, gate, ui, manifest)

    for i in range(30):
        agent.send(f"do thing {i}")

    # the history must never begin with a tool result whose call was trimmed away
    assert agent.messages[0]["role"] == "user"
