"""Runtime behaviour against a recording connector.

A fake target makes it cheap to assert the things that are awkward to provoke
against a real one: a transient failure that heals on the second try, a 4xx that
must not be retried, a cancel landing between two steps.
"""

from __future__ import annotations

import os

import pytest

from harness.connectors.base import OperationError, TransientError
from harness.evals.tasks import Task
from harness.journal import STEP_COMPLETED, Journal, idempotency_key
from harness.runtime import APPLIED, BLOCKED, SKIPPED, Cancelled, Runtime


class FakeConnector:
    """Records every apply() and dedupes on the idempotency key, like the ERP."""

    name = "fake"

    def __init__(self, fail_times: dict[str, int] | None = None) -> None:
        self.calls: list[tuple[str, str]] = []
        self.applied: dict[str, dict] = {}
        self.fail_times = dict(fail_times or {})

    def describe(self) -> dict:
        return {"system": "fake", "operations": []}

    def read(self, table: str, entity_id: str | None = None):
        return []

    def reset(self) -> None:
        self.applied.clear()

    def apply(self, op: str, args: dict, idempotency_key: str) -> dict:
        self.calls.append((op, idempotency_key))
        remaining = self.fail_times.get(op, 0)
        if remaining:
            self.fail_times[op] = remaining - 1
            raise TransientError(f"{op} is flaking")
        if op == "explode":
            raise OperationError(f"{op} is invalid", status=400)
        if idempotency_key in self.applied:
            return {"result": self.applied[idempotency_key], "replayed": True}
        result = {"op": op, "args": args}
        self.applied[idempotency_key] = result
        return {"result": result, "replayed": False}


def task(*ops: str, task_id: str = "t") -> Task:
    return Task(id=task_id, title=task_id, steps=[{"op": op, "args": {}} for op in ops])


@pytest.fixture
def journal(tmp_path) -> Journal:
    return Journal(str(tmp_path / "journal" / "run.jsonl"))


def test_a_clean_run_applies_every_step_once(journal):
    connector = FakeConnector()
    outcome = Runtime(connector, journal, "r1").execute([task("a", "b", "c")])

    assert outcome.status == "completed"
    assert [step.disposition for step in outcome.tasks[0].steps] == [APPLIED] * 3
    assert [op for op, _ in connector.calls] == ["a", "b", "c"]
    assert len({key for _, key in connector.calls}) == 3


def test_idempotency_keys_are_stable_across_runs(journal, tmp_path):
    """The same step in the same run must always produce the same key."""
    first = FakeConnector()
    Runtime(first, journal, "r1").execute([task("a", "b")])

    second = FakeConnector()
    Runtime(second, Journal(str(tmp_path / "j2.jsonl")), "r1").execute([task("a", "b")])

    assert [key for _, key in first.calls] == [key for _, key in second.calls]
    assert first.calls[0][1] == idempotency_key("r1", "t", 1, "a")


def test_a_transient_failure_is_retried_under_the_same_key(journal):
    connector = FakeConnector(fail_times={"b": 2})
    outcome = Runtime(connector, journal, "r1", backoff_s=0).execute([task("a", "b", "c")])

    assert outcome.status == "completed"
    step_b = outcome.tasks[0].steps[1]
    assert step_b.attempts == 3
    # Three attempts, one key: the retry can never become a duplicate write.
    keys_for_b = {key for op, key in connector.calls if op == "b"}
    assert len(keys_for_b) == 1


def test_retries_are_bounded_and_then_the_task_fails(journal):
    connector = FakeConnector(fail_times={"a": 99})
    outcome = Runtime(connector, journal, "r1", max_attempts=3, backoff_s=0).execute(
        [task("a", "b")]
    )

    assert outcome.status == "failed"
    assert outcome.tasks[0].status == "failed"
    assert "TransientError" in outcome.tasks[0].error
    assert len(connector.calls) == 3
    assert not any(op == "b" for op, _ in connector.calls), "ran past a failed step"


def test_an_operation_error_is_not_retried(journal):
    """A 4xx will be rejected identically next time; retrying is just noise."""
    connector = FakeConnector()
    outcome = Runtime(connector, journal, "r1", backoff_s=0).execute([task("explode")])

    assert outcome.status == "failed"
    assert "OperationError" in outcome.tasks[0].error
    assert len(connector.calls) == 1


