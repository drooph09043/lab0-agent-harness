"""The guarantee, as a test.

The demo in the README is this file run by hand. If these fail, the harness is
not safe to retry and nothing else in the repo matters.
"""

from __future__ import annotations

import json
import os

import httpx
import pytest

from .conftest import run_harness

# Global step 10 is the create_order that posts 50,000 to the GL. Crashing there
# in the after_apply phase is the worst case: the ERP has committed the posting
# and the journal has not recorded it.
GL_POSTING_STEP = 10


def gl_postings(url: str) -> list[dict]:
    return httpx.get(f"{url}/entities/gl_postings", timeout=10).json()["rows"]


def audit(url: str) -> list[dict]:
    return httpx.get(f"{url}/audit", timeout=10).json()["entries"]


def journal_records(erp, run_id: str) -> list[dict]:
    path = os.path.join(erp["runs_dir"], "journal", f"{run_id}.jsonl")
    with open(path, encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def test_crash_then_resume_does_not_duplicate_gl_postings(erp):
    url = erp["url"]

    crashed = run_harness(erp, "run", "--run-id", "r1", "--crash-at", str(GL_POSTING_STEP))
    assert crashed.returncode != 0, "the harness was supposed to die, not finish"
    assert "hard kill" in crashed.stderr

    # The crash landed in the dangerous window: ERP committed, journal did not.
    records = journal_records(erp, "r1")
    last = records[-1]
    assert last["kind"] == "step_started" and last["step"] == GL_POSTING_STEP
    assert not any(
        r["kind"] == "step_completed" and r["step"] == GL_POSTING_STEP for r in records
    )
    before = gl_postings(url)
    assert len(before) == 1, "the posting should already be on the books"
    posting_ids_before = {p["id"] for p in before}

    resumed = run_harness(erp, "resume", "--run-id", "r1")
    assert resumed.returncode == 0, resumed.stdout + resumed.stderr
    assert "TASKS 8/8 passed" in resumed.stdout
    assert "RESULT PASS" in resumed.stdout

    after = gl_postings(url)
    # One posting from the interrupted step (not re-created) and one from t07.
    assert len(after) == 2
    assert posting_ids_before <= {p["id"] for p in after}, "the original posting was replaced"

    by_order = [p["order_id"] for p in after]
    assert len(by_order) == len(set(by_order)), f"duplicate GL postings: {by_order}"

    # The re-issued step was deduped by the ERP rather than applied twice.
    replays = [e for e in audit(url) if e.get("replayed")]
    assert len(replays) == 1
    assert replays[0]["action"] == "order.create.replay"


def test_completed_steps_are_skipped_not_rerun(erp):
    """Steps 1-9 completed before the crash; the resume must not touch them."""
    url = erp["url"]
    run_harness(erp, "run", "--run-id", "r2", "--crash-at", str(GL_POSTING_STEP))

    writes_before = [e for e in audit(url) if not e.get("replayed")]
    assert len(writes_before) == GL_POSTING_STEP

    resumed = run_harness(erp, "resume", "--run-id", "r2")
    assert resumed.returncode == 0, resumed.stdout + resumed.stderr

    # Every step before the crash point is reported as skipped, and the first
    # nine writes in the audit log are untouched.
    records = journal_records(erp, "r2")
    reissued = [
        r["step"] for r in records if r["kind"] == "step_started" and r.get("reissue")
    ]
    assert reissued == [GL_POSTING_STEP], f"unexpected re-issues: {reissued}"

    writes_after = [e for e in audit(url) if not e.get("replayed")]
    assert [e["seq"] for e in writes_after[:9]] == [e["seq"] for e in writes_before[:9]]


def test_resume_is_idempotent_when_nothing_is_left(erp):
    """Resuming a finished run must be a complete no-op, however often it runs."""
    url = erp["url"]
    assert run_harness(erp, "run", "--run-id", "r3").returncode == 0
    settled = audit(url)

    for _ in range(3):
        again = run_harness(erp, "resume", "--run-id", "r3")
        assert again.returncode == 0, again.stdout + again.stderr
        assert "skipped=16" in again.stdout

    writes_now = [e for e in audit(url) if not e.get("replayed")]
    writes_before = [e for e in settled if not e.get("replayed")]
    assert writes_now == writes_before, "a no-op resume changed ERP state"


@pytest.mark.parametrize("step", [1, 5, 9, 12, 16])
def test_crash_at_every_kind_of_step_still_converges(erp, step):
    """The guarantee cannot depend on *where* the crash lands."""
    url = erp["url"]
    crashed = run_harness(erp, "run", "--run-id", f"r-{step}", "--crash-at", str(step))
    assert crashed.returncode != 0

    resumed = run_harness(erp, "resume", "--run-id", f"r-{step}")
    assert resumed.returncode == 0, resumed.stdout + resumed.stderr
    assert "RESULT PASS" in resumed.stdout

    keys = [
        e["idempotency_key"] for e in audit(url) if not e.get("replayed")
    ]
    assert len(keys) == len(set(keys)), "an idempotency key was applied twice"

    orders = [p["order_id"] for p in gl_postings(url)]
    assert len(orders) == len(set(orders))


def test_crash_before_apply_leaves_no_trace(erp):
    """Dying before the call means the step simply never happened."""
    url = erp["url"]
    crashed = run_harness(
        erp, "run", "--run-id", "r4", "--crash-at", "4", "--crash-phase", "before_apply"
    )
    assert crashed.returncode != 0
    assert len([e for e in audit(url) if not e.get("replayed")]) == 3

    resumed = run_harness(erp, "resume", "--run-id", "r4")
    assert resumed.returncode == 0, resumed.stdout + resumed.stderr
    assert "RESULT PASS" in resumed.stdout
    # Nothing to dedupe: the interrupted step was re-issued, but it had never
    # reached the ERP, so it counts as a first application.
    assert [e for e in audit(url) if e.get("replayed")] == []
