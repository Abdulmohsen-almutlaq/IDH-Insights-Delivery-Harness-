"""The graph's state object.

Two kinds of field live here:

* **Overwrite fields** — the current best value (view_sql, semantics, profile).
* **Append-only fields** — annotated with a reducer so parallel or looping
  nodes accumulate rather than clobber. `scripts` and `findings` are the audit
  trail; they must never lose an entry.
"""

from __future__ import annotations

import operator
from typing import Annotated, Any, TypedDict

from aid.contracts import (
    ColumnStat,
    ExtractManifest,
    Finding,
    InvariantResult,
    ScriptRecord,
    SemanticsContract,
    Watch,
)


def _merge_counters(left: dict[str, int], right: dict[str, int]) -> dict[str, int]:
    """Reducer for per-gate retry counters."""
    out = dict(left)
    for key, value in right.items():
        out[key] = out.get(key, 0) + value
    return out


class RunState(TypedDict, total=False):
    # --- set at invocation -------------------------------------------------
    run_id: str
    watch: Watch

    # --- step 1-2: extraction plan ----------------------------------------
    view_sql: str | None
    declared_grain: list[str]
    expected_row_magnitude: int

    # --- step 3-4: materialized extract -----------------------------------
    view_name: str | None
    manifest: ExtractManifest | None
    schema: list[ColumnStat]

    # --- step 5-6: semantics ----------------------------------------------
    semantics: SemanticsContract | None
    # Why `semantics` is None, when a model answered but its answer failed
    # SemanticsContract's own validators. Without this the gate can only say
    # "no contract produced", and the retry is asked to fix a fault it was
    # never told about. Overwritten every attempt; cleared on success.
    contract_error: str | None

    # --- step 7: attested profile -----------------------------------------
    profile: dict[str, Any]
    # Control totals computed by `profile` from the extract. The agent never
    # sees or supplies these — it reports its own figure and the invariant
    # compares the two.
    control_totals_expected: dict[str, float]

    # --- step 8-10: the three exploratory stages ---------------------------
    # One summary per stage, each written by the agent that ran it and read by
    # every stage after. Prose rather than structure on purpose: these are
    # caveats and judgements passed between analysts, and forcing them into a
    # schema would drop exactly the hedges that make them useful.
    univariate_summary: str | None
    relational_summary: str | None

    # Stages the preconditions ruled out, with the reason. A stage that was
    # skipped and a stage that found nothing are not the same thing, and the
    # brief has to be able to tell a reader which happened.
    skipped_stages: Annotated[list[str], operator.add]
    # True when the hypothesis agent ran out of iterations without concluding.
    # Distinct from "nothing notable" — one is an answer, the other is a
    # truncated run wearing an answer's clothes.
    budget_exhausted: bool
    scripts: Annotated[list[ScriptRecord], operator.add]
    observations: Annotated[list[str], operator.add]

    # --- step 11-12: adjudication, verification and output -----------------
    invariants: Annotated[list[InvariantResult], operator.add]
    findings: Annotated[list[Finding], operator.add]

    # Things a deterministic check noticed and deliberately let through. Kept
    # apart from `errors` because they are not failures and must not read as
    # a correction to any agent, and apart from `observations` because those
    # are console narration that nothing persists — a warning has to survive
    # into run.json or the check that raised it recorded nothing at all.
    warnings: Annotated[list[str], operator.add]

    # The judge's verdict, keyed by index into `findings`. Kept beside the
    # findings rather than applied to them: a discarded finding still happened,
    # still cost scripts, and still belongs in the audit trail. Deleting it
    # would leave a run whose brief cannot be reconciled with its own history.
    discarded_findings: dict[int, str]
    finding_order: list[int]

    brief: str | None

    # --- control -----------------------------------------------------------
    # Overwritten by each gate as it runs. Routing reads this rather than
    # inspecting `errors`, which is append-only and so cannot answer "did the
    # gate that just ran pass?" once an earlier gate has failed.
    last_gate: dict[str, Any]

    # Keyed by gate name so each retry loop is bounded independently; a graph
    # with one shared counter lets an early loop starve a later one.
    retries: Annotated[dict[str, int], _merge_counters]
    errors: Annotated[list[str], operator.add]
    aborted_reason: str | None


# Retry budgets per gate. Reached => route to abort, not around the gate.
MAX_RETRIES: dict[str, int] = {
    "validate_sql": 2,
    "assert_semantics": 2,
}


def retry_count(state: RunState, gate: str) -> int:
    return (state.get("retries") or {}).get(gate, 0)


def last_failed_gate(state: RunState) -> str | None:
    """Which gate last ran and rejected, or None if the last one passed."""
    last = state.get("last_gate") or {}
    if not last.get("name") or last.get("passed"):
        return None
    return str(last["name"])


def last_rejection(state: RunState, gate: str | None = None) -> list[str]:
    """The full problem list from the most recent gate rejection.

    `state["errors"]` is append-only for the whole run, so slicing its tail
    can cut a single rejection's problem list in half once retries pile up —
    dropping the structural problem ("not a SELECT") in favour of a cosmetic
    one that happened to be appended later. Worse across gates: a
    `validate_sql` failure that was subsequently fixed stays in `errors`
    forever, so a tail slice can hand `derive_semantics` a SQL complaint on
    its FIRST attempt, under a heading announcing its previous contract was
    rejected. There was no previous contract.

    `last_gate` is overwritten each time any gate runs, so its `problems` is
    always exactly what the last attempt failed on — nothing more, nothing
    truncated, nothing from another gate. Pass `gate` to also require that
    the last gate to run was that one; leave it None (the abort node) to ask
    "why did whichever gate just ran say no".
    """
    last = state.get("last_gate") or {}
    if not last.get("name") or last.get("passed"):
        return []
    if gate is not None and last.get("name") != gate:
        return []
    return list(last.get("problems") or [])


def new_run_state(run_id: str, watch: Watch) -> RunState:
    return RunState(
        run_id=run_id,
        watch=watch,
        view_sql=None,
        declared_grain=[],
        view_name=None,
        manifest=None,
        schema=[],
        semantics=None,
        contract_error=None,
        profile={},
        control_totals_expected={},
        univariate_summary=None,
        relational_summary=None,
        skipped_stages=[],
        discarded_findings={},
        finding_order=[],
        budget_exhausted=False,
        scripts=[],
        observations=[],
        invariants=[],
        findings=[],
        warnings=[],
        brief=None,
        last_gate={},
        retries={},
        errors=[],
        aborted_reason=None,
    )
