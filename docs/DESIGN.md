# Design notes

Opinions first, then what I got wrong. Each opinion is followed by where it is
enforced in this repo, because an opinion with no test behind it is a preference.

---

## 1. Grade final state, not the transcript

A right answer reached by a wrong path is still a bug. If an agent creates a
customer, deletes it, and creates it again, a transcript grader sees three
reasonable-looking tool calls and a state grader sees two audit entries that
should not exist.

So `harness/evals/graders.py` reads the ERP and nothing else. It never opens the
journal, never inspects the agent's reasoning, and never looks at the call
sequence. The task file says what the world should look like afterwards; the
grader checks whether it does.

The cost is real: state grading cannot tell you *why* a task failed. That is
what the journal and the trace are for. Keeping the two separate means a
debugging aid can never quietly become a grading signal.

## 2. Every tool call needs an idempotency key, or retry is not safe

Retry without a dedupe key is not retry, it is a second write that happens to
be spelled the same way. The ERP returns `428` for any mutating call without an
`Idempotency-Key` header, so this cannot be forgotten at the call site.

The keys are **derived**, not generated: `sha256(run_id | task_id | step_index |
op)` in `harness/journal.py`. A fresh UUID per attempt would look like
idempotency and provide none of it, because the target would see an unfamiliar
key and apply the change again.

The dedupe lives in the ERP, not in the harness. That placement matters more
than the mechanism: the harness can lose its memory at any instant, and the only
component that can reliably decide "I have already done this" is the one holding
the state.

A reused key with a *different* payload is a `409`, not an overwrite. Silently
accepting it would make key collisions corrupt data instead of surfacing a bug.

## 3. An agent you cannot kill mid-run is not production software

Long-running configuration work gets interrupted — deploys, OOM kills, someone
closing a laptop. If the recovery story is "start over", then every retry is a
fresh chance to double-post to a ledger.

`harness/runtime.py` writes a step's key to disk and `fsync`s it *before* making
the call, then writes the result after. A journal that lags its side effect is
worse than no journal: it reports a step as un-run when it has already landed.
That ordering leaves exactly three cases on resume:

| journal says | what we know | what we do |
|---|---|---|
| completed | the effect landed | skip it |
| started, not completed | **unknown** | re-issue under the same key |
| nothing | never attempted | run it |

The middle row is the whole design. We cannot know whether the call landed, and
with a stable key we do not need to.

`--crash-at N --crash-phase after_apply` makes that window reproducible on
demand, killing the process via `SIGKILL`/`TerminateProcess` after the ERP has
committed and before the completion record is written. `tests/test_crash_resume.py`
asserts the crash actually landed in that window before it asserts the recovery,
because a test that silently stopped reproducing the hard case would keep passing
forever.

Cancellation is checked at step boundaries only. A cancel that interrupts a
half-applied operation is just a crash with better manners.

## 4. LLM-as-judge only where a state assertion is impossible, never as the gate

There is no LLM judge in this MVP. Not as a shortcut — because none of the eight
tasks needs one. Every outcome is a number or an enum in a table, and reaching
for a model to check `status == "HELD"` would be worse in every dimension:
slower, costlier, non-deterministic, and harder to debug.

Judges belong where the answer is genuinely a matter of reading, such as task 9
in the brief (reconciling legacy SKUs onto a new schema where names differ). Even
there it should produce a *score and a rationale alongside* the deterministic
checks, never the pass/fail. A non-deterministic gate means your eval suite
cannot distinguish a regression from a resample.

## 5. Quarantine flaky tasks, do not average them away

A 7/8 that hides one task failing half the time is a worse signal than a plainly
reported 7/8 plus one quarantined task. Averaging converts "we have a race
condition" into "we have 94% reliability", which sounds like progress.

`harness/evals/report.py` puts tasks marked `flaky: true` in their own bucket and
excludes them from the pass rate entirely. They are visible and unscored, which
is the honest position: we do not know what they mean yet.

## 6. Destructive operations need an approval gate, not a confidence threshold

`--gate` refuses `close_period` and `update_item` outright. Deliberately not a
score to tune. The question "how confident must the agent be before closing a
period?" has no good answer, because confidence is not the relevant quantity —
reversibility is. Closing a period blocks back-dated postings for every user of
the system and has no undo.

The gate runs *before* the step is journalled, so a blocked operation leaves no
started-but-incomplete record for a later resume to re-issue. Blocking after the
checkpoint would mean the resume helpfully retried the thing a human had refused.

Refusal is a placeholder for a real out-of-band approval, and I would rather ship
the honest placeholder than a threshold that looks like a safety feature.

## 7. A harness coupled to one target system is a demo, not a platform

`harness/connectors/base.py` is four methods — `describe`, `read`, `apply`,
`reset` — and mentions no transport. `api.py` is the only file that knows the ERP
speaks HTTP.

This is not architecture for its own sake. It is the reason ABAP, X++ and browser
automation sit in the same job posting as REST: a large share of enterprise
configuration has no usable API, so you drive the UI. A runtime that assumes an
API cannot be pointed at the systems that actually need the work.

