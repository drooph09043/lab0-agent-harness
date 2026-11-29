"""Scorecard rendering.

Flaky tasks are reported in their own bucket and excluded from the pass rate
rather than averaged in: a 7/8 that hides one task failing half the time is a
worse signal than a plainly reported 7/8 plus one quarantined task.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any

from .graders import AssertResult

PASS = "PASS"
FAIL = "FAIL"
BLOCKED = "BLOCKED"
CANCELLED = "CANCELLED"
QUARANTINED = "QUARANTINED"

GLYPH = {
    PASS: "ok  ",
    FAIL: "FAIL",
    BLOCKED: "gate",
    CANCELLED: "stop",
    QUARANTINED: "quar",
}


@dataclass
class TaskScore:
    task_id: str
    title: str
    verdict: str
    asserts: list[AssertResult] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)
    duration_s: float = 0.0
    error: str | None = None

    @property
    def passed_asserts(self) -> int:
        return sum(1 for a in self.asserts if a.passed)


@dataclass
class Scorecard:
    run_id: str
    connector: str
    resumed: bool
    tasks: list[TaskScore] = field(default_factory=list)
    invariants: list[AssertResult] = field(default_factory=list)
    journal_path: str = ""

    @property
    def graded(self) -> list[TaskScore]:
        return [t for t in self.tasks if t.verdict != QUARANTINED]

    @property
    def passed(self) -> int:
        return sum(1 for t in self.graded if t.verdict == PASS)

    @property
    def ok(self) -> bool:
        return (
            self.passed == len(self.graded)
            and bool(self.graded)
            and all(i.passed for i in self.invariants)
        )

    def step_totals(self) -> dict[str, int]:
        totals: dict[str, int] = {}
        for task in self.tasks:
            for key, value in task.counts.items():
                totals[key] = totals.get(key, 0) + value
        return totals


def render(card: Scorecard, *, verbose: bool = False) -> str:
    width = 74
    lines = [
        "=" * width,
        f"  SCORECARD  run={card.run_id}  connector={card.connector}"
        + ("  (RESUMED)" if card.resumed else ""),
        "=" * width,
        "",
    ]

    for task in card.tasks:
        head = (
            f"  [{GLYPH[task.verdict]}] {task.task_id:<32} "
            f"{task.passed_asserts}/{len(task.asserts)} asserts  {task.duration_s:5.2f}s"
        )
        lines.append(head)
        lines.append(f"         {task.title}")
        if task.error:
            lines.append(f"         ! {task.error}")
        for result in task.asserts:
            if verbose or not result.passed:
                mark = "ok" if result.passed else "XX"
                lines.append(f"           {mark} {result.kind}: {result.detail}")
        lines.append("")

    totals = card.step_totals()
    lines += [
        "-" * width,
        "  STEP DISPOSITION   "
        + "  ".join(f"{k}={v}" for k, v in sorted(totals.items()) if v),
        "",
        "  CRASH-SAFETY INVARIANTS (from the ERP audit log)",
    ]
    for result in card.invariants:
        mark = "ok" if result.passed else "XX"
        lines.append(f"    {mark} {result.kind:<26} {result.detail}")

    quarantined = [t for t in card.tasks if t.verdict == QUARANTINED]
    lines += [
        "-" * width,
        f"  TASKS {card.passed}/{len(card.graded)} passed"
        + (f"   ({len(quarantined)} quarantined, not scored)" if quarantined else ""),
        f"  RESULT {'PASS' if card.ok else 'FAIL'}",
        "=" * width,
    ]
    if card.journal_path:
        lines.append(f"  journal: {card.journal_path}")
    return "\n".join(lines)


def to_dict(card: Scorecard) -> dict[str, Any]:
    return {
        "run_id": card.run_id,
        "connector": card.connector,
        "resumed": card.resumed,
        "result": "PASS" if card.ok else "FAIL",
        "tasks_passed": card.passed,
        "tasks_graded": len(card.graded),
        "step_disposition": card.step_totals(),
        "tasks": [
            {
                "id": t.task_id,
                "title": t.title,
                "verdict": t.verdict,
                "duration_s": round(t.duration_s, 3),
                "error": t.error,
                "asserts": [
                    {"kind": a.kind, "passed": a.passed, "detail": a.detail}
                    for a in t.asserts
                ],
            }
            for t in card.tasks
        ],
        "invariants": [
            {"kind": i.kind, "passed": i.passed, "detail": i.detail}
            for i in card.invariants
        ],
        "journal": card.journal_path,
    }


def write_json(card: Scorecard, path: str) -> str:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(to_dict(card), handle, indent=2, ensure_ascii=False)
    return path
