"""The durable runtime: checkpoint, retry, cancel, resume.

The whole design is one idea. Before any step runs, its idempotency key is on
disk and fsynced. After it returns, the result is on disk. A resumed run reads
the journal and classifies every step into exactly one of three buckets:

* ``completed``  -> skip. The side effect already happened.
* ``attempted but not completed`` -> re-issue with the *same* key. We genuinely
  do not know whether it landed, and the key makes being wrong harmless.
* ``absent``     -> run it.

That is why the keys are derived from (run_id, task_id, step_index) rather than
generated per attempt: a fresh key per attempt would turn every retry into a
duplicate write.
"""

from __future__ import annotations

import os
import signal
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

from .connectors.base import OperationError, TransientError
from .journal import (
    GATE_BLOCKED,
    RUN_CANCELLED,
    RUN_COMPLETED,
    RUN_STARTED,
    STEP_COMPLETED,
    STEP_FAILED,
    STEP_STARTED,
    Journal,
    idempotency_key,
)

SKIPPED = "skipped"
APPLIED = "applied"
REPLAYED = "replayed"
BLOCKED = "blocked"


class Cancelled(Exception):
    """A cancel was requested. The run stops cleanly and stays resumable."""


class GateBlocked(Exception):
    """An approval gate refused a destructive step."""


@dataclass
class StepOutcome:
    index: int
    task_id: str
    op: str
    disposition: str
    attempts: int = 1
    key: str = ""
    result: Any = None
    error: str | None = None


@dataclass
class TaskRun:
    task_id: str
    title: str
    status: str = "completed"
    error: str | None = None
    steps: list[StepOutcome] = field(default_factory=list)
    duration_s: float = 0.0

    @property
    def counts(self) -> dict[str, int]:
        out = {APPLIED: 0, SKIPPED: 0, REPLAYED: 0, BLOCKED: 0}
        for step in self.steps:
            out[step.disposition] = out.get(step.disposition, 0) + 1
        return out


@dataclass
class RunOutcome:
    run_id: str
    status: str
    tasks: list[TaskRun] = field(default_factory=list)
    resumed: bool = False


def hard_kill(message: str) -> None:
    """Die the way a pulled power cable does: no unwinding, no flush, no atexit.

    On POSIX that is SIGKILL. On Windows, os.kill with a plain signal maps to
    TerminateProcess, which is equally uncatchable -- so ``finally`` blocks and
    buffered writes are lost in both cases, which is the point of the test.
    """
    sys.stderr.write(message + "\n")
    sys.stderr.flush()
    if os.name == "nt":
        os.kill(os.getpid(), signal.SIGTERM)
    else:  # pragma: no cover - the demo runs on Windows
        os.kill(os.getpid(), signal.SIGKILL)


