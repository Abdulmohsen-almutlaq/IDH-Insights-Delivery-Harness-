# Audit — the semantic loop

**Scope:** `derive_semantics` ⇄ `assert_semantics` and the retry edge between them
(`aid/graph/nodes/semantics.py`, `aid/graph/routing.py`, `aid/graph/build.py:75-79`,
`aid/prompts/prompts/derive_semantics.json`, `SemanticsContract` in `aid/contracts.py`).

**Not in scope:** the semantics *authoring* path (`aid semantics drafts|check|promote`,
`aid/authoring/`, `tests/test_describe_loop.py`). Different loop, say the word and I'll do it.

**Verdict:** the load-bearing check is sound — check 3 proves the declared grain unique against
the real extract, and a fan-out cannot reach a brief through it. Everything below is around that
check: the correction channel feeding the retry, a prompt that describes a rejection that cannot
happen, a validator that crashes instead of retrying, and a warning written to nothing durable.

---

## 1. The correction channel is wrong, and the fix already exists 12 files away

`aid/graph/nodes/semantics.py:49`

```python
errors=(state.get("errors") or [])[-3:],
```

Your working tree changes exactly this line in `plan_extract` to `_last_rejection(state)`, with a
comment explaining why the tail slice is wrong. `derive_semantics` is the other call site and
still has the old form. Two concrete failures:

| Failure | How |
|---|---|
| **Truncation** | `_reject` returns `problems + drift` — up to 5 entries from one rejection. `[-3:]` keeps volume + drift and silently drops the structural problems (missing columns, measure/`never_sum` clash) that the model actually has to fix. |
| **Cross-contamination** | `errors` is append-only for the *whole run*. `validate_sql` gets 2 retries and pushes its problems onto the same list. On `derive_semantics`'s **first** attempt, the prompt can render "PREVIOUS CONTRACT REJECTED AGAINST THE REAL ROWS — references tables not declared by the watch". There was no previous contract. |

There is a third, subtler one: the drift string says `(allowed — the returned grain is proven
unique below)`, and it is rendered under the header *"Deterministic checks found the problems
below. They are facts about the data, not opinions."* You are telling the model an explicitly
permitted outcome is a problem to revise away.

**Fix, in order.** `assert_semantics._reject` does not put `problems` in `last_gate` — so the
`_last_rejection` pattern cannot be copied over until it does.

1. `_reject` → `"last_gate": {"name": "assert_semantics", "passed": False, "problems": problems}`
2. Add a `_last_rejection` equivalent (or lift `extract.py`'s into a shared helper — it is now
   needed twice, which is the argument for hoisting it).
3. Pass `problems` only. Drift is a warning; it does not belong in a correction block.

**Resolved.** `last_rejection(state, gate)` now lives in `aid/graph/state.py`, used by both
`plan_extract` and `derive_semantics`; `_reject` in both `extract.py` and `semantics.py` carries
`problems` in `last_gate`. Step 3 changed on implementation: drift ships alongside `problems` when
it rides a rejection, but the false `"(allowed — proven unique below)"` parenthetical is gone —
see #2's resolution. A bare fact next to a real problem is accurate; a claim of proof next to a
rejection was not.

## 2. The prompt promises a rejection the gate does not perform

`derive_semantics.json:12` tells the model:

> your grain vs. the planner's declared grain: checked for agreement.

Check 4 does the opposite, deliberately, with a five-line comment saying why: drift is recorded,
not rejected, because `plan_extract` declares a grain before any data exists and failing here
fails a run for improving its own assumption.

This is not cosmetic. It pushes against the prompt's own rule two lines earlier — *"Minimal — do
not pad it with extra columns to force uniqueness."* A model that believes it will be failed for
disagreeing with the planner will pad the grain to match, which is the behaviour the field
definition exists to prevent.

**Fix:** replace with what actually happens — *"your grain vs. the planner's declared grain:
compared and recorded. Disagreement is allowed; state the grain the data supports."*

**Resolved** — `derive_semantics.json` now says exactly that.

## 3. A contract violation crashes the run instead of spending its retries

