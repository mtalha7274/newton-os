"""Machine memory — the thing that makes this *this machine's* AI.

Two tables. `sessions` keeps transcripts and what they cost. `facts` keeps
distilled knowledge: preferences, quirks, and — as `kind='fault'` — the fault
journal, a symptom paired with whatever actually fixed it.

Facts go into the system prompt every session, so the AI starts knowing what it
learned last time instead of rediscovering it.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from daemon.config import STATE_DIR

MEMORY_PATH = STATE_DIR / "memory.db"

#: Who this assistant is. Seeded into every memory database so the answer
#: survives even if the system prompt is swapped out or trimmed.
IDENTITY_FACT = (
    "This assistant is called Newton — the AI layer of Newton OS, run with the "
    "`newton` command."
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id            TEXT PRIMARY KEY,
    started_at    TEXT NOT NULL,
    ended_at      TEXT,
    model         TEXT,
    transcript    TEXT,
    input_tokens  INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd      REAL    NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS facts (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT NOT NULL DEFAULT 'fact',
    text       TEXT NOT NULL,
    detail     TEXT,
    session_id TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(kind, text)
);

CREATE INDEX IF NOT EXISTS facts_kind ON facts(kind);
"""

#: How much of two facts' vocabulary must coincide before the newer one is
#: treated as something we already know.
DUPLICATE_THRESHOLD = 0.8

