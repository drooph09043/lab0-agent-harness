"""The harness CLI.

    python -m harness.cli run                     # fresh run of the suite
    python -m harness.cli run --connector ui      # same suite, through a browser
    python -m harness.cli run --crash-at 3        # hard-kill at step 3
    python -m harness.cli resume --run-id <id>    # resume; completed steps skip
    python -m harness.cli cancel --run-id <id>    # request a clean stop
    python -m harness.cli audit                   # the ERP's audit log
    python -m harness.cli dump                    # normalised state, for diffing
    python -m harness.cli serve                   # the mock ERP

A run id names a journal file; that file is the only thing a resume needs. The
ERP is a separate process on purpose -- resuming into a target that was restarted
with the agent would prove nothing.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from typing import Any

from .connectors.api import DESTRUCTIVE, ApiConnector
from .connectors.ui import UiConnector
from .connectors.base import OperationError, TransientError
from .evals import report
from .evals.graders import audit_invariants, grade_task
from .evals.report import (
    BLOCKED,
    CANCELLED,
    FAIL,
    PASS,
    QUARANTINED,
    Scorecard,
    TaskScore,
)
from .evals.tasks import load_tasks
from .journal import Journal
from .runtime import Runtime

DEFAULT_BASE_URL = os.environ.get("MOCKERP_URL", "http://127.0.0.1:8099")
RUNS_DIR = os.environ.get("HARNESS_RUNS_DIR", ".runs")


def journal_path(run_id: str) -> str:
    return os.path.join(RUNS_DIR, "journal", f"{run_id}.jsonl")


def cancel_path(run_id: str) -> str:
    return os.path.join(RUNS_DIR, "journal", f"{run_id}.cancel")


def deny_destructive(op: str, args: dict) -> tuple[bool, str]:
    """MVP approval gate: refuse destructive ops outright.

    Deliberately not a confidence threshold. An unattended agent should not be
    able to close a period because it felt sure. The stretch goal is a real
    out-of-band approval; refusing is the honest version of that today.
    """
    if op in DESTRUCTIVE:
        return False, f"{op} is destructive and needs human approval"
    return True, ""


# ----------------------------------------------------------------- execution


def build_connector(name: str, base_url: str, *, headed: bool = False) -> Any:
    """The runtime never learns which of these it got; that is the whole point."""
    if name == "api":
        return ApiConnector(base_url)
    if name == "ui":
        return UiConnector(base_url, headless=not headed)
    raise SystemExit(f"unknown connector {name!r}; expected api or ui")


def execute(
    run_id: str,
    *,
    base_url: str,
    connector_name: str = "api",
    headed: bool = False,
    task_ids: list[str] | None,
    crash_at: int | None,
    crash_phase: str,
    gate: bool,
    verbose: bool,
    json_out: str | None,
    reset: bool,
) -> int:
    connector = build_connector(connector_name, base_url, headed=headed)
    try:
        connector.describe()
    except (TransientError, OperationError) as exc:
        print(f"cannot reach the mock ERP at {base_url}: {exc}", file=sys.stderr)
        print("start it first:  python -m harness.cli serve", file=sys.stderr)
        return 2

    if reset:
        connector.reset()

    tasks = load_tasks(only=task_ids)
    journal = Journal(journal_path(run_id))
    resumed = bool(journal.records())

    runtime = Runtime(
        connector,
        journal,
        run_id,
        cancel_file=cancel_path(run_id),
        crash_at=crash_at,
        crash_phase=crash_phase,
        gate=deny_destructive if gate else None,
        on_event=(lambda r: print(f"  . {r['kind']:<15} {_event_tail(r)}")) if verbose else None,
    )

    outcome = runtime.execute(tasks)

    card = Scorecard(
        run_id=run_id,
        connector=connector.name,
        resumed=resumed or outcome.resumed,
        journal_path=journal.path,
    )
    by_id = {task.id: task for task in tasks}
    for task_run in outcome.tasks:
        task = by_id[task_run.task_id]
        if task.flaky:
            verdict = QUARANTINED
            results = []
        elif task_run.status == "cancelled":
            verdict, results = CANCELLED, []
        elif task_run.status == "blocked":
            verdict, results = BLOCKED, []
        else:
            results = grade_task(connector, task)
            verdict = PASS if all(r.passed for r in results) else FAIL
        card.tasks.append(
            TaskScore(
                task_id=task.id,
                title=task.title,
                verdict=verdict,
                asserts=results,
                counts=task_run.counts,
                duration_s=task_run.duration_s,
                error=task_run.error,
            )
        )

    card.invariants = audit_invariants(connector.audit())

    print()
    print(report.render(card, verbose=verbose))
    if json_out:
        print(f"  scorecard: {report.write_json(card, json_out)}")
    connector.close()
    return 0 if card.ok else 1


def _event_tail(record: dict) -> str:
    bits = [f"{k}={record[k]}" for k in ("task", "step", "op") if k in record]
    if record.get("reissue"):
        bits.append("REISSUE")
    if record.get("replayed"):
        bits.append("DEDUPED-BY-ERP")
    return " ".join(bits)


# ------------------------------------------------------------------ commands


def cmd_run(args: argparse.Namespace) -> int:
    run_id = args.run_id or f"run-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:4]}"
    path = journal_path(run_id)
    if os.path.exists(path):
        print(f"journal {path} already exists; use `resume --run-id {run_id}`", file=sys.stderr)
        return 2
    print(f"run_id: {run_id}")
    return execute(
        run_id,
        base_url=args.url,
        connector_name=args.connector,
        headed=args.headed,
        task_ids=args.task,
        crash_at=args.crash_at,
        crash_phase=args.crash_phase,
        gate=args.gate,
        verbose=args.verbose,
        json_out=args.json,
        reset=not args.no_reset,
    )


def cmd_resume(args: argparse.Namespace) -> int:
    path = journal_path(args.run_id)
    if not os.path.exists(path):
        print(f"no journal at {path}", file=sys.stderr)
        return 2
    cancel = cancel_path(args.run_id)
    if os.path.exists(cancel):
        os.unlink(cancel)  # resuming is an explicit decision to continue
    print(f"resuming {args.run_id} from {path}")
    return execute(
        args.run_id,
        base_url=args.url,
        connector_name=args.connector,
        headed=args.headed,
        task_ids=args.task,
        crash_at=args.crash_at,
        crash_phase=args.crash_phase,
        gate=args.gate,
        verbose=args.verbose,
        json_out=args.json,
        reset=False,  # never wipe the ERP on resume; that is the whole evidence
    )


def cmd_cancel(args: argparse.Namespace) -> int:
    path = cancel_path(args.run_id)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(f"requested {time.strftime('%Y-%m-%dT%H:%M:%S')}\n")
    print(f"cancel requested for {args.run_id}; the run stops at its next step boundary")
    return 0


def cmd_audit(args: argparse.Namespace) -> int:
    connector = ApiConnector(args.url)
    entries = connector.audit()
    if args.json:
        print(json.dumps(entries, indent=2))
    else:
        print(f"{'seq':>4}  {'action':<26} {'entity':<14} {'key':<26} replay")
        for entry in entries:
            print(
                f"{entry['seq']:>4}  {entry['action']:<26} "
                f"{str(entry.get('entity_id')):<14} "
                f"{str(entry.get('idempotency_key'))[:24]:<26} "
                f"{'yes' if entry.get('replayed') else ''}"
            )
        writes = [e for e in entries if not e.get("replayed")]
        print(f"\n  {len(writes)} state changes, {len(entries) - len(writes)} deduped replays")
    connector.close()
    return 0


VOLATILE_FIELDS = {"created_at", "posted_at", "closed_at"}


def cmd_dump(args: argparse.Namespace) -> int:
    """Print the ERP's full state, with per-row timestamps dropped.

    Used to diff one access path against another. Timestamps are excluded
    because they can never match across two separate runs and say nothing about
    whether the configuration landed the same way.
    """
    from mockerp.store import TABLES

    connector = ApiConnector(args.url)

    def strip(value: Any) -> Any:
        if isinstance(value, dict):
            return {k: strip(v) for k, v in sorted(value.items()) if k not in VOLATILE_FIELDS}
        if isinstance(value, list):
            return [strip(v) for v in value]
        if isinstance(value, float) and value.is_integer():
            return int(value)  # 1000.0 over JSON, 1000 typed into a form
        return value

    state = {table: strip(connector.read(table)) for table in TABLES}
    print(json.dumps(state, indent=2, sort_keys=True))
    connector.close()
    return 0


def cmd_journal(args: argparse.Namespace) -> int:
    path = journal_path(args.run_id)
    if not os.path.exists(path):
        print(f"no journal at {path}", file=sys.stderr)
        return 2
    for record in Journal(path).records():
        print(f"{record['kind']:<16} {_event_tail(record)}")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    os.environ.setdefault("MOCKERP_DATA_DIR", os.path.join(RUNS_DIR, "erp"))
    host, _, port = args.url.removeprefix("http://").partition(":")
    uvicorn.run("mockerp.app:app", host=host, port=int(port or 8099), log_level="warning")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="harness", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--url", default=DEFAULT_BASE_URL, help="mock ERP base URL")
        p.add_argument(
            "--connector",
            choices=("api", "ui"),
            default="api",
            help="access path: REST, or Playwright against the same mock",
        )
        p.add_argument(
            "--headed", action="store_true", help="show the browser (ui connector only)"
        )
        p.add_argument("--task", action="append", help="run only this task id (repeatable)")
        p.add_argument("--crash-at", type=int, help="hard-kill the process at this global step")
        p.add_argument(
            "--crash-phase",
            choices=("after_apply", "before_apply"),
            default="after_apply",
            help="after_apply is the dangerous window: ERP committed, journal did not",
        )
        p.add_argument("--gate", action="store_true", help="enable the destructive-op approval gate")
        p.add_argument("-v", "--verbose", action="store_true")
        p.add_argument("--json", help="also write the scorecard as JSON here")

    run = sub.add_parser("run", help="run the suite from scratch")
    common(run)
    run.add_argument("--run-id")
    run.add_argument("--no-reset", action="store_true", help="keep existing ERP state")
    run.set_defaults(func=cmd_run)

    resume = sub.add_parser("resume", help="resume a crashed or cancelled run")
    common(resume)
    resume.add_argument("--run-id", required=True)
    resume.set_defaults(func=cmd_resume)

    cancel = sub.add_parser("cancel", help="request a clean stop")
    cancel.add_argument("--run-id", required=True)
    cancel.set_defaults(func=cmd_cancel)

    audit = sub.add_parser("audit", help="print the ERP audit log")
    audit.add_argument("--url", default=DEFAULT_BASE_URL)
    audit.add_argument("--json", action="store_true")
    audit.set_defaults(func=cmd_audit)

    dump = sub.add_parser("dump", help="print normalised ERP state, for diffing")
    dump.add_argument("--url", default=DEFAULT_BASE_URL)
    dump.set_defaults(func=cmd_dump)

    journal = sub.add_parser("journal", help="print a run journal")
    journal.add_argument("--run-id", required=True)
    journal.set_defaults(func=cmd_journal)

    serve = sub.add_parser("serve", help="run the mock ERP")
    serve.add_argument("--url", default=DEFAULT_BASE_URL)
    serve.set_defaults(func=cmd_serve)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
