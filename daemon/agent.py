"""The agent loop.

Send conversation + tool schemas -> if the model returns tool calls, execute
them through the safety gate -> append results -> repeat until the model
returns text only. Capped at MAX_TOOL_ITERATIONS round trips per user message
so a confused model cannot run away.

The agent also owns the session's memory: facts recalled into the system prompt
at the start, and distilled back out at the end.
"""

from __future__ import annotations

import uuid
from typing import Any

from daemon.memory import Memory, distillation_prompt, parse_distillation
from daemon.providers import LLMProvider, ProviderError, Usage, tool_result_message
from daemon.safety import ConfirmationGate
from daemon.tools.registry import Manifest, ToolRegistry
from daemon.ui import UI

#: Cap tool round-trips per user message.
MAX_TOOL_ITERATIONS = 15

#: Conversation turns kept in context. Older rounds are dropped whole, from the
#: front, so a tool result is never left without the call that produced it.
MAX_HISTORY_MESSAGES = 40

#: Facts injected into the system prompt at session start.
MAX_RECALLED_FACTS = 25


class Agent:
    def __init__(
        self,
        provider: LLMProvider,
        registry: ToolRegistry,
        manifest: Manifest | None,
        system_prompt: str,
        gate: ConfirmationGate,
        ui: UI,
        memory: Memory | None = None,
    ) -> None:
        self.provider = provider
        self.registry = registry
        self.manifest = manifest
        self.base_system_prompt = system_prompt
        self.gate = gate
        self.ui = ui
        self.memory = memory
        self.messages: list[dict[str, Any]] = []
        self.usage = Usage()
        self.conversation_id = ""
        self.reset(distil=False)

    # -- session lifecycle ---------------------------------------------------

    def reset(self, *, distil: bool = True) -> None:
        """End the current conversation and start a fresh one."""
        if distil:
            self.remember()

        self.messages = []
        self.usage = Usage()
        self.conversation_id = uuid.uuid4().hex[:8]
        self.gate.conversation_id = self.conversation_id
        self.system_prompt = self._build_system_prompt()

        if self.memory:
            self.memory.start_session(self.conversation_id, self.provider.model_string)

    def _build_system_prompt(self) -> str:
        """The base prompt plus whatever this machine has already taught us."""
        if not self.memory:
            return self.base_system_prompt

        facts = self.memory.all_facts(kind="fact", limit=MAX_RECALLED_FACTS)
        faults = self.memory.all_facts(kind="fault", limit=MAX_RECALLED_FACTS)
        if not facts and not faults:
            return self.base_system_prompt

        sections = [self.base_system_prompt]
        if facts:
            body = "\n".join(f"- {f.render()}" for f in facts)
            sections.append(f"What you already know about this machine:\n{body}")
        if faults:
            body = "\n".join(f"- {f.render()}" for f in faults)
            sections.append(
                "Problems this machine has had before. Check these first when the "
                f"symptoms look familiar:\n{body}"
            )
        return "\n\n".join(sections)

    def remember(self) -> tuple[int, int]:
        """Distil the session into durable facts. Returns (facts, faults) stored.

        One extra model call, best effort: a memory that fails must never take
        the session's real work down with it.
        """
        if not self.memory:
            return 0, 0

        self.memory.end_session(
            self.conversation_id,
            self.messages,
            input_tokens=self.usage.input_tokens,
            output_tokens=self.usage.output_tokens,
            cost_usd=self.usage.cost_usd,
        )

        if not any(m.get("role") == "user" for m in self.messages):
            return 0, 0
        if self.provider.check_ready():
            return 0, 0

        known = [fact.text for fact in self.memory.all_facts()]
        try:
            reply = self.provider.complete(distillation_prompt(self.messages, known))
        except Exception:
            # Deliberately broad: distillation is an optional extra call at the
            # end of real work. Nothing it can do is worth losing the session.
            return 0, 0

        facts, faults = parse_distillation(reply)
        stored_facts = sum(
            self.memory.add_fact(text, session_id=self.conversation_id) for text in facts
        )
        stored_faults = sum(
            self.memory.add_fact(
                fault["symptom"],
                kind="fault",
                detail=fault["fix"] or None,
                session_id=self.conversation_id,
            )
            for fault in faults
        )
        return stored_facts, stored_faults

    # -- the loop ------------------------------------------------------------

    @property
    def tools(self) -> list[dict[str, Any]]:
        return self.registry.schemas_for(self.manifest)

    def send(self, user_message: str) -> None:
        """Run one user turn to completion, rendering as it goes."""
        # Everything this turn appends is provisional until the turn completes;
        # a failure restores the history exactly as it was, leaving no tool call
        # without its result and no half-asked question.
        snapshot = list(self.messages)

        self.messages.append({"role": "user", "content": user_message})
        self._recall_for(user_message)
        tools = self.tools

        for _ in range(MAX_TOOL_ITERATIONS):
            self._trim()
            conversation = [{"role": "system", "content": self.system_prompt}, *self.messages]

            try:
                turn = self.provider.stream_turn(
                    conversation, tools=tools, on_text=self.ui.stream_text
                )
            except ProviderError as exc:
                self.ui.end_stream()
                self.ui.error(str(exc))
                self.messages = snapshot
                return

            self.usage = self.usage + turn.usage
            self.ui.end_stream()

            if not turn.text and not turn.tool_calls:
                # Providers surface a mid-stream upstream failure as a finished
                # turn with nothing in it. Saying nothing at all is the one
                # response the user cannot act on, so name it.
                self.ui.warn(
                    "The provider returned an empty response — usually a transient "
                    "upstream error. Nothing ran; ask again."
                )
                self.messages = snapshot
                return

            self.messages.append(turn.as_message())

            if not turn.tool_calls:
                return

            for call in turn.tool_calls:
                result = self.registry.dispatch(call.name, call.arguments, self.gate)
                if result.summary:
                    self.ui.show_result(result.summary, ok=not result.is_error)
                self.messages.append(tool_result_message(call, result.content))

        self.ui.warn(
            f"Stopped after {MAX_TOOL_ITERATIONS} tool calls without a final answer. "
            "Say 'continue' to let it keep going."
        )

    def observe(self, command: str, output: str) -> None:
        """Record something the *user* did, so the AI sees the same terminal."""
        self.messages.append(
            {
                "role": "user",
                "content": (
                    f"[The user ran this themselves in the shell]\n$ {command}\n{output}"
                ),
            }
        )

    # -- context management --------------------------------------------------

    def _recall_for(self, user_message: str) -> None:
        """Surface past faults whose symptoms match what was just described."""
        if not self.memory:
            return
        related = self.memory.recall(user_message, limit=3, kind="fault")
        if not related:
            return

        body = "\n".join(f"- {fact.render()}" for fact in related)
        self.messages.append(
            {
                "role": "user",
                "content": (
                    "[machine memory] This has come up before on this machine. "
                    f"Verify before assuming it is the same cause:\n{body}"
                ),
            }
        )

    def _trim(self) -> None:
        """Drop the oldest complete rounds once history gets long."""
        if len(self.messages) <= MAX_HISTORY_MESSAGES:
            return

        cut = len(self.messages) - MAX_HISTORY_MESSAGES
        while cut < len(self.messages) and self.messages[cut].get("role") != "user":
            cut += 1
        if cut < len(self.messages):
            self.messages = self.messages[cut:]