#: Words too common to say anything about relevance.
_STOPWORDS = frozenset(
    """
    the a an and or but if then than that this these those is are was were be been
    being have has had do does did doing will would shall should can could may might
    must to of in on at by for with from about into over after before it its my your
    our their his her not no yes you i we they he she what which who whom when where
    why how all any both each few more most other some such only own same so too very
    machine computer laptop system
    """.split()
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _keywords(text: str) -> set[str]:
    """The words that carry meaning in a fact.

    Trailing punctuation is stripped, so "grep." and "grep" are one word —
    otherwise the same sentence with and without a full stop reads as two
    different facts. Numbers are kept whatever their length: "16" or "2" is
    often the only thing that distinguishes one fact from another.
    """
    found: set[str] = set()
    for token in re.findall(r"[a-z0-9][a-z0-9_.\-]*", text.lower()):
        word = token.strip("._-")
        if not word or word in _STOPWORDS:
            continue
        if len(word) >= 3 or word.isdigit():
            found.add(word)
    return found


@dataclass(frozen=True)
class Fact:
    kind: str
    text: str
    detail: str | None
    created_at: str

    def render(self) -> str:
        if self.kind == "fault":
            date = self.created_at[:10]
            fix = f" — fixed by: {self.detail}" if self.detail else " — unresolved"
            return f"[{date}] {self.text}{fix}"
        return self.text


class Memory:
    """SQLite-backed store. Cheap to construct; opens the file lazily."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or MEMORY_PATH
        self._conn: sqlite3.Connection | None = None
        # The agent runs on a worker thread under the TUI, so the connection is
        # shared across threads and every statement takes this lock.
        self._lock = threading.RLock()

    # -- lifecycle -----------------------------------------------------------

    @property
    def conn(self) -> sqlite3.Connection:
        with self._lock:
            if self._conn is None:
                self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                is_new = not self.path.exists()
                self._conn = sqlite3.connect(self.path, check_same_thread=False)
                self._conn.row_factory = sqlite3.Row
                self._conn.executescript(SCHEMA)
                self._conn.commit()
                if is_new:
                    self.path.chmod(0o600)
            return self._conn

    def execute(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        """Run one statement under the lock and commit. The only way in."""
        with self._lock:
            cursor = self.conn.execute(sql, tuple(params))
            self.conn.commit()
            return cursor.fetchall() if cursor.description else []

    def _rowcount(self, sql: str, params: Iterable[Any] = ()) -> int:
        with self._lock:
            cursor = self.conn.execute(sql, tuple(params))
            self.conn.commit()
            return cursor.rowcount

    def seed_identity(self) -> None:
        """Make sure the store knows its own name. Idempotent."""
        self.add_fact(IDENTITY_FACT)

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    # -- sessions ------------------------------------------------------------

    def start_session(self, session_id: str, model: str) -> None:
        self.execute(
            "INSERT OR REPLACE INTO sessions (id, started_at, model) VALUES (?, ?, ?)",
            (session_id, _now(), model),
        )

    def end_session(
        self,
        session_id: str,
        transcript: list[dict[str, Any]],
        *,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cost_usd: float = 0.0,
    ) -> None:
        self.execute(
            """UPDATE sessions
               SET ended_at = ?, transcript = ?, input_tokens = ?,
                   output_tokens = ?, cost_usd = ?
               WHERE id = ?""",
            (
                _now(),
                json.dumps(transcript, default=str),
                input_tokens,
                output_tokens,
                cost_usd,
                session_id,
            ),
        )

    def session_count(self) -> int:
        return self.execute("SELECT COUNT(*) FROM sessions")[0][0]

    def total_spend(self) -> float:
        return self.execute("SELECT COALESCE(SUM(cost_usd), 0) FROM sessions")[0][0]

    # -- facts ---------------------------------------------------------------

    def is_duplicate(self, text: str, kind: str = "fact") -> bool:
        """Do we already know this, in whatever words we knew it before?

        Exact matching is not enough: "the user prefers ripgrep over grep" and
        "User prefers ripgrep over grep." are the same knowledge, and storing
        both costs prompt space on every future turn.
        """
        wanted = _keywords(text)
        if not wanted:
            return False

        for existing in self.all_facts(kind=kind, limit=500):
            known = _keywords(existing.text)
            if not known:
                continue
            overlap = len(wanted & known) / len(wanted | known)
            if overlap >= DUPLICATE_THRESHOLD:
                return True
        return False

    def add_fact(
        self,
        text: str,
        *,
        kind: str = "fact",
        detail: str | None = None,
        session_id: str | None = None,
    ) -> bool:
        """Store one fact. Returns False if we already knew it."""
        text = text.strip()
        if not text:
            return False
        if self.is_duplicate(text, kind):
            return False
        return self._rowcount(
            """INSERT OR IGNORE INTO facts (kind, text, detail, session_id, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            (kind, text, detail, session_id, _now()),
        ) > 0

    def forget(self, fact_id: int) -> bool:
        return self._rowcount("DELETE FROM facts WHERE id = ?", (fact_id,)) > 0

    def all_facts(self, kind: str | None = None, limit: int = 200) -> list[Fact]:
        sql = "SELECT kind, text, detail, created_at FROM facts"
        params: list[Any] = []
        if kind:
            sql += " WHERE kind = ?"
            params.append(kind)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        return [Fact(**dict(row)) for row in self.execute(sql, params)]

    def fact_rows(self) -> list[sqlite3.Row]:
        """Every fact with its id, for the /memory listing."""
        return self.execute(
            "SELECT id, kind, text, detail, created_at FROM facts ORDER BY kind, id"
        )

    def recall(self, query: str, limit: int = 5, kind: str | None = None) -> list[Fact]:
        """Facts sharing vocabulary with the query, most relevant first.

        Keyword overlap, not embeddings: no local model, and a fault journal is
        small enough that exact words do the job. Recency breaks ties.
        """
        wanted = _keywords(query)
        if not wanted:
            return []

        scored: list[tuple[int, int, Fact]] = []
        for position, fact in enumerate(self.all_facts(kind=kind, limit=500)):
            haystack = f"{fact.text} {fact.detail or ''}"
            score = len(wanted & _keywords(haystack))
            if score:
                scored.append((score, -position, fact))

        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return [fact for _, _, fact in scored[:limit]]


def distillation_prompt(
    transcript: Iterable[dict[str, Any]], known: Iterable[str] = ()
) -> list[dict[str, str]]:
    """One extra call at the end of a session, to turn it into durable facts."""
    lines = []
    for message in transcript:
        role = message.get("role")
        content = message.get("content")
        if role == "tool":
            content = (content or "")[:400]
        if not content:
            if message.get("tool_calls"):
                names = ", ".join(c["function"]["name"] for c in message["tool_calls"])
                content = f"(called {names})"
            else:
                continue
        lines.append(f"{role}: {content}")

    conversation = "\n".join(lines)[:12_000]

    already_known = "\n".join(f"- {fact}" for fact in known)
    known_block = (
        f"\n\nYou already know the following. Do not repeat any of it, in any "
        f"wording:\n{already_known}"
        if already_known
        else ""
    )

    return [
        {
            "role": "system",
            "content": (
                "You maintain the long-term memory of an AI that operates one specific "
                "Linux machine. Every fact you store is injected into that AI's prompt "
                "on every future turn, so a useless fact costs money forever. Be "
                "ruthless: storing nothing is a perfectly good outcome.\n\n"
                "Return JSON and nothing else:\n"
                '{"facts": ["..."], "faults": [{"symptom": "...", "fix": "..."}]}\n\n'
                "facts: preferences, decisions, and quirks that took a conversation to "
                "discover and would otherwise have to be rediscovered.\n"
                "faults: a problem that was diagnosed, paired with what actually "
                "resolved it. Omit a fault that was never resolved.\n\n"
                "Never store:\n"
                "- anything a single command could answer on demand: hostname, kernel, "
                "CPU, RAM, disk sizes, OS version, package manager, init system. The "
                "AI is already told these at the start of every session.\n"
                "- inventories or listings — installed packages, files, processes. They "
                "are long, and wrong within a week.\n"
                "- the AI's own capabilities, tools, or what it is able to do.\n"
                "- anything about the conversation itself, or speculation.\n\n"
                "Each entry is one specific sentence. Empty lists are the right answer "
                "for a session that taught you nothing." + known_block
            ),
        },
        {"role": "user", "content": conversation},
    ]


def parse_distillation(reply: str) -> tuple[list[str], list[dict[str, str]]]:
    """Pull facts and faults out of the model's reply, tolerating stray prose."""
    if not reply:
        return [], []

    text = reply.strip()
    if text.startswith("```"):  # ```json fences
        text = re.sub(r"^```[a-zA-Z]*\n?|```$", "", text).strip()

    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1:
        return [], []

    try:
        payload = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return [], []
    if not isinstance(payload, dict):
        return [], []

    facts = [str(f).strip() for f in payload.get("facts") or [] if str(f).strip()]
    faults = [
        {"symptom": str(f.get("symptom", "")).strip(), "fix": str(f.get("fix", "")).strip()}
        for f in payload.get("faults") or []
        if isinstance(f, dict) and str(f.get("symptom", "")).strip()
    ]
    return facts, faults