`ui.py` is that second path: Chromium filling HTML forms on the same mock. The
identical eight-task suite produces **byte-identical final state** through either
connector (`tests/test_parity.py`, `scripts\parity.ps1`), against two separate
ERP instances so the second run cannot be graded against the first one's state.

`apply()` takes the idempotency key as an argument precisely because of this
path. A browser cannot set a header, so the key goes into a visible reference
field — which is what SAP document references and NetSuite's `externalId` are —
and the connector queries that reference *before* filling a form, because through
a UI the honest answer to "did my last click land?" is to go and look.

That produced the one difference worth reporting, and it is a difference in
mechanism rather than outcome:

| | duplicate submit | audit record |
|---|---|---|
| REST | sent; the ERP absorbs it | `order.create.replay` |
| browser | never sent; the reference is checked first | none |

Both are safe to retry. The REST path delegates the decision to the target, the
browser path makes it before acting. Neither is more correct, and a harness that
assumed the first shape would quietly break on the second — which is the actual
argument for keeping the transport out of the runtime.

---

## What I got wrong

### Assertions that were true only for an instant

My first task file asserted things like "the GL has exactly one posting" and "the
widget's base price is 1000". Every one passed on a clean run. Three failed as
soon as later tasks ran, because task 7 changed that price and task 6 added that
posting.

The deeper problem only showed up when I ran a resume: a resumed run re-grades
every task, so "the GL has exactly one posting" passes during the first run and
fails during the resume. **The harness itself would have been the flaky
component** — and it would have looked like a durability bug in the runtime,
which is the most expensive possible place to go hunting.

Two rules came out of it, now written at the top of `tasks.yaml`: a task only
mutates entities it owns, and assertions must hold at *any* point after the task
rather than immediately after it. Global invariants like "no order has two GL
postings" are expressed as `unique`, which is time-independent by construction.

I would now treat "is this assertion stable under re-grading?" as a design
constraint on eval suites generally, not a quirk of this one.

### I built the runtime before the thing it talks to

I wrote the journal and runtime first, then the ERP, and had to go back and add
the `428`-without-a-key rule and the replay cache once it was obvious the dedupe
could not live in the harness. Building the target first would have surfaced that
in an hour instead of three.

### A grader that crashed instead of failing

`grade_assert` read `spec["table"]` before dispatching on the assertion kind, so a
typo in `tasks.yaml` raised `KeyError` mid-run. A crash is the lucky outcome; the
thing I actually care about is that the failure mode was *not* a silent pass.
Unknown kinds are now validated up front, and there is a test asserting that a
nonsense assertion kind fails. Graders that are wrong in a lenient direction are
worse than no graders, because they report green for a suite they never ran.

### I assumed dedupe would look the same through every path

I built the idempotency story around "send the key, let the target dedupe", and
that is simply unavailable through a browser. Writing the UI connector forced a
second shape — ask the target whether the reference was already used, *then*
act — which is strictly better suited to a UI and which the original design would
not have accommodated without the key being an `apply()` argument. That it fit at
all was luck in the design rather than foresight; I had written the right
signature for a reason I had only half understood.

### The demo script lied about its own result

The first version of `scripts/demo.ps1` wrapped the harness call in a PowerShell
function that returned `$LASTEXITCODE`. PowerShell functions return stdout *and*
the return value as one collection, so the comparison ran against the harness
output and the script threw on a run that had actually passed. It failed loudly
and I caught it — but a harness whose reporting layer is untested is a harness
that can tell you the wrong thing with total confidence. Were I spending more
time here, the reporting path would get the same test treatment as the runtime.

---

## What would change against a real system

This is a mock ERP, and the gap is worth stating precisely rather than waving at.

- **Dedupe is a courtesy, not a guarantee.** SAP and NetSuite do not offer a
  general `Idempotency-Key`. Against a real target, `apply()` has to establish
  idempotency per operation: a natural key, a read-back before write, or an
  external reference field the connector stamps and then queries. Some
  operations have no such handle at all, and those need the approval gate rather
  than clever retry logic.
- **UI connectors cannot checkpoint as finely.** The forms here are
  single-screen, so one submit is one step. A real flow spanning six screens
  either completes or leaves a partial record, and "did step 4 land?" may only be
  answerable by navigating back and reading. Step granularity would have to
  follow the system's own commit boundaries, not the agent's plan.
- **The UI here is honest but tame.** It has stable element ids, no iframes, no
  session timeouts, no client-side validation and no dynamic grid that adds rows
  as you fill them. Every one of those is normal in a real ERP and every one
  breaks naive automation.
- **State is not resettable.** `/_reset` exists for test fixtures. Real
  evaluation needs sandbox tenants, seeded clients, or compensating transactions,
  and the last of those is its own correctness problem.
- **The audit log here is trustworthy by construction.** I control it and it is
  append-only. Real audit trails lag, batch, or omit the field you need, so
  "prove no duplicate posting" becomes a reconciliation query against the
  system's own reporting, with its own latency.
- **Concurrency is untested.** One agent, one run, one process. Two agents
  configuring the same tenant need locking or partitioning, and nothing here
  addresses that.
