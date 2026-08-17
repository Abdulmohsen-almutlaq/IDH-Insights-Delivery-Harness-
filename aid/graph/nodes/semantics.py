"""Steps 5-6: state what one row is, then prove it against the real rows.

`introspect` gave us `revenue: Float64`. That is schema, not semantics — it is
identical whether the view is one row per order or one row per order line, and
summing it is correct in the first case and double-counts in the second. This
pair of nodes is what closes that gap, and `assert_semantics` is where a
fan-out join dies instead of reaching a brief.
"""

from __future__ import annotations

import json
from typing import Any

import yaml
from langchain_core.runnables import RunnableConfig

from aid.contracts import SemanticsContract
from aid.data import joins_for, load_overview
from aid.graph.state import RunState
from aid.ports import deps_from, set_log_node
from aid.prompts import get_prompt

# How much larger than the agent's own estimate the extract may be before we
# call it a fan-out. Generous, because the estimate is an order of magnitude.
FANOUT_FACTOR = 20


def derive_semantics(state: RunState, config: RunnableConfig) -> dict[str, Any]:
    """AGENT. View SQL + source semantics + samples -> a semantics contract."""
    import polars as pl

    set_log_node(config, "derive_semantics")
    deps = deps_from(config)
    prompt = get_prompt("derive_semantics")
    sample = pl.read_parquet(deps.extract_path()).head(20).to_dicts()
    sources = {name: deps.db.describe_table(name) for name in state["watch"].datasets}

    user = prompt.render_user(
        view_sql=state["view_sql"],
        schema=json.dumps([c.model_dump() for c in state["schema"]], indent=2),
        # Step 1 of this node's decision procedure is "walk each join" — so it
        # needs the proven cardinalities, not just each table in isolation.
        overview=yaml.safe_dump(load_overview(), sort_keys=False, allow_unicode=True),
        joins=yaml.safe_dump(joins_for(state["watch"].datasets), sort_keys=False,
                             allow_unicode=True),
        sources=json.dumps(sources, indent=2, default=str),
        sample=json.dumps(sample, indent=2, default=str),
        errors=(state.get("errors") or [])[-3:],
    )

    contract: SemanticsContract = deps.llm.structured(
        system=prompt.system, user=user, schema=SemanticsContract
    )
    return {
        "semantics": contract,
        "observations": [f"derive_semantics: grain={contract.grain}"],
    }


def assert_semantics(state: RunState, config: RunnableConfig) -> dict[str, Any]:
    """GATE. Deterministic. Proves the declared grain on the actual extract."""
    import polars as pl

    deps = deps_from(config)
    contract = state.get("semantics")
    if contract is None:
        return _reject(["no semantics contract produced"])

    df = pl.read_parquet(deps.extract_path())
    available = set(df.columns)
    problems: list[str] = []

    # 1. Every declared column must actually exist.
    declared = set(contract.grain) | set(contract.measures) | set(contract.dimensions) | set(contract.never_sum)
    if contract.time_column:
        declared.add(contract.time_column)
    missing = sorted(declared - available)
    if missing:
        problems.append(f"contract names columns absent from the extract: {missing}")

    # 2. A column cannot be both summable and never-summable.
    clash = sorted(set(contract.never_sum) & set(contract.measures))
    if clash:
        problems.append(f"columns declared both measure and never_sum: {clash}")

    # 3. The grain must hold. This is the check that catches a fan-out join.
    grain = [c for c in contract.grain if c in available]
    if grain and not missing:
        dup_mask = df.select(grain).is_duplicated()
        dup_rows = int(dup_mask.sum())
        if dup_rows:
            examples = df.filter(dup_mask).select(grain).unique().head(3).to_dicts()
            problems.append(
                f"declared grain {grain} is not unique: {dup_rows} of {df.height} rows "
                f"share a key. Examples: {examples}. Either the grain is wrong or the "
                f"query fans out — if it fans out, every measure is duplicated."
            )

    # 4. Grain drift is recorded, not rejected. `plan_extract` declares a grain
    # before any data exists; this node decides with 20 real rows and the proven
    # join cardinalities in hand, so when the two disagree the later one is
    # usually the better answer. Failing here fails a run for improving its own
    # assumption. Safety does not rest on the two agreeing — it rests on check 3
    # above, which proves the returned grain unique against the actual extract
    # and still has to pass either way.
    promised = state.get("declared_grain") or []
    drift: list[str] = []
    if promised and set(promised) != set(contract.grain):
        drift.append(
            f"grain drifted: plan_extract declared {sorted(promised)}, "
            f"derive_semantics returned {sorted(contract.grain)} "
            f"(allowed — the returned grain is proven unique below)"
        )

    # 5. Volume sanity against the planner's own estimate.
    expected = state.get("expected_row_magnitude") or 0
    if expected > 0 and df.height > expected * FANOUT_FACTOR:
        problems.append(
            f"extract has {df.height} rows against an estimate of ~{expected} "
            f"(>{FANOUT_FACTOR}x); likely join fan-out"
        )

    if problems:
        return _reject(problems + drift)

    return {
        "last_gate": {"name": "assert_semantics", "passed": True},
        "observations": [
            f"assert_semantics: grain {contract.grain} verified unique over {df.height} rows"
        ] + [f"assert_semantics: WARNING — {d}" for d in drift],
    }


def _reject(problems: list[str]) -> dict[str, Any]:
    return {
        "last_gate": {"name": "assert_semantics", "passed": False},
        "errors": problems,
        "retries": {"assert_semantics": 1},
        "observations": [f"assert_semantics: REJECTED — {'; '.join(problems)}"],
    }
