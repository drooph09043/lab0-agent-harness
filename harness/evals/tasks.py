"""Task loading. A task is a plan of connector operations plus assertions.

The agent in this MVP is deterministic: the plan is the agent's output, checked
in so the runtime can be judged on its own terms. Swapping a model in later
means replacing the plan source, not the runtime -- which is the point of
grading final state rather than the transcript.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any

import yaml

TASKS_PATH = os.path.join(os.path.dirname(__file__), "tasks.yaml")


@dataclass
class Task:
    id: str
    title: str
    steps: list[dict[str, Any]] = field(default_factory=list)
    asserts: list[dict[str, Any]] = field(default_factory=list)
    flaky: bool = False


def load_tasks(path: str = TASKS_PATH, only: list[str] | None = None) -> list[Task]:
    with open(path, encoding="utf-8") as handle:
        raw = yaml.safe_load(handle)

    tasks = [
        Task(
            id=entry["id"],
            title=entry["title"],
            steps=entry.get("steps", []),
            asserts=entry.get("asserts", []),
            flaky=entry.get("flaky", False),
        )
        for entry in raw
    ]

    if only:
        wanted = set(only)
        unknown = wanted - {task.id for task in tasks}
        if unknown:
            raise SystemExit(f"unknown task id(s): {', '.join(sorted(unknown))}")
        tasks = [task for task in tasks if task.id in wanted]

    return tasks
