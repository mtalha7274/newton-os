import pytest

from daemon.memory import Memory, distillation_prompt, parse_distillation


@pytest.fixture
def memory(tmp_path) -> Memory:
    return Memory(tmp_path / "memory.db")


def test_db_is_created_private(memory):
    memory.add_fact("this laptop suspends badly")

    assert memory.path.exists()
    assert memory.path.stat().st_mode & 0o777 == 0o600


def test_facts_round_trip(memory):
    memory.add_fact("the user prefers ripgrep over grep")

    assert [f.text for f in memory.all_facts()] == ["the user prefers ripgrep over grep"]


def test_the_same_fact_is_not_learned_twice(memory):
    assert memory.add_fact("wifi drops after suspend") is True
    assert memory.add_fact("wifi drops after suspend") is False
    assert len(memory.all_facts()) == 1


def test_faults_carry_their_fix_and_render_with_a_date(memory):
    memory.add_fact("fan runs constantly", kind="fault", detail="reset the SMC")

    fault = memory.all_facts(kind="fault")[0]
    assert fault.detail == "reset the SMC"
    assert "fixed by: reset the SMC" in fault.render()
    assert fault.render().startswith("[20")


def test_unresolved_faults_say_so(memory):
    memory.add_fact("random freezes", kind="fault")

    assert "unresolved" in memory.all_facts(kind="fault")[0].render()


def test_facts_and_faults_are_separate_kinds(memory):
    memory.add_fact("user prefers zsh")
    memory.add_fact("bluetooth drops", kind="fault", detail="reload the module")

    assert len(memory.all_facts(kind="fact")) == 1
    assert len(memory.all_facts(kind="fault")) == 1
    assert len(memory.all_facts()) == 2


def test_forget_removes_a_fact(memory):
    memory.add_fact("wrong thing")
    fact_id = memory.conn.execute("SELECT id FROM facts").fetchone()[0]

    assert memory.forget(fact_id) is True
    assert memory.all_facts() == []
    assert memory.forget(9999) is False


# -- recall -----------------------------------------------------------------


def test_recall_finds_faults_by_shared_vocabulary(memory):
    memory.add_fact("wifi drops after suspend", kind="fault", detail="reload iwlwifi")
    memory.add_fact("printer queue jams", kind="fault", detail="restart cups")

    hits = memory.recall("my wifi stopped working when I closed the lid", kind="fault")

    assert [h.text for h in hits] == ["wifi drops after suspend"]


def test_recall_matches_against_the_fix_too(memory):
    memory.add_fact("no sound on boot", kind="fault", detail="reload snd_hda_intel")

    assert memory.recall("snd_hda_intel keeps failing")


def test_recall_returns_nothing_for_unrelated_questions(memory):
    memory.add_fact("wifi drops after suspend", kind="fault", detail="reload iwlwifi")

    assert memory.recall("what time is it in Tokyo") == []


def test_recall_ignores_filler_words(memory):
    memory.add_fact("wifi drops after suspend", kind="fault")

    # "is", "the", "machine" alone must not be enough to match
    assert memory.recall("is the machine on") == []


def test_recall_is_bounded(memory):
    for i in range(20):
        memory.add_fact(f"wifi problem number {i}", kind="fault")

    assert len(memory.recall("wifi problem", limit=3, kind="fault")) == 3


# -- sessions ---------------------------------------------------------------


def test_session_usage_accumulates_across_sessions(memory):
    for i in range(2):
        memory.start_session(f"s{i}", "test/model")
        memory.end_session(f"s{i}", [{"role": "user", "content": "hi"}], cost_usd=0.01)

    assert memory.session_count() == 2
    assert memory.total_spend() == pytest.approx(0.02)


def test_transcript_survives_the_round_trip(memory):
    memory.start_session("s1", "test/model")
    memory.end_session("s1", [{"role": "user", "content": "hello"}], input_tokens=5)

    row = memory.conn.execute("SELECT transcript, input_tokens FROM sessions").fetchone()
    assert "hello" in row["transcript"]
    assert row["input_tokens"] == 5


