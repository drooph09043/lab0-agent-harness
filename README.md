# A durable agent harness for ERP configuration

**An agent that configures enterprise software will be interrupted mid-run, so
the only interesting question is what happens when you resume it — this repo
kills the agent at the step that posts to a general ledger and proves the resume
does not post twice.**

The target is a mock order-to-cash ERP with an append-only audit log. The audit
log is the evidence: every claim below is checked against the ERP's own record of
what happened, not against the agent's account of itself.

---

## The 60-second demo

```powershell
git clone https://github.com/drooph09043/lab0-agent-harness
cd lab0-agent-harness
pip install -r requirements.txt

powershell -ExecutionPolicy Bypass -File scripts\demo.ps1
```

The script runs the suite clean, then hard-kills the agent at the GL-posting
step, then resumes — and exits non-zero if any order ends up with two postings,
so it cannot narrate a pass it did not get.

### Or by hand

```powershell
$env:PYTHONUTF8 = '1'

# 1. the ERP, in its own process (leave it running)
python -m harness.cli serve

# 2. eight order-to-cash tasks, sixteen configuration steps
python -m harness.cli run --run-id demo-clean

# 3. the same suite, hard-killed at step 10 — the order that posts to the GL
python -m harness.cli run --run-id demo --crash-at 10

# 4. resume. steps 1-9 must not re-run
python -m harness.cli resume --run-id demo -v

# 5. the proof, from the ERP's audit log
python -m harness.cli audit
```

Step 3 dies in the window that actually matters: **the ERP has committed the
posting and the journal has not recorded it.** The journal's last line is
`step_started` for step 10, while the ERP already holds `GL-0001`.

Step 4 prints:

```
  . step_started    task=t06-order-posts-gl step=10 op=create_order REISSUE
  . step_completed  task=t06-order-posts-gl step=10 op=create_order DEDUPED-BY-ERP

  STEP DISPOSITION   applied=6  replayed=1  skipped=9

  CRASH-SAFETY INVARIANTS (from the ERP audit log)
    ok no_duplicate_writes        16 writes, 1 deduped replays, 0 keys applied twice
    ok no_duplicate_gl_postings   2 GL postings, all distinct
    ok audit_log_append_only      17 entries, strictly increasing seq
  TASKS 8/8 passed
  RESULT PASS
```

Nine steps skipped, one re-issued, nothing applied twice. Step 5 shows why:

```
   9  order.create               SO-0001      828d3f84443bca1689975ad6
  10  order.create               SO-0002      51134fc0588150513fe5425d
  11  order.create.replay        SO-0002      51134fc0588150513fe5425d   yes

  16 state changes, 1 deduped replays
```

Seq 10 is the write that survived the kill. Seq 11 is the resume re-issuing the
**same idempotency key** and the ERP refusing to apply it again. Two GL postings
exist at the end, for two different orders.

## It is a test, not a demo

A demo proves it worked once. The guarantee is enforced by
`tests/test_crash_resume.py`:

```powershell
python -m pytest tests -q
# 58 passed
```

Those tests start the ERP as its own process and run the harness as a child so
it can genuinely be killed. They assert the crash **landed in the dangerous
window** before asserting the recovery — a test that quietly stopped reproducing
the hard case would otherwise pass forever. Crashes at steps 1, 5, 9, 12 and 16
are covered too, because the guarantee cannot depend on where the kill lands.

## The second proof: connector parity

A large share of enterprise configuration has no usable API — you drive the UI,
with ABAP or X++ behind it. So the harness must not care which access path a
system offers, and the way to show that is an identical result, not a diagram.

```powershell
python -m pip install playwright
python -m playwright install chromium        # ~124 MB

powershell -ExecutionPolicy Bypass -File scripts\parity.ps1
```

Two independent ERPs. The identical eight-task suite runs through REST against
one and through **a real Chromium browser filling HTML forms** against the other:

```
  PASS: byte-identical state across 156 lines of ERP data.
        REST and browser, same tasks, same result. The runtime
        was never told which connector it was handed.
```

The same suite also survives the crash/resume demo through the browser:

```powershell
python -m harness.cli run    --run-id ui-demo --connector ui --crash-at 10
python -m harness.cli resume --run-id ui-demo --connector ui -v
#   STEP DISPOSITION   applied=6  replayed=1  skipped=9
#   TASKS 8/8 passed
```

A browser cannot set a header, so there is nowhere to put an `Idempotency-Key`.
The key rides in a **visible reference field** instead — which is exactly what
SAP document references and NetSuite's `externalId` are — and the connector
queries that reference *before* filling a form, because through a UI the honest
answer to "did my last click land?" is to go and look.

