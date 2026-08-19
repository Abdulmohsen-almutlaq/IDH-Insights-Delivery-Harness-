"""Canned model responses — a DEMO FIXTURE, not part of the engine.

Every string here was written by a human and is specific to one dataset
(Olist). Running with these proves the harness works — graph wiring, both
gates, the sandbox, the invariants, the brief — and proves nothing whatsoever
about how a model behaves.

Kept in one file, and keyed by watch id, so it is obvious what is real, what is
scripted, and which watch a fixture actually applies to. `--scripted` refuses a
watch with no fixture rather than replaying another dataset's SQL against it.
"""

from __future__ import annotations

from aid.graph.nodes.analysis import RESULT_MARKER
from aid.llm import ScriptedLlm

# What plan_extract would return: two many-to-one hops, so the grain stays at
# state-month and SUM(price) is valid. Deliberately does not touch payments.
EXTRACT_PLAN = {
    "view_sql": """
SELECT c.customer_state                                AS customer_state,
       date_trunc('month', o.order_purchase_timestamp) AS month,
       SUM(oi.price)                                   AS revenue,
       COUNT(DISTINCT o.order_id)                      AS orders
FROM olist_order_items oi
JOIN olist_orders    o ON o.order_id    = oi.order_id
JOIN olist_customers c ON c.customer_id = o.customer_id
WHERE o.order_status IN ('delivered', 'shipped')
  AND o.order_purchase_timestamp >= TIMESTAMP '2017-01-01'
  AND o.order_purchase_timestamp <  TIMESTAMP '2018-09-01'
GROUP BY 1, 2
""".strip(),
    "declared_grain": ["customer_state", "month"],
    "expected_row_magnitude": 1000,
    "rationale": (
        "order_items carries price at item grain. Both joins are many-to-one "
        "(items->orders, orders->customers), so the grain is unchanged and "
        "SUM(price) is valid. order_payments is deliberately excluded: it is a "
        "second one-to-many from orders and joining it would fan out revenue. "
        "Aggregating to state-month in SQL keeps the extract small."
    ),
}

SEMANTICS = {
    "grain": ["customer_state", "month"],
    "measures": {
        "revenue": {"unit": "BRL", "additive": True,
                    "description": "SUM of item price for delivered/shipped orders"},
        "orders": {"unit": "count", "additive": True,
                   "description": "distinct orders contributing to this row"},
    },
    "dimensions": ["customer_state", "month"],
    "never_sum": [],
    "time_column": "month",
    "derived_from": ["olist_order_items", "olist_orders", "olist_customers"],
    "notes": "Aggregated at source; one row is one state-month.",
}

SHAPE_SCRIPT = f"""
import json, polars as pl
df = pl.read_parquet('/data/extract.parquet')

print('rows', df.height, 'states', df['customer_state'].n_unique())
print('months', df['month'].n_unique(), df['month'].min(), '->', df['month'].max())

per_month = df.group_by('month').agg(pl.col('revenue').sum()).sort('month')
print('first 2 months:', per_month.head(2).to_dicts())
print('last 2 months:', per_month.tail(2).to_dicts())

share = df.group_by('customer_state').agg(pl.col('revenue').sum().alias('r')).sort('r', descending=True)
total = float(share['r'].sum())
print('top 3 concentration:', [(d['customer_state'], round(d['r']/total*100, 1)) for d in share.head(3).to_dicts()])

print(json.dumps({{
    'rows': df.height,
    'totals': {{'total_revenue': float(df['revenue'].sum())}},
    'date_min': str(df['month'].min()),
    'date_max': str(df['month'].max()),
    'duplicate_keys': int(df.select(['customer_state','month']).is_duplicated().sum()),
}}, default=str).join(['{RESULT_MARKER} ', '']))
"""

HYPOTHESIS_SCRIPT = f"""
import json, polars as pl
df = pl.read_parquet('/data/extract.parquet')

months = sorted(df['month'].unique().to_list())
latest, baseline = months[-1], months[-7:-1]

cur = (df.filter(pl.col('month') == latest)
         .group_by('customer_state').agg(pl.col('revenue').sum().alias('cur')))
base = (df.filter(pl.col('month').is_in(baseline))
          .group_by('customer_state')
          .agg((pl.col('revenue').sum() / len(baseline)).alias('avg')))

cmp = (cur.join(base, on='customer_state', how='inner')
          .with_columns(((pl.col('cur') - pl.col('avg')) / pl.col('avg')).alias('rel'),
                        (pl.col('cur') - pl.col('avg')).alias('abs'))
          .sort('rel', descending=True))

print('latest month:', latest, '| baseline months:', len(baseline))
for d in cmp.head(4).to_dicts():
    print(f"  {{d['customer_state']}}  {{d['rel']*100:+.1f}}%  abs {{d['abs']:+,.0f}} BRL")
for d in cmp.tail(2).to_dicts():
    print(f"  {{d['customer_state']}}  {{d['rel']*100:+.1f}}%  abs {{d['abs']:+,.0f}} BRL")

# Largest mover that clears BOTH floors, so the emitted finding carries numbers
# this script actually computed.
material = cmp.filter((pl.col('rel').abs() >= 0.10) & (pl.col('abs').abs() >= 5000))
top = material.sort(pl.col('rel').abs(), descending=True).head(1).to_dicts()
print('AID_TOP: ' + json.dumps(top[0] if top else {{}}, default=str))

print(json.dumps({{
    'rows': cmp.height,
    'totals': {{'total_revenue': float(df['revenue'].sum())}},
    'date_min': str(df['month'].min()),
    'date_max': str(df['month'].max()),
    'duplicate_keys': int(cmp.select('customer_state').is_duplicated().sum()),
}}, default=str).join(['{RESULT_MARKER} ', '']))
"""

