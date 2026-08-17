# AI Data Investigation Platform — Autonomous Data Analyst Harness

## Context

**The problem.** Decision-makers at a company need analysis they can act on, but analysts are a bottleneck and dashboards go unread. The gap isn't computation — it's that nobody is continuously *looking* at the data and telling a human when something has actually changed and matters.

**The idea being built.** An AI harness that acts as a data scientist / data analyst: it runs on a loop, embeds into the company's existing communication channels rather than adding a new tool, and produces decision-ready briefs for leadership. The load-bearing constraint, and the reason this can be trusted at all: **the model never computes the numbers.** It writes analysis code; a sandbox executes that code against real data; results come back as observations. Every figure in a brief traces to a script that ran, so it is reproducible and auditable.

**What this plan builds.** A thin vertical slice that proves the riskiest path end to end — one scheduled trigger, one data source, sandboxed execution, correctness invariants, one delivered brief. Not a general-purpose autonomous data scientist.

**Stated assumptions** (each is a decision the user can widen later):
- **Output contract:** decision-ready briefs. A human decides. The system never acts on the business.
- **Scope:** a recurring monitored report over a declared set of metrics — not open-ended ask-anything.
- **Data:** stack not yet chosen, so we build a connector *interface* plus one concrete adapter (local files: CSV/Parquet). Adding Snowflake/BigQuery/Postgres later is a new adapter, not a redesign.
- **Language:** Python. Non-negotiable in practice — the sandbox needs pandas/polars/scipy, and the model is strongest writing analysis code in Python.
- **Model:** `claude-opus-5` with adaptive thinking, `effort: "high"`, streaming.

---

## Assessment of the original idea

Recorded here because the design decisions below only make sense against this reasoning.

### What is right

**"The harness doesn't do the EDA itself — the sandbox does" is the whole ballgame.** This is the single strongest idea in the concept and everything else is built to protect it. The model writes code; the sandbox executes it against real data; results return as observations. The consequence is what makes the output usable by a decision-maker: every number in a brief traces back to a script that actually ran against a pinned snapshot, so it is reproducible and auditable rather than plausible-sounding. The harness must be built so the model *cannot* report a figure it did not compute — hence the evidence-ID enforcement in §4.

**"Dissolving into the ecosystem" is the right distribution instinct.** Delivering into Slack/email/existing BI rather than building another dashboard. Most internal analytics tools die because nobody opens them. Worth noting this is also the *easiest* part, which is why it is scheduled last — it carries almost no technical risk and shipping it early would create false confidence.

**The loop is right in principle.** Continuous monitoring is what a human analyst cannot do at scale, and it is the actual product differentiator versus on-demand querying.

### What will break, and what this plan does about it

| Risk | Why it bites | Mitigation in this plan |
|---|---|---|
| **"Provides decisions" is unresolved** — "do X" vs. "here's the finding, its size, and what would change it" are different products with different accountability | Shipping the wrong one is a rewrite, not a tweak | Resolved as **decision-ready briefs**; a human decides, the system never acts on the business (§ Stated assumptions) |
| **The loop is the fastest path to being muted** — scan enough metrics on a schedule and chance anomalies surface daily | Two weeks of noise and the channel is muted; the product is then dead regardless of quality | Watch registry with materiality thresholds, structural suppression fingerprint, and an explicit "nothing notable" state (§1, §6) |
| **"Sandbox" is doing two unrelated jobs** | Conflating them means doing neither well — different mechanisms entirely | Split explicitly into **security** (no egress, read-only mounts, resource caps) and **reproducibility** (pinned snapshot, saved scripts, deterministic replay) (§3) |
| **The real risk is the data, not the agent** — generated SQL/pandas against tables the model doesn't understand produces confidently wrong numbers | A wrong join granularity double-counts revenue and exits 0. No error, no warning, wrong brief | A semantics layer (grain, units, safe joins, never-sum columns) is treated as a **prerequisite, not a nice-to-have** (§2) |
| **Execution success ≠ analysis correctness** | The single most likely way this ships a wrong number to an executive | Automatic invariants outside the model's control: control-total reconciliation, row-count sanity, date coverage, duplicate-key detection (§5) |
| **Self-reported confidence reads like statistics and isn't** | It is the field a reviewer would most want to trust, and it would be the least trustworthy thing in the brief | `confidence` **dropped from v1** entirely; gate on magnitude, which is checkable. Reintroduce only as a computed value with a script behind it (§4) |

