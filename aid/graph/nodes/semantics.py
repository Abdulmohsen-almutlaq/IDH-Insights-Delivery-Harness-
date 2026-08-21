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
from pydantic import ValidationError

from aid.contracts import SemanticsContract
from aid.data import joins_for, load_overview
from aid.graph.state import RunState, last_rejection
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
    # Twenty rows out of an extract that can be millions: scan, do not read.
    sample = pl.scan_parquet(deps.extract_path()).head(20).collect().to_dicts()
    # Memoized for the life of the run. `plan_extract` already described these
    # same tables, possibly three times across its own retries; the schema
    # cannot have changed since — nothing between there and here writes.
    sources = {name: deps.describe_table(name) for name in state["watch"].datasets}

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
        # Exactly what the last attempt was rejected for, and nothing else. A
        # tail slice of `errors` would hand this node a `validate_sql` complaint
        # from earlier in the run on its FIRST attempt, under a heading saying
        # its previous contract was rejected. See `last_rejection`.
        errors=last_rejection(state, "assert_semantics"),
    )

    try:
        contract: SemanticsContract = deps.llm.structured(
            system=prompt.system, user=user, schema=SemanticsContract
        )
    except ValidationError as exc:
        # SemanticsContract validates itself — an empty grain, or a column
        # declared both additive and never_sum. That check firing means the
        # model got the contract wrong, which is the precise thing the gate
        # below plus the retry edge exist to handle. Letting it raise instead
        # skips both AND escapes `run_watch`'s try/finally, so the run ends
        # with no run.json at all: not an abort, a missing artifact.
        detail = "; ".join(
            f"{'.'.join(str(p) for p in e['loc']) or '(contract)'}: {e['msg']}"
            for e in exc.errors()
        )
        return {
            "semantics": None,
            "contract_error": detail,
            "errors": [f"derive_semantics: contract failed its own schema — {detail}"],
            "observations": [f"derive_semantics: INVALID CONTRACT — {detail}"],
        }

    return {
        "semantics": contract,
        "contract_error": None,
        "observations": [f"derive_semantics: grain={contract.grain}"],
    }


def assert_semantics(state: RunState, config: RunnableConfig) -> dict[str, Any]:
    """GATE. Deterministic. Proves the declared grain on the actual extract."""
    import polars as pl

    deps = deps_from(config)
    contract = state.get("semantics")
    if contract is None:
        # Say WHY there is no contract. "None produced" tells the retry nothing
        # it can act on; the validator's own message names the offending field.
        detail = state.get("contract_error")
        return _reject([
            f"the contract you returned was rejected by its own schema — {detail}"
            if detail else "no semantics contract produced"
        ])

    lazy = pl.scan_parquet(deps.extract_path())
    available = set(lazy.collect_schema().names())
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

    # 3. The grain must hold. This is the check that catches a fan-out join,
    # and it is the load-bearing one — every other check here is a guard rail
    # around it. Collected, not lazy: `is_duplicated` is a DataFrame method,
    # and proving uniqueness has to see every row anyway.
    df = lazy.collect()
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
        # Stated as the bare fact. It used to end "(allowed - proven unique
        # below)", which is false in the one case the string is read closely:
        # riding along with a rejection, where nothing was proven and the retry
        # was being told that an actual problem had been permitted.
        drift.append(
            f"grain drifted: plan_extract declared {sorted(promised)}, "
            f"derive_semantics returned {sorted(contract.grain)}"
        )

    # 5. Volume sanity against the planner's own estimate. FATAL, not
    # retryable: the retry edge goes back to `derive_semantics`, which returns
    # a contract and cannot change how many rows `materialize` already wrote.
    # No contract it can produce satisfies this check, so a retry here is two
    # model calls guaranteed to end in the same abort, carrying a diagnosis
    # aimed at a node that was never the problem. What has to change is the
    # SELECT or the estimate, and only `plan_extract` or a human owns those.
    expected = state.get("expected_row_magnitude") or 0
    if expected > 0 and df.height > expected * FANOUT_FACTOR:
        return _reject(
            [f"extract has {df.height} rows against plan_extract's estimate of "
             f"~{expected} (>{FANOUT_FACTOR}x); likely join fan-out. No semantics "
             f"contract can change a row count, so this run stops here: re-plan "
             f"the SELECT, or correct the estimate if the extract really is "
             f"this big."] + drift,
            fatal=True,
        )

    if problems:
        return _reject(problems + drift)

    return {
        "last_gate": {"name": "assert_semantics", "passed": True},
        # Drift is allowed through, so it has to leave a durable trace and not
        # only a console line: `observations` is read by nothing and persisted
        # by nothing, which made "recorded, not rejected" untrue in the only
        # sense that matters. A run whose grain quietly moved off the plan was
        # indistinguishable a week later from one that never did.
        "warnings": [f"assert_semantics: {d} (allowed — the returned grain is "
                     f"proven unique over the extract)" for d in drift],
        "observations": [
            f"assert_semantics: grain {contract.grain} verified unique over {df.height} rows"
        ] + [f"assert_semantics: WARNING — {d}" for d in drift],
    }


def _reject(problems: list[str], *, fatal: bool = False) -> dict[str, Any]:
    """`problems` lands in `last_gate` as well as `errors`: the append-only log
    is the audit trail, `last_gate` is what the retry is actually shown."""
    return {
        "last_gate": {"name": "assert_semantics", "passed": False,
                      "problems": problems, "fatal": fatal},
        "errors": problems,
        # Not charged to the budget when fatal — no attempt was spent retrying,
        # and routing sends this straight to abort either way.
        **({} if fatal else {"retries": {"assert_semantics": 1}}),
        "observations": [
            f"assert_semantics: {'FATAL' if fatal else 'REJECTED'} — {'; '.join(problems)}"
        ],
    }