def _finding_from(result: dict) -> dict:
    """Build the emit_finding arguments from what the script actually printed.

    Nothing here is invented: the state, magnitude and absolute size are parsed
    out of the AID_TOP line, and the evidence id is the script that produced
    them. If no state cleared both floors, the arguments name that explicitly
    and emit_finding's own validation rejects the call.
    """
    import json as _json
    import re as _re

    stdout = (result or {}).get("summary", "")
    match = _re.search(r"^AID_TOP:\s*(\{.*\})\s*$", stdout, _re.MULTILINE)
    top = _json.loads(match.group(1)) if match else {}
    if not top:
        return {"claim": "no state cleared the materiality floor",
                "magnitude": 0.0, "absolute_value": 0.0, "direction": "flat",
                "dimension_values": {}, "evidence_ids": [],
                "what_would_change_this": "", "recommended_action": ""}

    state, rel, abs_ = top["customer_state"], float(top["rel"]), float(top["abs"])
    direction = "up" if rel > 0 else "down"
    return {
        "claim": (f"{state} revenue in the latest complete month is {rel * 100:+.1f}% "
                  f"against its prior 6-month average"),
        "magnitude": rel,
        "absolute_value": abs_,
        "direction": direction,
        "dimension_values": {"customer_state": state},
        "evidence_ids": [(result or {}).get("script_id", "script:002")],
        "what_would_change_this": (
            "The latest month may still be filling in — if late-arriving orders close the gap "
            "to under 10%, this stops being material. Re-check once the month is complete."),
        "recommended_action": (
            f"Ask the {state} commercial owner whether a known campaign, stockout or logistics "
            f"change explains the move before treating it as a trend."),
    }


_olist_scripted_llm = ScriptedLlm(
    # `Judgement` is empty on purpose: the fixture emits one finding, and a
    # reviewer that discarded it would leave the demo with an empty brief and
    # nothing to look at. Discarding nothing is also the honest scripted
    # answer — no human wrote a reason to throw this finding out.
    responses={"ExtractPlan": EXTRACT_PLAN, "SemanticsContract": SEMANTICS,
               "Judgement": {"discarded": [], "ranking": [0]}},
    loop_scripts={
        "shape": [
            {"tool": "run_cell",
             "input": {"code": SHAPE_SCRIPT,
                       "purpose": "coverage, concentration and period completeness"}},
            {"text": ("27 states over 20 months. Revenue is heavily concentrated — SP alone is "
                      "roughly 38% of the total, so a swing there moves the national figure on "
                      "its own. The first and last months in the window are thin relative to the "
                      "middle, so period-over-period comparisons should use complete months only. "
                      "No duplicate state-month keys, so the declared grain holds.")},
        ],
        # Stage 2. Short by design — the fixture's extract has two measures so
        # the stage is not skipped, and a demo that silently skipped it would
        # be showing a pipeline it does not have.
        "relational": [
            {"text": ("Revenue and orders move together almost exactly (Spearman 0.97), "
                      "so they are near-duplicates at this grain and reporting both as "
                      "separate findings would double-count one movement. The "
                      "relationship holds inside every state large enough to test, so it "
                      "is not a segment-mix artifact.")},
        ],
        "emit_finding": [
            {"tool": "run_cell",
             "input": {"code": HYPOTHESIS_SCRIPT,
                       "purpose": "latest complete month vs prior 6-month average, per state"}},
            {"tool": "emit_finding", "input_from": _finding_from},
            {"text": ("Reported the largest mover that clears both the relative and absolute "
                      "materiality floors.")},
        ],
    },
)


# Watch id -> fixture. A fixture replays one dataset's SQL, so it is only valid
# for the watch it was written against.
#
# The key tracked the watch's file name and went stale when `olist_revenue` was
# renamed to `olist_revenue_by_state` — leaving `--scripted` with no fixture for
# any watch at all, which is a quiet way to lose the only free path through the
# whole pipeline. The SQL below still aliases to exactly this watch's
# `required_columns` (customer_state, month, revenue), so the fixture was never
# wrong, only unreachable.
SCRIPTED_FOR_WATCH = {
    "olist_revenue_by_state": _olist_scripted_llm,
}


def scripted_llm_for(watch_id: str):
    """The fixture for this watch, or None if there is no fixture for it."""
    return SCRIPTED_FOR_WATCH.get(watch_id)