class Runtime:
    def __init__(
        self,
        connector: Any,
        journal: Journal,
        run_id: str,
        *,
        max_attempts: int = 3,
        backoff_s: float = 0.15,
        cancel_file: str | None = None,
        crash_at: int | None = None,
        crash_phase: str = "after_apply",
        gate: Callable[[str, dict[str, Any]], tuple[bool, str]] | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.connector = connector
        self.journal = journal
        self.run_id = run_id
        self.max_attempts = max_attempts
        self.backoff_s = backoff_s
        self.cancel_file = cancel_file
        self.crash_at = crash_at
        self.crash_phase = crash_phase
        self.gate = gate
        self.on_event = on_event or (lambda _record: None)

    # ----------------------------------------------------------------- events

    def _log(self, kind: str, **fields: Any) -> dict[str, Any]:
        record = self.journal.append(kind, run=self.run_id, **fields)
        self.on_event(record)
        return record

    def _cancel_requested(self) -> bool:
        return bool(self.cancel_file) and os.path.exists(self.cancel_file)

    # -------------------------------------------------------------- execution

    def execute(self, tasks: Sequence[Any]) -> RunOutcome:
        resumed = bool(self.journal.records())
        self._log(RUN_STARTED, resumed=resumed, tasks=[task.id for task in tasks])

        outcome = RunOutcome(run_id=self.run_id, status="completed", resumed=resumed)
        step_index = 0

        for task in tasks:
            task_run = TaskRun(task_id=task.id, title=task.title)
            started = time.perf_counter()
            try:
                for step in task.steps:
                    step_index += 1
                    task_run.steps.append(self._run_step(task, step, step_index))
            except Cancelled as exc:
                task_run.status, task_run.error = "cancelled", str(exc)
                task_run.duration_s = time.perf_counter() - started
                outcome.tasks.append(task_run)
                outcome.status = "cancelled"
                self._log(RUN_CANCELLED, at_step=step_index)
                return outcome
            except GateBlocked as exc:
                task_run.status, task_run.error = "blocked", str(exc)
            except (OperationError, TransientError) as exc:
                task_run.status, task_run.error = "failed", f"{type(exc).__name__}: {exc}"
                outcome.status = "failed"
            task_run.duration_s = time.perf_counter() - started
            outcome.tasks.append(task_run)

        self._log(RUN_COMPLETED, status=outcome.status)
        return outcome

    def _run_step(self, task: Any, step: dict[str, Any], index: int) -> StepOutcome:
        op = step["op"]
        args = step.get("args", {})
        key = idempotency_key(self.run_id, task.id, index, op)

        completed = self.journal.completed_steps(task.id)
        if index in completed:
            # The side effect is already on the books. Not retried, not
            # re-validated -- re-reading it would be a second chance to be wrong.
            return StepOutcome(index, task.id, op, SKIPPED, key=key,
                               result=completed[index].get("result"))

        if self._cancel_requested():
            raise Cancelled(f"cancel file present before step {index}")

        if self.gate is not None:
            allowed, note = self.gate(op, args)
            if not allowed:
                self._log(GATE_BLOCKED, task=task.id, step=index, op=op, reason=note)
                raise GateBlocked(f"{op} blocked by approval gate: {note}")

        was_attempted = index in self.journal.attempted_steps(task.id)
        self._log(
            STEP_STARTED,
            task=task.id,
            step=index,
            op=op,
            key=key,
            args=args,
            reissue=was_attempted,
        )

        if self.crash_at == index and self.crash_phase == "before_apply":
            hard_kill(f"[crash] hard kill before applying step {index} ({op})")

        last_error: Exception | None = None
        for attempt in range(1, self.max_attempts + 1):
            try:
                applied = self.connector.apply(op, args, key)
            except TransientError as exc:
                last_error = exc
                self._log(
                    STEP_FAILED,
                    task=task.id,
                    step=index,
                    op=op,
                    key=key,
                    attempt=attempt,
                    retryable=True,
                    error=str(exc),
                )
                if attempt == self.max_attempts:
                    break
                time.sleep(self.backoff_s * attempt)
                continue
            except OperationError as exc:
                self._log(
                    STEP_FAILED,
                    task=task.id,
                    step=index,
                    op=op,
                    key=key,
                    attempt=attempt,
                    retryable=False,
                    error=str(exc),
                )
                raise

            if self.crash_at == index and self.crash_phase == "after_apply":
                # The nastiest window: the ERP has committed, the journal has
                # not. Resume must re-issue under the same key and the ERP must
                # dedupe. If that does not hold, the demo is a lie.
                hard_kill(
                    f"[crash] hard kill after applying step {index} ({op}), "
                    "before the completion record reached disk"
                )

            self._log(
                STEP_COMPLETED,
                task=task.id,
                step=index,
                op=op,
                key=key,
                attempts=attempt,
                replayed=applied.get("replayed", False),
                result=applied.get("result"),
            )
            return StepOutcome(
                index,
                task.id,
                op,
                REPLAYED if applied.get("replayed") else APPLIED,
                attempts=attempt,
                key=key,
                result=applied.get("result"),
            )

        assert last_error is not None
        raise last_error