### The one thing to resist

Do not build a general-purpose autonomous data scientist. With this much specification and an empty repo, a broad plan is unfalsifiable and will not ship. The plan below is deliberately one watch, one connector, one delivery channel — narrow enough that "does it work?" has a yes-or-no answer. Everything deferred is named explicitly in the final section so the narrowing is a visible decision rather than an oversight.

---

## Architecture

```
scheduler ──> watch registry (YAML) ──> for each watch:
                                          │
                    ┌─────────────────────┴──────────────────────┐
                    │  1. snapshot data (pinned, immutable)      │
                    │  2. agent loop  ── writes code ──> SANDBOX │
                    │                 <── observations ──        │
                    │  3. invariant checks (automatic)           │
                    │  4. materiality gate + dedup               │
                    │  5. brief ──> delivery adapter             │
                    └────────────────────────────────────────────┘
                                          │
                                   findings store
```

The agent lives only in step 2. Steps 1, 3, 4 are deterministic code the model cannot skip or talk its way past.

---

## Components

### 1. Watch registry — `watches/*.yaml`

Declarative. This is what stops the loop from becoming noise.

```yaml
id: weekly_revenue_by_region
schedule: "0 8 * * MON"
question: "Did revenue by region shift materially versus the prior 8 weeks?"
datasets: [orders, regions]
dimensions: [region]             # the axis findings are reported along
materiality:
  min_relative_change: 0.08      # ignore anything under 8%
  min_absolute_value: 25000      # ignore small-base noise
control_totals:                  # invariants the analysis must reconcile to
  - dataset: orders
    metric: total_revenue
    tolerance: 0.001
suppression:
  repeat_window_days: 14         # don't re-report the same finding
```

Without `materiality` and `suppression`, a scheduled scan surfaces chance anomalies daily and gets muted within two weeks. Treat these as required fields, not options.

### 2. Data layer — `src/data/`

- `connector.py` — abstract interface: `list_datasets()`, `describe(name)`, `snapshot(names, dest)`.
- `file_connector.py` — the one concrete adapter. Reads CSV/Parquet from a configured directory.
- `semantics/*.yaml` — **the highest-value artifact in the repo.** Per-table: grain (one row = what), column meanings, units, known join keys, safe-join warnings, and any column that must never be summed. Generated SQL/pandas against tables the model doesn't understand is the #1 source of confidently wrong numbers, and it throws no error. This file is what prevents it.
- `snapshot.py` — copies the requested datasets to a run-scoped, read-only directory and records a manifest: file hashes, timestamp, and the **attested statistics** (row counts, per-column null rates) that the agent tools are allowed to report without a script. See "Attested statistics" under §4. The snapshot is what makes a run re-executable months later.

### 3. Sandbox — `src/sandbox/`

Two jobs, deliberately separated:

**Security** — Docker container per run: `--network=none`, `--read-only` rootfs, read-only bind-mount of the snapshot, tmpfs writable artifacts dir, `--memory`, `--cpus`, wall-clock timeout, non-root user, no credentials in the environment. The data connector runs *outside* the sandbox; the sandbox only ever sees the snapshot files.

**Reproducibility** — pinned base image with a locked dependency set, every executed script saved to `runs/<run_id>/scripts/NNN.py` alongside its stdout/stderr and exit code, plus the snapshot manifest. `python -m src.replay <run_id>` re-runs the whole thing and asserts identical output.

> Windows note: this requires Docker Desktop. Provide `--unsafe-local-exec` (subprocess, no isolation) for local development only. **Gate it on the data source, not the output** — the danger is unsandboxed code running against real company data, regardless of where the brief goes. Refuse unless the connector root resolves to the `fixtures/` directory.

