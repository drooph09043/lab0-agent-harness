# Build brief: durable agent harness for ERP configuration

**Read this first. It is written to be self-contained — a session with no prior
context can execute it.**

This is a proof-of-work demo for a specific job application. It is not a product
and not a clone of anyone's product.

---

## 1. Who this is for

**Dhruv Garg** is applying to **Lab0** (YC Spring 2026, Bengaluru, ~10 people)
for either of two live roles:

- **Member of Technical Staff (MTS): Agent Harness** — $30K–60K + 0.10–0.50%
  equity, 3+ yrs asked.
  `https://www.ycombinator.com/companies/lab0/jobs/kXEBDal-member-of-technical-staff-mts-agent-harness`
- **Forward Deployed Engineer (FDE): Enterprise Implementations** — $35K–70K +
  0.10–0.50% equity, 3+ yrs asked.
  `https://www.ycombinator.com/companies/lab0/jobs/cKpMEsc-forward-deployed-engineer-fde-enterprise-implementations`

Dhruv has ~1.5 years' experience against a 3+ year ask. **The demo exists to
close that gap with evidence rather than argument.** That single fact should
drive every scoping decision: depth on one hard thing beats breadth.

## 2. What Lab0 does, and what they said they need

Lab0 builds autonomous agents that run enterprise software implementations
(discovery, planning, configuration, testing, change management) for Fortune 500
companies and Big Four firms, across SAP, Salesforce, NetSuite and D365. They
claim to compress ~6-month rollouts to ~10 days. Agents share "a semantic layer
for each client and platform".

From the MTS job description, the responsibilities verbatim-ish:

- *"a durable agent runtime with checkpoints, retries, cancellation, and
  recovery"* that handles long-running tasks **"without repeating destructive
  actions"**
- CLIs, connectors, API wrappers, and **browser automation** for SAP, Salesforce,
  NetSuite, D365
- context and memory systems connecting **requirements, decisions, changes, and
  test evidence** across agent sessions
- *"evals, traces, approval gates, and recovery tools"* for visibility and change
  safety
- backend deployments across cloud, self-hosted and on-premise

Required skills include: *"Heavy coding agent usage with **opinions about
harnesses and evaluations**"*, ability to debug unfamiliar systems, and ERP
domain understanding — **procure-to-pay, order-to-cash, reconciliations,
month-end close**.

Their postings name **ABAP** (SAP) and **X++** (D365) alongside browser
automation. The reason matters: a large share of enterprise configuration has no
usable API, so you drive the UI. Any harness that assumes an API is a toy.

## 3. Dhruv's relevant background (use this; do not invent beyond it)

From his CV — these are the only claims that may be made about him:

- **Salescode.ai** (Sep 2025–Jun 2026), Software Developer: FastAPI REST APIs for
  an enterprise DMS running **order and inventory workflows** for Coca-Cola, ITC
  and P&G. Built **AI-driven order processing** that validated distributor orders
  against product, pricing and inventory data to detect anomalies and recommend
  corrections. Integrated **MCP pipelines** for dynamic enterprise data
  retrieval, moving workflow accuracy **60% → 90%**. Built a retrieval service on
  **PostgreSQL + PGVector** with embedding models.
- **EXL Service** (Jul 2026–present), Associate Developer: **Databricks**
  materialized views pre-computing aggregated customer data, surfaced through
  **FastAPI** services for a Marketing CDP.
- **RAG Evaluation System**: benchmarks **9 retrieval pipelines** (chunking ×
  query strategies) against an auto-generated golden Q&A set; two-stage scoring —
  retrieval metrics, then **LLM-as-judge**. Streamlit dashboard.
- **promptfoo** (22k stars): root-caused and fixed a cross-version undici
  double-decompression bug; **PRs #9668 and #9683 merged**.
- Stack: Python, FastAPI, Flask, Node.js, React, PostgreSQL/PGVector, ChromaDB,
  Databricks, LangChain, MCP, Docker, CI/CD, pytest.
- Certifications: Claude Certified Developer – Foundations; Databricks Certified
  Data Engineer Associate.

**The strongest alignment:** order-to-cash is on Lab0's "valued" list and is
literally what he built at Salescode.ai. His order-validation work (check a
transaction against pricing and inventory before accepting it) is the same shape
as validating a config change before applying it. And the eval harness plus
promptfoo PRs are his licence to hold opinions about harnesses at all.

## 4. What to build

A **mock ERP with a real audit log**, plus a **harness** that drives a
configuration agent against it and proves the agent is safe to retry.

```
mockerp/              FastAPI "ERP": customers, items, price lists,
                      approval rules, GL postings — and an append-only audit log
harness/
  journal.py          append-only action log with idempotency keys
  runtime.py          checkpoint, retry, cancel, resume
  approval.py         gate before destructive operations
  connectors/
    base.py           Connector protocol: describe() / read() / apply() / reset()
    api.py            REST path
    ui.py             Playwright path against the SAME mock
  evals/
    tasks.yaml        8–10 order-to-cash configuration tasks
    graders.py        state-diff assertions; LLM-judge only where state cannot decide
    report.py         scorecard
docs/DESIGN.md        the opinions (see §7)
README.md             thesis + the 60-second demo
```