def test_completed_steps_are_skipped_on_a_second_pass(journal):
    first = FakeConnector()
    Runtime(first, journal, "r1").execute([task("a", "b", "c")])

    second = FakeConnector()
    outcome = Runtime(second, journal, "r1").execute([task("a", "b", "c")])

    assert [step.disposition for step in outcome.tasks[0].steps] == [SKIPPED] * 3
    assert second.calls == [], "a resumed step was re-issued despite completing"
    assert outcome.resumed is True


def test_an_interrupted_step_is_reissued_under_its_original_key(journal):
    """Simulate the dangerous window: started on disk, no completion record."""
    connector = FakeConnector()
    plan = task("a", "b", "c")
    Runtime(connector, journal, "r1").execute([plan])

    # Drop step 2's completion record, as a kill between apply and journal would.
    kept = [
        record
        for record in journal.records()
        if not (record.get("kind") == STEP_COMPLETED and record.get("step") == 2)
    ]
    with open(journal.path, "w", encoding="utf-8") as handle:
        import json

        for record in kept:
            handle.write(json.dumps(record) + "\n")

    resumed = FakeConnector()
    resumed.applied = dict(connector.applied)  # the target still holds the effect
    outcome = Runtime(resumed, journal, "r1").execute([plan])

    dispositions = [step.disposition for step in outcome.tasks[0].steps]
    assert dispositions == [SKIPPED, "replayed", SKIPPED]
    assert [op for op, _ in resumed.calls] == ["b"]
    assert resumed.calls[0][1] == idempotency_key("r1", "t", 2, "b")


def test_a_torn_final_journal_line_is_survivable(journal):
    connector = FakeConnector()
    Runtime(connector, journal, "r1").execute([task("a", "b")])
    with open(journal.path, "a", encoding="utf-8") as handle:
        handle.write('{"kind": "step_started", "step": 3, "op": "c"')  # no newline

    # The torn line is dropped, so the readable history ends where it should.
    records = journal.records()
    assert records[-1]["kind"] == "run_completed"
    assert not any(record.get("step") == 3 for record in records)

    outcome = Runtime(FakeConnector(), journal, "r1").execute([task("a", "b")])
    assert [step.disposition for step in outcome.tasks[0].steps] == [SKIPPED] * 2


def test_cancel_stops_at_a_step_boundary_and_stays_resumable(journal, tmp_path):
    cancel_file = str(tmp_path / "run.cancel")
    connector = FakeConnector()
    runtime = Runtime(connector, journal, "r1", cancel_file=cancel_file)

    # Request the cancel after the first step completes.
    original_apply = connector.apply

    def apply_then_request(op, args, key):
        result = original_apply(op, args, key)
        if op == "a":
            with open(cancel_file, "w", encoding="utf-8") as handle:
                handle.write("stop")
        return result

    connector.apply = apply_then_request  # type: ignore[method-assign]
    outcome = runtime.execute([task("a", "b", "c")])

    assert outcome.status == "cancelled"
    assert [op for op, _ in connector.calls] == ["a"], "cancel interrupted a live step"

    # Resuming after clearing the request finishes the remaining work exactly once.
    os.unlink(cancel_file)
    resumed = FakeConnector()
    resumed.applied = dict(connector.applied)
    finished = Runtime(resumed, journal, "r1", cancel_file=cancel_file).execute(
        [task("a", "b", "c")]
    )
    assert finished.status == "completed"
    assert [op for op, _ in resumed.calls] == ["b", "c"]


def test_the_gate_blocks_a_destructive_step_before_it_is_applied(journal):
    connector = FakeConnector()
    outcome = Runtime(
        connector,
        journal,
        "r1",
        gate=lambda op, args: (op != "close_period", "needs human approval"),
    ).execute([task("a", "close_period", "c")])

    assert outcome.tasks[0].status == "blocked"
    assert [op for op, _ in connector.calls] == ["a"], "a blocked op reached the target"
    assert any(record["kind"] == "gate_blocked" for record in journal.records())


def test_each_task_keeps_its_own_key_space(journal):
    """Two tasks running the same op must not collide on an idempotency key."""
    connector = FakeConnector()
    Runtime(connector, journal, "r1").execute(
        [task("a", task_id="t1"), task("a", task_id="t2")]
    )

    keys = [key for _, key in connector.calls]
    assert len(keys) == len(set(keys))