# -- distillation -----------------------------------------------------------


def test_distillation_prompt_includes_the_conversation():
    prompt = distillation_prompt(
        [
            {"role": "user", "content": "why is the fan loud"},
            {"role": "assistant", "content": "checking"},
        ]
    )

    assert prompt[0]["role"] == "system"
    assert "why is the fan loud" in prompt[1]["content"]


def test_distillation_prompt_summarises_tool_calls_and_caps_results():
    prompt = distillation_prompt(
        [
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "1", "type": "function", "function": {"name": "run_command", "arguments": "{}"}}
            ]},
            {"role": "tool", "content": "x" * 5000},
        ]
    )

    body = prompt[1]["content"]
    assert "called run_command" in body
    assert len(body) < 5000


@pytest.mark.parametrize(
    "reply",
    [
        '{"facts": ["a"], "faults": [{"symptom": "b", "fix": "c"}]}',
        '```json\n{"facts": ["a"], "faults": [{"symptom": "b", "fix": "c"}]}\n```',
        'Sure! Here you go:\n{"facts": ["a"], "faults": [{"symptom": "b", "fix": "c"}]}\nHope that helps.',
    ],
)
def test_parse_distillation_tolerates_wrapping(reply):
    facts, faults = parse_distillation(reply)

    assert facts == ["a"]
    assert faults == [{"symptom": "b", "fix": "c"}]


@pytest.mark.parametrize("reply", ["", "no json here", "{broken", "[1, 2, 3]"])
def test_parse_distillation_never_raises(reply):
    assert parse_distillation(reply) == ([], [])


def test_parse_distillation_drops_faults_without_a_symptom():
    facts, faults = parse_distillation('{"faults": [{"fix": "orphaned"}, {"symptom": "real"}]}')

    assert facts == []
    assert faults == [{"symptom": "real", "fix": ""}]


def test_the_store_knows_its_own_name(memory):
    memory.seed_identity()

    assert any("Newton" in f.text for f in memory.all_facts())


def test_seeding_identity_twice_stores_it_once(memory):
    memory.seed_identity()
    memory.seed_identity()

    assert len(memory.all_facts()) == 1


# -- fuzzy dedupe -----------------------------------------------------------


def test_a_rephrased_fact_is_not_stored_twice(memory):
    assert memory.add_fact("The user prefers ripgrep over grep.") is True
    assert memory.add_fact("User prefers ripgrep over grep") is False
    assert len(memory.all_facts()) == 1


def test_reordered_wording_is_still_the_same_fact(memory):
    memory.add_fact("The hostname of this machine is brainx.local.")

    assert memory.add_fact("The hostname is brainx.local") is False


def test_genuinely_different_facts_are_both_kept(memory):
    memory.add_fact("The package manager is brew.")
    memory.add_fact("The package manager is apt.")

    assert len(memory.all_facts()) == 2


def test_similar_faults_about_different_things_are_kept(memory):
    memory.add_fact("wifi drops after suspend", kind="fault", detail="reload iwlwifi")
    memory.add_fact("bluetooth drops after suspend", kind="fault", detail="reload btusb")

    assert len(memory.all_facts(kind="fault")) == 2


def test_dedupe_does_not_reach_across_kinds(memory):
    memory.add_fact("the fan runs constantly")

    assert memory.add_fact("the fan runs constantly", kind="fault") is True


# -- distillation guidance --------------------------------------------------


def test_the_distiller_is_told_what_not_to_store():
    system = distillation_prompt([{"role": "user", "content": "hi"}])[0]["content"]

    for banned in ("hostname", "inventories", "capabilities", "speculation"):
        assert banned in system


def test_known_facts_are_passed_so_they_are_not_restated():
    system = distillation_prompt(
        [{"role": "user", "content": "hi"}], known=["the user prefers ripgrep"]
    )[0]["content"]

    assert "Do not repeat any of it" in system
    assert "the user prefers ripgrep" in system


def test_no_known_block_when_nothing_is_known():
    system = distillation_prompt([{"role": "user", "content": "hi"}])[0]["content"]

    assert "Do not repeat any of it" not in system