### 4. Agent tools — `src/agent/tools.py`

Narrow, typed, deterministic-shaped. Every observation returns `{status, summary, next_actions, artifacts}` so failures carry recovery hints instead of a bare traceback.

| Tool | Purpose |
|---|---|
| `list_datasets()` | Names + **attested** row counts (from the snapshot manifest) |
| `describe_dataset(name)` | Schema, dtypes, **attested** null rates, sample rows, **and the semantics YAML for that table** |
| `run_analysis(code, purpose)` | Executes Python in the sandbox against the snapshot. Returns stdout, any written artifacts, exit code. This is the only path to a *derived* number. |
| `emit_finding(...)` | Structured: `claim`, `magnitude`, `direction`, `evidence_ids`, `what_would_change_this`, `recommended_action`. |

**Attested statistics.** Row counts and null rates are numbers, and if they reach the model outside `run_analysis` they have no provenance — a finding could rest on a null rate with no script behind it while still passing validation, because the *claim* cites a script even though the load-bearing figure didn't come from one. So `snapshot.py` computes these during snapshotting and records them in the manifest with IDs of the form `manifest:<dataset>:<stat>`. They are then citable evidence like any script. Any statistic not in the manifest must be derived via `run_analysis`.

**Evidence is a schema requirement, not prose.** `evidence_ids` is `List[str]`, `min_length=1`, and every element must resolve to either a `script_id` from this run or a `manifest:` ID from this snapshot. Enforce in the tool's input schema (`strict: true`) *and* re-validate server-side in the handler — a schema the model satisfies with a plausible-looking fake ID is not a guard. This is the enforcement point for "the model never computes the numbers."

**No `confidence` field.** A model-emitted float compared against a numeric threshold reads like statistics and isn't — and it's the field a reviewer would most want to trust. Two honest options, in order of preference:
- **v1 (chosen):** drop `confidence` entirely and drop `min_confidence` from the materiality gate. Gate on magnitude, which is checkable.
- **v2:** reintroduce it only as a *computed* value — the watch declares a test (prior-period variance band, or a p-value from a specified test), `run_analysis` computes it, and the finding cites the script. Then the gate is comparing a real number.

Leaving both a self-reported score and a gate that reads it is the worst of the three options.

Use the SDK **tool runner** (`client.beta.messages.tool_runner`) rather than a hand-written loop — it gives per-turn hooks for approval, logging, and result inspection without owning the loop. Cap with `max_iterations` and `output_config.task_budget` so a runaway analysis can't burn the budget.

### 5. Invariant checks — `src/verify/invariants.py`

Runs automatically after each `run_analysis`, outside the model's control. **Execution success is not analysis correctness** — a wrong join granularity double-counts revenue and exits 0.

- Row-count sanity: result rows vs. input rows for the declared grain.
- Control-total reconciliation: the analysis's totals must match the watch's `control_totals` within tolerance.
- Date-range coverage: no silently dropped periods.
- Null-rate deltas vs. the prior run.
- Duplicate-key detection on any join output.

A failed invariant is fed back to the agent as an error observation with the specific mismatch, so it can correct rather than silently ship a wrong number.

### 6. Findings, materiality, delivery — `src/report/`

- `store.py` — SQLite. Findings keyed by `(watch_id, fingerprint)` with first-seen/last-seen. Powers suppression of repeats.

  **The fingerprint is `hash(watch_id + sorted(dimension_values) + direction)` — structural only.** This is a one-line decision that determines whether v1 survives contact with users, so it's pinned here rather than left to implementation. Magnitude is deliberately excluded: include it and every re-measurement of the same ongoing shift is a "new" finding, so suppression never fires and the loop becomes noise. Claim text is deliberately excluded too: model phrasing drifts between runs, which defeats matching just as thoroughly. "EMEA revenue is still up" is the same finding on Monday and Tuesday; only its size moved.