### The demo moment that carries the application

1. Run a task that makes five changes to the ERP.
2. **`kill -9` the process at step three.**
3. Resume. Steps 1–2 must **not** re-run — proven by the ERP's audit log showing
   no duplicate GL postings.
4. Print the scorecard.

That is their first bullet, demonstrated instead of claimed. Make this the
headline of the README and the first thing in any recording.

### The second signal: connector parity

Run the *same task* through the API connector **and** the Playwright connector
and show an identical final state. This is the architectural claim that matters,
and it is the answer to their ABAP/X++/browser-automation reality: the harness
must not care which access path a system offers.

## 5. Scope — hold this line

**MVP (target ~25 hours total; he has a full-time job):**

- mock ERP: 4–5 entities + append-only audit log
- journal with idempotency keys
- durable runtime: checkpoint, resume, cancel
- 8 order-to-cash config tasks
- deterministic state-diff grader
- API connector only
- CLI that runs the suite and prints a scorecard
- **the crash/resume demo, scripted and repeatable**

**Stretch, only once MVP genuinely works:**

- Playwright UI connector + parity test
- approval gates on destructive ops
- LLM-as-judge for the 2–3 genuinely ambiguous tasks
- simple HTML trace viewer
- memory layer linking requirement → change → test evidence

**Explicitly cut:** auth, multi-tenancy, real SAP/Salesforce trial integration,
any styled UI, Docker/k8s, more than ~1,500 lines. A tight repo reads better
than a sprawling one.

## 6. Task design (the ERP content)

Keep tasks in the order-to-cash domain so they match both Lab0's stated interest
and Dhruv's actual experience. Each task needs a machine-checkable final state.

Suggested set:

1. Create a customer with a credit limit and payment terms.
2. Add an item with a tax class and a base price.
3. Create a price list and attach a customer-specific override.
4. Add an approval rule: orders above a threshold route to finance.
5. Submit an order that trips the approval rule; assert it is held, not posted.
6. Submit an order below the threshold; assert a GL posting is created.
7. Apply a price change and assert existing open orders are unaffected.
8. Deactivate an item and assert new orders referencing it are rejected.
9. *(ambiguous — for LLM-judge)* Reconcile a batch of 20 legacy SKUs onto the new
   item schema where names differ.
10. *(destructive — for approval gate)* Bulk-close a period, blocking back-dated
    postings.

Tasks 9 and 10 exist specifically to show judgement: one is where state
assertions cannot decide, the other is where an approval gate belongs.

## 7. The opinions (they asked for these)

Put them in `docs/DESIGN.md`, stated plainly, each with a sentence of reasoning:

- Grade **final state**, not the transcript — a right answer reached by a wrong
  path is still a bug.
- Every tool call needs an idempotency key, or retry is not safe.
- An agent you cannot kill mid-run is not production software.
- LLM-as-judge only where a state assertion is impossible, and never as the
  pass/fail gate.
- Quarantine flaky tasks; do not average them away.
- Destructive operations need an approval gate, not a confidence threshold.
- A harness coupled to one target system is a demo, not a platform.

Then a short **"what I got wrong"** section — genuine missteps and what he'd
change. That reads more senior than a flawless README.

## 8. How to present it

- `README.md` opens with one sentence of thesis, then the crash/resume demo as a
  copy-pasteable command sequence.
- A short screen recording or asciinema of the kill-and-resume.
- `docs/DESIGN.md` for the opinions.
- Honest limitations section: it's a mock ERP, not SAP; here's what would change
  against a real system.
- No claim that he has used Lab0's product. No invented metrics.

## 9. Constraints

- Windows, Python 3.13.1 available; Node 22 available. Use `python` not `python3`.
- Set `PYTHONUTF8=1`.
- Prefer stdlib + FastAPI + pytest, which are already installed. Playwright is a
  new dependency and belongs to the stretch goal only.
- Tests matter: the crash/resume guarantee should be enforced by a test, not just
  demonstrated by hand.

## 10. Timing

Lab0 removed two job postings within four days during research, so the roles are
volatile. **Dhruv should apply immediately and mention the demo as in progress**,
rather than waiting for it to be finished. The repo is the follow-up, not the
entry ticket.

---

## How to start the new session

From `C:\Users\gargd\Downloads\lab0-agent-harness`, open a fresh Claude Code
session and say:

> Read BRIEF.md and build the MVP described in section 5.

Related: the research that produced this target lives in
`C:\Users\gargd\Downloads\startup-job-hunt` (dashboard: `dashboard.cmd`), where
Lab0's full dossier, founders, sourced evidence and a drafted outreach message
are stored.