That is the one real difference between the paths, and it is mechanism, not
outcome:

| | duplicate submit | audit record |
|---|---|---|
| REST | sent; the ERP absorbs it | `order.create.replay` |
| browser | never sent; the reference is checked first | none |

Both are safe to retry. A harness that assumed the first shape would quietly
break on the second.

## How it works

Before any step runs, its idempotency key is written to disk and `fsync`ed. After
it returns, the result is written. That ordering leaves exactly three cases on
resume:

| journal says | what we know | what we do |
|---|---|---|
| completed | the effect landed | skip it |
| started, not completed | **unknown** | re-issue under the same key |
| nothing | never attempted | run it |

The middle row is the entire design. Keys are derived from
`(run_id, task_id, step_index, op)`, never generated per attempt — a fresh key
would look like idempotency and provide none of it, because the target would see
an unfamiliar request and apply the change twice.

The dedupe lives in the **ERP**, not the harness: every mutating endpoint returns
`428` without an `Idempotency-Key`, and a reused key with a changed payload is a
`409` rather than an overwrite. The harness can lose its memory at any instant,
so the only component that can reliably decide "I have already done this" is the
one holding the state.

```
mockerp/              FastAPI order-to-cash ERP + append-only audit log
mockerp/ui.py         plain HTML screens over the same state
harness/
  journal.py          fsynced action log; derived idempotency keys
  runtime.py          checkpoint, retry, cancel, resume
  connectors/base.py  describe / read / apply / reset — no transport named
  connectors/api.py   the REST path
  connectors/ui.py    the Playwright path, against the same mock
  evals/tasks.yaml    8 order-to-cash configuration tasks
  evals/graders.py    state-diff assertions + audit-log invariants
  evals/report.py     scorecard
scripts/demo.ps1      the crash/resume demo, scripted
scripts/parity.ps1    REST vs browser, diffed
docs/DESIGN.md        the opinions, and what I got wrong
```

About 2,000 lines of implementation, 800 of tests.

## The tasks

Eight order-to-cash configuration tasks against one shared ledger — because real
ERP configuration is a sequence, not eight independent fixtures, and a shared
ledger is what makes "no duplicate postings" mean anything.

| | task | what it proves |
|---|---|---|
| 1 | customer with credit limit and payment terms | master data |
| 2 | items with tax class and base price | master data |
| 3 | price list with a customer-specific override | the override beats the list price |
| 4 | approval rule above a threshold | rule configuration |
| 5 | order above the threshold | held, and **not** posted to the GL |
| 6 | order below the threshold | exactly one GL posting, AR/revenue |
| 7 | price change after an order exists | the open order is **not** revalued |
| 8 | deactivated item | new orders referencing it are rejected |

Rejections are recorded as *state* (`status: REJECTED` plus a reason) rather than
returned as HTTP errors, so every outcome stays checkable from the ERP's read API
alone. Graders never read the journal or the agent's reasoning: a right answer
reached by a wrong path is still a bug.

`--gate` refuses destructive operations (`close_period`, `update_item`) outright,
before the step is journalled. Not a confidence threshold — the relevant quantity
is reversibility, not how sure the agent feels.

## Limitations

It is a mock ERP, not SAP. Stated plainly because the gap is the interesting part:

- **Real targets have no general idempotency header.** Against SAP or NetSuite,
  `apply()` must establish idempotency per operation — a natural key, a read-back
  before write, or an external reference field. Operations with no such handle
  need the approval gate, not cleverer retries.
- **UI connectors cannot checkpoint this finely.** A six-screen browser flow
  commits on its own boundaries, not the agent's plan.
- **The UI is honest but tame.** Stable element ids, no iframes, no session
  timeouts, no client-side validation, no grid that grows as you fill it. All
  four are normal in a real ERP and all four break naive automation.
- **UI steps are single-screen.** One submit is one step here. A real six-screen
  flow commits on its own boundaries, not the agent's.
- **No concurrency story.** One agent, one run, one process.
- **The agent is deterministic.** Task plans are checked in, so the runtime can
  be judged on its own terms. Swapping in a model means replacing the plan
  source, not the runtime — which is the point of grading final state.

Also cut on purpose: auth, multi-tenancy, LLM-as-judge, a trace viewer, Docker.
Playwright is the only non-core dependency, and the MVP runs without it — the
parity test skips itself when it is absent.

`docs/DESIGN.md` has the full reasoning, including four things I got wrong — the
worst being eval assertions that were only true for an instant, which would have
made the harness itself the flaky component and sent me debugging the runtime.

---

Built by **Dhruv Garg** as proof of work for [Lab0](https://www.ycombinator.com/companies/lab0).
Not affiliated with Lab0, and not a clone of their product.