`SemanticsContract` carries two model-facing validators: `grain` has `min_length=1`, and
`_no_overlap_with_measures` raises on a measure/`never_sum` clash. Both fire during construction.

Both LLM clients construct with a bare `schema(**payload)` — `aid/llm.py:214` (Anthropic) and
`aid/llm.py:336` (OpenAI-compatible). Neither catches `ValidationError`. So it is
provider-independent, not a quirk of one path.

`run_watch` (`aid/runner.py:150`) wraps `app.invoke` in `try/finally` with no `except`. The
exception escapes the runner, so `logger.write_summary()` and `write_run_summary()` never run —
**no `run.json` for that run at all.** The failure is not "aborted with a reason"; it is a
missing artifact.

Two consequences worth separating:

- `assert_semantics` check 2 (measure/`never_sum` clash) is **unreachable**. Any contract that
  would trip it died at parse time. It is a correct check guarding a state that cannot arrive.
- The retry loop that exists for exactly this — "the model got the contract wrong, tell it and
  ask again" — is bypassed for the two failure modes the contract itself can detect.

**Fix:** catch `ValidationError` in `derive_semantics` and return

```python
{"semantics": None, "errors": [str(exc)], "observations": [f"derive_semantics: invalid contract — {exc}"]}
```

and let `assert_semantics`'s existing `contract is None` branch (`semantics.py:67`) do the
rejecting. That branch is already correct; the gap is only that nothing currently reaches it.

**Do not** have `derive_semantics` return a `_reject` shape itself. `derive_semantics →
assert_semantics` is an unconditional edge (`build.py:75`), so this node cannot route and must
not set `last_gate` or `retries`: `assert_semantics` would run anyway, reject a second time for
the same failure, and burn the budget of 2 in a single round. Pre-setting `last_gate` before the
gate has run is also the exact thing the `state.py:96` comment says `last_gate` exists to prevent.