- `gate.py` — applies the watch's materiality thresholds (magnitude only — see the `confidence` note above). Findings below threshold are stored but not delivered.
- `brief.py` — renders the brief: headline, finding, magnitude, confidence, what would change the answer, recommended action, and a link to the run's scripts and snapshot manifest.
- `delivery/` — `console.py` and `file.py` first. `slack.py` behind the same interface later (this is the "dissolve into the ecosystem" part — deliberately last, because it's the easy part and the least risky to defer).
- **An explicit "nothing notable" state.** When no finding clears the gate, the brief says so in one line. Silence is indistinguishable from a broken pipeline; a quiet-but-alive signal is what keeps the loop trusted.

### 7. Orchestration — `src/loop.py`

Reads the watch registry, evaluates schedules, and runs the pipeline per due watch. Start with a single `run --watch <id>` command; add the scheduler once one watch works end to end.

---

## Build order

1. **`src/data/` + a synthetic dataset with a planted anomaly.** No agent yet.
2. **`src/sandbox/`** — get `run_analysis` executing hand-written code in Docker against a snapshot, with artifacts and script capture. Verify network is actually unreachable from inside.
3. **`src/verify/invariants.py`** against hand-written correct and deliberately-wrong analyses. Confirm the wrong-join case is caught.
4. **`src/agent/`** — tools + tool runner + system prompt. First real agent run.
5. **`src/report/`** — store, gate, brief, console delivery.
6. **`src/loop.py`** — one watch, one schedule.
7. Slack/email delivery adapter.

Steps 2 and 3 are the risky ones. If the sandbox doesn't isolate or the invariants don't catch a planted error, the rest of the system is a demo.

---

## Verification

**The end-to-end test that matters:** a synthetic `orders` dataset where the correct answer is known by hand.

1. Generate `fixtures/orders.parquet` with a deliberate, hand-computable anomaly — EMEA revenue up exactly 23.4% week-over-week — and **2–5% random wobble on every other region.** The noise is the point: if the others are exactly flat, "EMEA only" passes trivially and the test proves nothing about the gate. With wobble, "EMEA only" is a real assertion that the 8% floor is wired up and actually consulted.
2. Write `watches/test_revenue.yaml` with a materiality floor of 8% and a control total.
3. `python -m src.loop run --watch test_revenue --deliver console`
4. **Assert:** the brief reports EMEA, the magnitude matches the planted 23.4% to two decimals, and no wobbling region is reported.
5. **Assert:** `runs/<run_id>/scripts/` contains executable Python, and re-running it by hand reproduces the same figure.
6. `python -m src.replay <run_id>` produces byte-identical output.

**Negative tests — each of these must fail loudly, not silently:**
- Sandbox isolation: an analysis script calling `urllib.request.urlopen("https://example.com")` fails with a network error.
- Sandbox isolation: a script writing to the snapshot directory fails with a read-only error.
- Invariants: an analysis with a deliberately wrong join grain (double-counting revenue) is caught by control-total reconciliation and surfaced to the agent, not shipped.
- Invariants, false positive: a *correct* analysis against a **misconfigured** control total. This tells you what a wrong invariant costs — does the agent correct course, give up cleanly, or loop retrying forever? A guard whose failure mode is an infinite retry is worse than no guard.
- Fabrication guard: `emit_finding` with empty `evidence_ids` is rejected by the schema; `emit_finding` citing a well-formed but non-existent `script_id` or `manifest:` ID is rejected by the handler.
- Materiality: a 3% change with an 8% floor produces the "nothing notable" brief, not a finding.
- Suppression: running the same watch twice in a day delivers once — **and** a second run where EMEA has moved to +31% still suppresses, proving magnitude is excluded from the fingerprint.
- Budget: `max_iterations` and `task_budget` terminate a deliberately unbounded analysis.

**Cost/latency baseline:** record tokens and wall-clock per run from `usage` so the effort level can be tuned against real workloads rather than guessed.

---

## Deliberately out of scope for v1

Named so they're a decision, not an oversight: multi-source joins across connectors, ask-anything natural-language querying, autonomous action on the business, self-serve watch authoring by non-engineers, and multi-tenant isolation. Each is a clean addition on top of this skeleton once the sandbox-plus-invariants core is proven.
