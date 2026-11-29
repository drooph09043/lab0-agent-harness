"""Append-only action journal.

One JSONL file per run. Every record is flushed and fsynced before the call it
describes is made, because a journal that lags the side effect it protects is
worse than no journal at all -- it tells you a step did not happen when it did.

Record ordering per step is always:

    step_started   (key written to disk, fsynced)
    <the actual call>
    step_completed (or step_failed)

So on resume there are exactly three cases:

* completed  -> skip the step entirely
* started, not completed -> we do not know whether it landed, so re-issue it
  with the *same* idempotency key and let the target system dedupe
* absent     -> never attempted, run it
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from typing import Any, Iterator

STEP_STARTED = "step_started"
STEP_COMPLETED = "step_completed"
STEP_FAILED = "step_failed"
RUN_STARTED = "run_started"
RUN_COMPLETED = "run_completed"
RUN_CANCELLED = "run_cancelled"
GATE_BLOCKED = "gate_blocked"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def idempotency_key(run_id: str, task_id: str, step_index: int, op: str) -> str:
    """Deterministic from (run, task, step), so a resumed run reproduces it.

    A random key per attempt would make retry *unsafe*: the target system would
    see a fresh request and apply the change twice.
    """
    seed = f"{run_id}|{task_id}|{step_index}|{op}"
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24]


class Journal:
    def __init__(self, path: str) -> None:
        self.path = os.path.abspath(path)
        os.makedirs(os.path.dirname(self.path), exist_ok=True)

    # ------------------------------------------------------------------ write

    def append(self, kind: str, **fields: Any) -> dict[str, Any]:
        record = {"kind": kind, "ts": now_iso(), **fields}
        line = json.dumps(record, ensure_ascii=False, default=str)
        with open(self.path, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        return record

    # ------------------------------------------------------------------- read

    def records(self) -> list[dict[str, Any]]:
        if not os.path.exists(self.path):
            return []
        out: list[dict[str, Any]] = []
        with open(self.path, encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    # A hard kill mid-write can leave a partial final line.
                    # Treat it as "never happened"; the step replays under its
                    # original idempotency key, which is safe by construction.
                    continue
        return out

    def __iter__(self) -> Iterator[dict[str, Any]]:
        return iter(self.records())

    def completed_steps(self, task_id: str) -> dict[int, dict[str, Any]]:
        return {
            record["step"]: record
            for record in self.records()
            if record.get("kind") == STEP_COMPLETED and record.get("task") == task_id
        }

    def attempted_steps(self, task_id: str) -> set[int]:
        return {
            record["step"]
            for record in self.records()
            if record.get("kind") == STEP_STARTED and record.get("task") == task_id
        }

    def is_cancelled(self) -> bool:
        return any(r.get("kind") == RUN_CANCELLED for r in self.records())
