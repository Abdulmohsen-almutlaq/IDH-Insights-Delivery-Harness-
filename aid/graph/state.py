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

    # --- step 7: attested profile -----------------------------------------
    profile: dict[str, Any]
    # Control totals computed by `profile` from the extract. The agent never
    # sees or supplies these — it reports its own figure and the invariant
    # compares the two.
    control_totals_expected: dict[str, float]

    # --- step 8-9: analysis ------------------------------------------------
    shape_summary: str | None
    # True when the hypothesis agent ran out of iterations without concluding.
    # Distinct from "nothing notable" — one is an answer, the other is a
    # truncated run wearing an answer's clothes.
    budget_exhausted: bool
    scripts: Annotated[list[ScriptRecord], operator.add]
    observations: Annotated[list[str], operator.add]

    # --- step 10-11: verification and output -------------------------------
    invariants: Annotated[list[InvariantResult], operator.add]
    findings: Annotated[list[Finding], operator.add]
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
        profile={},
        control_totals_expected={},
        shape_summary=None,
        budget_exhausted=False,
        scripts=[],
        observations=[],
        invariants=[],
        findings=[],
        brief=None,
        last_gate={},
        retries={},
        errors=[],
        aborted_reason=None,
    )
