"""Grader semantics.

A grader that is wrong in a lenient direction is worse than no grader, so the
comparison rules get their own tests.
"""

from __future__ import annotations

import pytest

from harness.evals.graders import audit_invariants, grade_assert, matches
from harness.evals.tasks import load_tasks


class StubConnector:
    name = "stub"

    def __init__(self, tables: dict[str, list[dict]]) -> None:
        self.tables = tables

    def read(self, table: str, entity_id: str | None = None):
        rows = self.tables.get(table, [])
        if entity_id is None:
            return rows
        for row in rows:
            if row.get("id") == entity_id:
                return row
        raise KeyError(f"{table}/{entity_id}")


# ------------------------------------------------------------------- matching


@pytest.mark.parametrize(
    "actual,expected",
    [
        (1000, 1000.0),
        (1000.0, 1000),
        ({"a": 1, "b": 2}, {"a": 1}),
        ({"a": {"b": 2}}, {"a": {"b": 2}}),
        (None, None),
    ],
)
def test_matching_values_match(actual, expected):
    assert matches(actual, expected)[0]


@pytest.mark.parametrize(
    "actual,expected",
    [
        (True, 1),  # bool is not 1, however Python feels about it
        (1, True),
        (False, 0),
        (None, 0),
        (0, None),
        ("1000", 1000),
        ({"a": 1}, {"a": 1, "b": 2}),  # a missing field is a failure
        ({}, {"a": 1}),
    ],
)
def test_mismatching_values_do_not_match(actual, expected):
    assert not matches(actual, expected)[0]


def test_a_missing_field_is_named_in_the_failure(matcher=matches):
    ok, why = matcher({"status": "HELD"}, {"status": "HELD", "gl_posting_id": None})
    assert not ok
    assert "gl_posting_id" in why


# ----------------------------------------------------------------- assertions


def test_entity_assertion_fails_loudly_when_the_row_is_absent():
    result = grade_assert(
        StubConnector({"items": []}),
        {"kind": "entity", "table": "items", "id": "I1", "expect": {"active": True}},
    )
    assert not result.passed
    assert "not readable" in result.detail


def test_rows_assertion_checks_the_count_before_the_fields():
    connector = StubConnector(
        {"orders": [{"id": "A", "total": 100, "status": "POSTED"},
                    {"id": "B", "total": 100, "status": "HELD"}]}
    )
    result = grade_assert(
        connector,
        {"kind": "rows", "table": "orders", "where": {"total": 100}, "equals": 1},
    )
    assert not result.passed
    assert "matched 2, expected 1" in result.detail


def test_unique_assertion_names_the_duplicates():
    connector = StubConnector(
        {"gl_postings": [{"id": "G1", "order_id": "SO-1"}, {"id": "G2", "order_id": "SO-1"}]}
    )
    result = grade_assert(connector, {"kind": "unique", "table": "gl_postings", "by": "order_id"})
    assert not result.passed
    assert "SO-1" in result.detail


def test_absent_assertion_passes_only_on_an_empty_selection():
    connector = StubConnector({"gl_postings": [{"id": "G1", "amount": 50}]})
    assert grade_assert(
        connector, {"kind": "absent", "table": "gl_postings", "where": {"amount": 170}}
    ).passed
    assert not grade_assert(
        connector, {"kind": "absent", "table": "gl_postings", "where": {"amount": 50}}
    ).passed


def test_an_unknown_assertion_kind_fails_rather_than_passing_silently():
    """A typo in tasks.yaml must not read as a pass."""
    result = grade_assert(StubConnector({}), {"kind": "eventually_probably"})
    assert not result.passed


# ------------------------------------------------------------------ invariants


def entry(seq: int, action: str, key: str, *, replayed: bool = False, posting=None):
    return {
        "seq": seq,
        "action": action,
        "idempotency_key": key,
        "replayed": replayed,
        "after": {"gl_posting_id": posting} if posting else None,
    }


def test_invariants_pass_when_a_replay_was_deduped():
    results = audit_invariants(
        [
            entry(1, "order.create", "k1", posting="GL-1"),
            entry(2, "order.create.replay", "k1", replayed=True),
            entry(3, "order.create", "k2", posting="GL-2"),
        ]
    )
    assert all(result.passed for result in results)


def test_invariants_catch_a_key_applied_twice():
    results = audit_invariants(
        [entry(1, "order.create", "k1"), entry(2, "order.create", "k1")]
    )
    failed = {result.kind for result in results if not result.passed}
    assert "no_duplicate_writes" in failed


def test_invariants_catch_a_duplicated_gl_posting():
    results = audit_invariants(
        [
            entry(1, "order.create", "k1", posting="GL-1"),
            entry(2, "order.create", "k2", posting="GL-1"),
        ]
    )
    failed = {result.kind for result in results if not result.passed}
    assert "no_duplicate_gl_postings" in failed


def test_invariants_catch_a_rewritten_audit_sequence():
    results = audit_invariants([entry(2, "a", "k1"), entry(1, "b", "k2")])
    failed = {result.kind for result in results if not result.passed}
    assert "audit_log_append_only" in failed


# ----------------------------------------------------------------- task data


def test_the_shipped_task_file_loads_and_is_well_formed():
    tasks = load_tasks()
    assert len(tasks) == 8
    assert len({task.id for task in tasks}) == 8
    for task in tasks:
        assert task.steps, f"{task.id} has no steps"
        assert task.asserts, f"{task.id} asserts nothing"
        for step in task.steps:
            assert "op" in step, f"{task.id} has a step with no op"


def test_selecting_an_unknown_task_id_is_an_error():
    with pytest.raises(SystemExit):
        load_tasks(only=["t99-does-not-exist"])