**Resolved.** `derive_semantics` catches `ValidationError`, returns `{"semantics": None,
"contract_error": <detail>, ...}`, and `assert_semantics`'s `contract is None` branch now reads
`contract_error` and names the offending field instead of saying "no contract produced." Only
`ValidationError` is caught — a malformed tool call that never reaches `SemanticsContract(...)`
(a `StopIteration` from the Anthropic client's `next(...)`, or a JSON-parse failure in the
OpenAI-compatible client's `_extract_json`) still escapes `run_watch` uncaught. That is a
different, pre-existing gap in `aid/llm.py` and out of scope here.

## 4. Only three of the five checks are fixable by the node the retry targets

The retry edge routes to `derive_semantics`, which can change one thing: the contract. Reading
the five checks against that:

| # | Check | Retry target can fix? |
|---|---|---|
| 1 | Declared columns exist in the extract | **yes** — rename/drop |
| 2 | Measure / `never_sum` clash | **unreachable** — see #3 |
| 3 | Declared grain is unique over all rows | **yes** — the real check, and the one that works |
| 4 | Grain drift vs. `plan_extract` | non-rejecting by design |
| 5 | Rows > 20× `expected_row_magnitude` | **no** |

Check 5 asks `derive_semantics` to fix a row count produced by a SELECT it did not write and
cannot rewrite. The extract is already materialized and past the airgap. A run that trips only
check 5 — plausible: a correct, genuinely unique grain on a table far bigger than the planner
guessed — burns two agent calls re-deriving an identical contract and then aborts.

This is waste, not a correctness hole: it aborts, it does not deliver a wrong brief. But the
diagnosis it prints ("likely join fan-out") is aimed at the wrong node. Either route a check-5
failure back to `plan_extract`, or demote it to a warning alongside drift and let check 3 carry
the fan-out case — which it already does, more directly, by proving uniqueness.

**Resolved — third option, not either of the above.** `after_assert_semantics` (`routing.py`)
now reads a `fatal` flag on the rejection: `_route` checks it before the retry budget, scoped to
the gate that set it (`last.get("name") == gate and last.get("fatal")`, so a fatal left by
`validate_sql` cannot abort `assert_semantics` mid-run — covered by
`test_a_fatal_left_by_another_gate_does_not_abort_this_one`). Check 5 now calls
`_reject(..., fatal=True)`, which routes straight to `abort` without touching
`retries["assert_semantics"]`. Neither original option fit: routing to `plan_extract` needs a new
graph edge for one check, and a bare warning lets a run that is 20x the planner's estimate reach
`brief` — the fan-out signal check 3 would "carry instead" only holds if the fan-out also breaks
grain uniqueness, which is not guaranteed. Fatal-abort keeps the invariant of exactly three exits
(`ok` / `retry` / `abort`) intact — it reaches `abort` sooner, it does not add a fourth exit — and
the abort message now names the reason plainly instead of asking the model to retry.

## 5. "Recorded, not rejected" records it nowhere durable

Check 4's whole justification is that drift is *recorded*. Trace where:

- `assert_semantics` puts it in `observations`.
- `write_run_summary` (`aid/runner.py:206-229`) does not include `observations`. Or the semantics
  contract.
- `report.py` writes to `observations` twice and reads it zero times — nothing reaches `brief.md`.
- `run_watch` uses `build_graph()` with no checkpointer, so the state dict is garbage after the
  call returns.

The drift warning survives only in the in-memory dict `run_watch` returns. A run whose grain
silently changed from the plan is indistinguishable, a week later, from one where it did not.

**Fix:** the cheap version is one key in `write_run_summary` — `"semantics"` (the contract) and
`"warnings"` (the drift strings). That makes the comment's claim true for the cost of two lines.

**Resolved.** `RunState` gained an append-only `warnings` field (`aid/graph/state.py`), separate
from `errors` (a correction to an agent) and `observations` (console narration nothing persists).
`assert_semantics` writes drift there instead of `observations`. `write_run_summary` now includes
both `"warnings"` and `"semantics"` — two keys, as scoped, not one; the contract needs to ship
alongside the warning about it, or "grain drifted to X" is unverifiable from `run.json` alone.
Covered by `test_run_json_keeps_the_warnings_and_the_contract`.

## 6. The `abort` exit has the same bug, and this one is persisted

`aid/graph/nodes/report.py:319`

```python
reason = "; ".join((state.get("errors") or [])[-3:]) or "unknown"
```

Third instance of a tail slice over an append-only whole-run error log, and the worst-placed of
the three. Unlike the observations in #5, `aborted_reason` **is** durable — it goes into
`run.json` (`runner.py:212`) and into `brief.md`. So a run that dies on `assert_semantics` can
record, as its official cause of death, a `validate_sql` problem from a retry that was
subsequently fixed.

Same fix as #1, and it is the reason to hoist the helper rather than copy it: `last_gate` is
overwritten by whichever gate ran last, so `last_gate["problems"]` is always exactly what killed
the run. Read it, and make it gate-agnostic here since `abort` serves both gates.

While in this node: the fixed sentence *"the run could not establish what one row of its own
extract represents"* is true for an `assert_semantics` abort and false for a `validate_sql` one,
which never got as far as an extract. `last_gate["name"]` is available — say which gate stopped
the run.

**Resolved.** `abort` (`aid/graph/nodes/report.py`) now uses `last_failed_gate(state)` and
`last_rejection(state)` (no `gate` argument — this node runs after either gate, so it reads
"whichever one just failed"). `aborted_reason` is the joined `problems`, falling back to the last
entry of `errors` only if `last_gate` is somehow empty. The brief text branches on which gate
stopped the run: a `validate_sql` abort now says "no data was pulled at all" instead of the
extract-grain sentence. Covered by `test_the_abort_reason_names_the_gate_that_actually_failed`
and `test_an_abort_before_the_extract_does_not_blame_the_extract`.

## 7. Smaller notes

- **Both nodes read the full extract into memory** (`pl.read_parquet` at `semantics.py:36` and
  `:70`), once per retry — up to 6 full reads. `pl.scan_parquet` covers both uses (a `.head(20)`
  and a duplicate check over the grain columns).

  **Resolved, partially.** `derive_semantics`'s `.head(20)` now scans. `assert_semantics` scans
  for the column-existence check (`.collect_schema().names()`, no full read) but collects before
  the uniqueness check: `LazyFrame` has no `is_duplicated`, and proving uniqueness has to see
  every row regardless, so there was nothing left to save there. Confirmed empirically —
  `hasattr(pl.LazyFrame, "is_duplicated")` is `False` on the pinned polars version (1.43.2).
- **`extract_path()` raises on a purged run** and neither node handles it. Not reachable through
  `run_watch` today — `materialize` just wrote the file. It *is* reachable through
  `build_with_sqlite_checkpointer`, which exists to resume a run after a crash; resume after the
  TTL sweep and both nodes take an unhandled `FileNotFoundError`. Worth a line in the docstring
  at minimum, since the tombstone message is written for a human and here it would surface as
  a traceback.

  **Not resolved.** Left as noted — out of scope for the semantic loop itself, and the fix belongs
  wherever `build_with_sqlite_checkpointer`'s resume path is exercised, not in these two nodes.
- **`derive_semantics` calls `deps.db.describe_table` directly** (`semantics.py:37`) while your
  working-tree change routes `plan_extract` through the new memoizing `deps.describe_table`.
  Same tables, same run, already cached — switch it and the call is free.

  **Resolved** — `derive_semantics` now calls `deps.describe_table(name)`.

---

## Status: all six findings fixed and tested

Applied in `aid/graph/state.py`, `aid/graph/routing.py`, `aid/graph/nodes/{semantics,extract,
report}.py`, `aid/runner.py`, `aid/prompts/prompts/derive_semantics.json`. Each finding's
"Resolved" note above says exactly what landed and where it differs from the fix originally
proposed here — #4 shipped a third option (fatal-abort) instead of either offered one; #1's step 3
and #5's "one key" both changed shape once the code was written. Regression coverage added to
`tests/test_gates.py`, one test per finding plus the cross-gate edge case for #4's fatal flag —
`test_a_stale_validate_sql_rejection_never_reaches_derive_semantics`,
`test_the_gate_hands_the_retry_its_own_problems_and_only_those`,
`test_the_drift_note_does_not_call_a_rejected_grain_proven`,
`test_drift_that_passes_is_recorded_somewhere_durable`,
`test_run_json_keeps_the_warnings_and_the_contract`,
`test_a_contract_that_fails_its_own_validators_rejects_instead_of_raising`,
`test_a_volume_blowout_aborts_without_spending_a_retry`,
`test_a_fixable_rejection_still_gets_its_retries`,
`test_a_fatal_left_by_another_gate_does_not_abort_this_one`,
`test_the_abort_reason_names_the_gate_that_actually_failed`,
`test_an_abort_before_the_extract_does_not_blame_the_extract`.

**Incidental fix, outside this audit's scope.** `aid/prompts/prompts/plan_extract.json`'s system
text contained a bare `{{errors}}` token — system text only ever receives shared-fragment
substitution, never per-render values, so this raised `ValueError` in the prompt registry's
`lru_cache`d loader and broke every prompt in the process, blocking all tests. Fixed the one line
to describe the correction block instead of interpolating a token it cannot resolve; left the rest
of that file's rewrite untouched.

**Verification.** `tests/test_gates.py` (48 passed, 1 skipped), `test_prompts.py` +
`test_dataset_agnostic.py` + `test_eda_stages.py` + `test_semantics_proofs.py` +
`test_contract_and_verification.py` (80 passed), and the full suite minus the two Docker-backed
sandbox files (461 passed, 2 skipped, 2 failed). Both failures are pre-existing and environmental,
not caused by this change — neither touches a file in this diff:
`test_postgres.py::test_describe_table_carries_the_semantics_yaml` fails because
`aid/data/joins.yaml` (gitignored generated catalog output) does not exist on this checkout, so
`unsafe_joins()` is empty; `test_setup_api.py::test_read_only_instances_offer_no_working_button`
fails because this machine's `.env` sets `AID_ENABLE_AUTHORING=1`.
