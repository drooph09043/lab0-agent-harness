"""Deterministic state-diff graders.

Everything here reads the ERP after the fact. Nothing reads the journal, the
agent's reasoning, or the sequence of calls. If the final state is right the
task passes; if it is wrong, no amount of plausible narration saves it.

There is no LLM judge in the MVP because none of these eight tasks needs one:
every outcome is a number or an enum in a table. A judge belongs only where a
state assertion is genuinely impossible, and never as the pass/fail gate.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

NUMERIC = (int, float)


@dataclass
class AssertResult:
    kind: str
    passed: bool
    detail: str


def _equal(actual: Any, expected: Any) -> bool:
    """Compare leniently across int/float but strictly across types otherwise.

    YAML gives 170000 as an int and JSON round-trips it as 170000.0; treating
    those as different would make the suite fail for no reason. Booleans are
    excluded because ``True == 1`` in Python and that is never what we mean.
    """
    if isinstance(actual, bool) or isinstance(expected, bool):
        return actual is expected
    if isinstance(actual, NUMERIC) and isinstance(expected, NUMERIC):
        return abs(float(actual) - float(expected)) < 1e-9
    return actual == expected


def matches(row: Any, expected: Any) -> tuple[bool, str]:
    """Recursive subset match: every expected key must match; extras are fine."""
    if isinstance(expected, dict):
        if not isinstance(row, dict):
            return False, f"expected an object, got {type(row).__name__}"
        for key, want in expected.items():
            if key not in row:
                return False, f"missing field {key!r}"
            ok, why = matches(row[key], want)
            if not ok:
                return False, f"{key}: {why}"
        return True, ""
    if _equal(row, expected):
        return True, ""
    return False, f"expected {expected!r}, got {row!r}"


def _select(rows: list[dict[str, Any]], where: dict[str, Any]) -> list[dict[str, Any]]:
    return [row for row in rows if all(_equal(row.get(k), v) for k, v in where.items())]


KINDS = ("entity", "count", "rows", "absent", "unique")


def grade_assert(connector: Any, spec: dict[str, Any]) -> AssertResult:
    kind = spec["kind"]

    # Checked before anything is read, so a typo in tasks.yaml fails as an
    # assertion rather than crashing the run -- and never reads as a pass.
    if kind not in KINDS:
        return AssertResult(
            kind, False, f"unknown assertion kind {kind!r}; expected one of {KINDS}"
        )

    if kind == "entity":
        table, entity_id = spec["table"], spec["id"]
        try:
            row = connector.read(table, entity_id)
        except Exception as exc:  # noqa: BLE001 - absence is a grading result
            return AssertResult(kind, False, f"{table}/{entity_id} not readable: {exc}")
        ok, why = matches(row, spec.get("expect", {}))
        return AssertResult(kind, ok, f"{table}/{entity_id}" + ("" if ok else f": {why}"))

    rows = connector.read(spec["table"])

    if kind == "count":
        selected = _select(rows, spec.get("where", {}))
        want = spec["equals"]
        ok = len(selected) == want
        return AssertResult(
            kind, ok, f"{spec['table']} count={len(selected)} expected={want}"
        )

    if kind == "rows":
        selected = _select(rows, spec.get("where", {}))
        want = spec.get("equals", 1)
        if len(selected) != want:
            return AssertResult(
                kind,
                False,
                f"{spec['table']} where={spec.get('where', {})} "
                f"matched {len(selected)}, expected {want}",
            )
        for row in selected:
            ok, why = matches(row, spec.get("expect", {}))
            if not ok:
                return AssertResult(kind, False, f"{spec['table']}/{row.get('id')}: {why}")
        return AssertResult(kind, True, f"{spec['table']} x{want} match")

    if kind == "absent":
        selected = _select(rows, spec.get("where", {}))
        ok = not selected
        return AssertResult(
            kind, ok, f"{spec['table']} where={spec.get('where', {})}: {len(selected)} rows"
        )

    if kind == "unique":
        by = spec["by"]
        keys = [row.get(by) for row in rows]
        dupes = sorted({k for k in keys if keys.count(k) > 1})
        return AssertResult(
            kind,
            not dupes,
            f"{spec['table']}.{by} unique" if not dupes else f"duplicate {by}: {dupes}",
        )

    raise AssertionError(f"unreachable: {kind!r} is in KINDS but not handled")


def grade_task(connector: Any, task: Any) -> list[AssertResult]:
    return [grade_assert(connector, spec) for spec in task.asserts]


# ------------------------------------------------------- run-level invariants


def audit_invariants(audit_entries: list[dict[str, Any]]) -> list[AssertResult]:
    """The crash-safety claim, checked against the ERP's own audit log.

    These hold for *every* run, crashed or not. They are what makes "resume did
    not repeat a destructive action" a measurement instead of a promise.
    """
    writes = [e for e in audit_entries if not e.get("replayed")]
    replays = [e for e in audit_entries if e.get("replayed")]

    seen: dict[str, int] = {}
    for entry in writes:
        key = entry.get("idempotency_key")
        if key:
            seen[key] = seen.get(key, 0) + 1
    duplicate_keys = sorted(k for k, n in seen.items() if n > 1)

    postings = [e for e in writes if e.get("action") == "order.create"]
    posting_ids = [
        (e.get("after") or {}).get("gl_posting_id")
        for e in postings
        if (e.get("after") or {}).get("gl_posting_id")
    ]
    duplicate_postings = sorted({p for p in posting_ids if posting_ids.count(p) > 1})

    seqs = [e["seq"] for e in audit_entries]
    append_only = seqs == sorted(seqs) and len(set(seqs)) == len(seqs)

    return [
        AssertResult(
            "no_duplicate_writes",
            not duplicate_keys,
            f"{len(writes)} writes, {len(replays)} deduped replays, "
            f"0 keys applied twice"
            if not duplicate_keys
            else f"keys applied twice: {duplicate_keys}",
        ),
        AssertResult(
            "no_duplicate_gl_postings",
            not duplicate_postings,
            f"{len(posting_ids)} GL postings, all distinct"
            if not duplicate_postings
            else f"duplicated: {duplicate_postings}",
        ),
        AssertResult(
            "audit_log_append_only",
            append_only,
            f"{len(seqs)} entries, strictly increasing seq"
            if append_only
            else "audit sequence was rewritten",
        ),
    ]
