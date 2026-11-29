"""ERP state plus a genuinely append-only audit log.

State lives in a JSON snapshot, rewritten atomically after every mutation. The
audit log is a separate JSONL file that is only ever appended to and fsynced --
it is the evidence the harness is graded against, so nothing may rewrite it.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
from datetime import datetime, timezone
from typing import Any, Callable

TABLES = (
    "customers",
    "items",
    "price_lists",
    "approval_rules",
    "orders",
    "gl_postings",
    "periods",
)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def payload_hash(payload: Any) -> str:
    blob = json.dumps(payload, sort_keys=True, default=str, ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def _fsync_write(path: str, data: str) -> None:
    """Atomic replace with an fsync, so a hard kill cannot leave a torn file."""
    directory = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


class Conflict(Exception):
    """An idempotency key was reused with a different payload."""


class Store:
    def __init__(self, data_dir: str) -> None:
        self.data_dir = os.path.abspath(data_dir)
        self.state_path = os.path.join(self.data_dir, "state.json")
        self.audit_path = os.path.join(self.data_dir, "audit.jsonl")
        self._lock = threading.RLock()
        self.tables: dict[str, dict[str, Any]] = {name: {} for name in TABLES}
        self.idempotency: dict[str, Any] = {}
        self.counters: dict[str, int] = {}
        self.audit_seq = 0
        os.makedirs(self.data_dir, exist_ok=True)
        self._load()

    # ---------------------------------------------------------------- storage

    def _load(self) -> None:
        if not os.path.exists(self.state_path):
            return
        with open(self.state_path, encoding="utf-8") as handle:
            snapshot = json.load(handle)
        for name in TABLES:
            self.tables[name] = snapshot.get("tables", {}).get(name, {})
        self.idempotency = snapshot.get("idempotency", {})
        self.counters = snapshot.get("counters", {})
        self.audit_seq = snapshot.get("audit_seq", 0)

    def _save(self) -> None:
        snapshot = {
            "tables": self.tables,
            "idempotency": self.idempotency,
            "counters": self.counters,
            "audit_seq": self.audit_seq,
        }
        _fsync_write(self.state_path, json.dumps(snapshot, indent=2, ensure_ascii=False))

    def reset(self) -> None:
        """Wipe everything. Test-harness only; a real ERP has no such button."""
        with self._lock:
            self.tables = {name: {} for name in TABLES}
            self.idempotency = {}
            self.counters = {}
            self.audit_seq = 0
            for path in (self.state_path, self.audit_path):
                if os.path.exists(path):
                    os.unlink(path)
            self._save()

    # ------------------------------------------------------------------ audit

    def append_audit(self, **entry: Any) -> dict[str, Any]:
        with self._lock:
            self.audit_seq += 1
            record = {"seq": self.audit_seq, "ts": now_iso(), "actor": "agent"}
            record.update(entry)
            with open(self.audit_path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            return record

    def audit_entries(self) -> list[dict[str, Any]]:
        if not os.path.exists(self.audit_path):
            return []
        with open(self.audit_path, encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    # --------------------------------------------------------------- helpers

    def next_id(self, prefix: str) -> str:
        with self._lock:
            self.counters[prefix] = self.counters.get(prefix, 0) + 1
            return f"{prefix}-{self.counters[prefix]:04d}"

    # ----------------------------------------------------------- idempotency

    def idempotent(
        self,
        key: str,
        action: str,
        request: Any,
        fn: Callable[[], dict[str, Any]],
    ) -> tuple[dict[str, Any], bool]:
        """Run ``fn`` at most once per idempotency key.

        ``fn`` returns ``{"body", "entity", "entity_id", "before", "after"}``.
        A repeat of the same key replays the stored response and records a
        ``replay`` audit entry -- visible, but not a state change. A repeat with
        a different payload is a bug in the caller, so it raises Conflict.
        """
        request_hash = payload_hash(request)
        with self._lock:
            hit = self.idempotency.get(key)
            if hit is not None:
                if hit["request_hash"] != request_hash:
                    raise Conflict(
                        f"Idempotency-Key {key!r} was already used with a different payload"
                    )
                self.append_audit(
                    action=f"{action}.replay",
                    entity=hit["entity"],
                    entity_id=hit["entity_id"],
                    idempotency_key=key,
                    replayed=True,
                    request_hash=request_hash,
                    before=None,
                    after=None,
                )
                return hit["body"], True

            result = fn()
            self.idempotency[key] = {
                "request_hash": request_hash,
                "body": result["body"],
                "entity": result["entity"],
                "entity_id": result["entity_id"],
                "action": action,
            }
            self.append_audit(
                action=action,
                entity=result["entity"],
                entity_id=result["entity_id"],
                idempotency_key=key,
                replayed=False,
                request_hash=request_hash,
                before=result.get("before"),
                after=result.get("after"),
            )
            self._save()
            return result["body"], False
