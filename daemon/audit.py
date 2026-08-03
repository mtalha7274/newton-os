"""Append-only log of everything the daemon executes.

One JSON object per line, written before the user sees the result and never
rewritten. Safety rule 3: if it ran, it is in here.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from daemon.config import STATE_DIR

AUDIT_PATH = STATE_DIR / "audit.log"


def record(
    command: str,
    *,
    exit_code: int | None = None,
    risk: str | None = None,
    reason: str | None = None,
    conversation_id: str | None = None,
    outcome: str = "executed",
    path: Path | None = None,
) -> dict[str, Any]:
    """Append one entry and return it.

    `outcome` is one of executed / blocked / declined — a command the gate
    stopped is as much a part of the record as one that ran.
    """
    entry = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "command": command,
        "outcome": outcome,
        "exit_code": exit_code,
        "risk": risk,
        "reason": reason,
        "conversation_id": conversation_id,
    }

    path = path or AUDIT_PATH
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    is_new = not path.exists()
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")
    if is_new:
        path.chmod(0o600)
    return entry


def read_recent(limit: int = 20, path: Path | None = None) -> list[dict[str, Any]]:
    """Most recent entries last. Unparseable lines are skipped, not fatal."""
    path = path or AUDIT_PATH
    if not path.exists():
        return []

    entries: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entries.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return entries[-limit:]
