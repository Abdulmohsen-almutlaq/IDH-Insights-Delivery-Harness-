"""Two guards added after the first real DeepSeek run exposed them.

1. The extract's column names are a contract the watch owns. The model named a
   column `total_revenue` where the watch said `revenue`; every control total
   then failed to compute, and the failure read like a data problem.

2. The brief shipped five findings anyway, with the control total never once
   reconciled. The guard had become a footnote in the footer.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from aid.contracts import ControlTotal, Finding, InvariantResult, Materiality, Watch
from aid.graph.nodes.extract import validate_sql
from aid.graph.nodes.report import brief, unreconciled_control_totals
from aid.ports import Deps


def _watch(**over) -> Watch:
    base = dict(
        id="w", schedule="0 8 * * MON", question="did revenue move?",
        datasets=["olist_orders", "olist_order_items", "olist_customers"],
        dimensions=["customer_state"],
        required_columns=["customer_state", "month", "revenue"],
        materiality=Materiality(min_relative_change=0.10, min_absolute_value=5000),
        control_totals=[ControlTotal(metric="total_revenue", column="revenue", agg="sum")],
    )
    base.update(over)
    return Watch(**base)


def _passed(result: dict) -> bool:
    return bool(result.get("last_gate", {}).get("passed"))


def _finding(mag: float = -0.153, abs_: float = 16879.0) -> Finding:
    return Finding(
        claim="RJ revenue fell", magnitude=mag, absolute_value=abs_, direction="down",
        dimension_values={"customer_state": "RJ"}, evidence_ids=["script:008"],
        what_would_change_this="a rebound in September", recommended_action="ask the RJ owner",
    )


# --------------------------------------------------------------------------
# 1. the output contract
# --------------------------------------------------------------------------

GOOD_SQL = """
SELECT c.customer_state AS customer_state,
       date_trunc('month', o.order_purchase_timestamp) AS month,
       SUM(oi.price) AS revenue
FROM olist_order_items oi
JOIN olist_orders o ON o.order_id = oi.order_id
JOIN olist_customers c ON c.customer_id = o.customer_id
GROUP BY 1, 2
"""

# What DeepSeek actually produced: `total_revenue`, not `revenue`.
REAL_FAILURE_SQL = GOOD_SQL.replace("AS revenue", "AS total_revenue")


def test_accepts_sql_that_honours_the_output_contract():
    assert _passed(validate_sql({"watch": _watch(), "view_sql": GOOD_SQL}, {}))


def test_rejects_the_column_name_mismatch_that_broke_the_first_real_run():
    result = validate_sql({"watch": _watch(), "view_sql": REAL_FAILURE_SQL}, {})
    assert not _passed(result)
    problem = result["errors"][0]
    assert "revenue" in problem and "total_revenue" in problem
    # The message must tell the model what to do, not just that it failed.
    assert "alias" in problem.lower()


def test_rejects_select_star_because_it_declares_no_names():
    result = validate_sql({"watch": _watch(), "view_sql": "SELECT * FROM olist_orders"}, {})
    assert not _passed(result)
    assert "SELECT *" in result["errors"][0]


def test_extra_columns_beyond_the_contract_are_fine():
    sql = GOOD_SQL.replace("SUM(oi.price) AS revenue",
                           "SUM(oi.price) AS revenue, COUNT(*) AS orders")
    assert _passed(validate_sql({"watch": _watch(), "view_sql": sql}, {}))


def test_a_watch_with_no_required_columns_skips_the_check():
    watch = _watch(required_columns=[])
    assert _passed(validate_sql({"watch": watch, "view_sql": REAL_FAILURE_SQL}, {}))


def test_watch_reconciling_against_a_column_it_never_requires_is_rejected_at_load():
    """Self-inconsistent config, caught when the YAML loads rather than as an
    uncomputable control total three nodes later."""
    with pytest.raises(ValueError, match="required_columns"):
        _watch(control_totals=[ControlTotal(metric="t", column="margin", agg="sum")])


# --------------------------------------------------------------------------
# 2. unverified findings must not ship
# --------------------------------------------------------------------------


def test_control_total_that_never_passed_is_reported_as_unreconciled():
    state = {"watch": _watch(), "invariants": [
        InvariantResult(name="control_total::total_revenue", passed=False,
                        detail="harness could not compute"),
    ]}
    assert unreconciled_control_totals(state) == ["total_revenue"]


def test_one_passing_result_is_enough_to_count_as_reconciled():
    """Earlier scripts may legitimately fail while the model iterates."""
    state = {"watch": _watch(), "invariants": [
        InvariantResult(name="control_total::total_revenue", passed=False, detail="first try"),
        InvariantResult(name="control_total::total_revenue", passed=True, detail="drift 0.00000"),
    ]}
    assert unreconciled_control_totals(state) == []


def test_a_watch_without_control_totals_has_nothing_to_reconcile():
    assert unreconciled_control_totals({"watch": _watch(control_totals=[]), "invariants": []}) == []


def _brief_state(invariants, findings, run_dir):
    return {
        "run_id": "r1", "watch": _watch(), "findings": findings,
        "invariants": invariants, "scripts": [], "manifest": None,
    }, {"configurable": {"deps": Deps(db=SimpleNamespace(), sandbox=SimpleNamespace(),
                                      llm=SimpleNamespace(), run_dir=run_dir)}}


def test_findings_are_withheld_when_the_control_total_never_reconciled(tmp_path):
    """The regression: five findings shipped on a run where nothing verified them."""
    state, config = _brief_state(
        [InvariantResult(name="control_total::total_revenue", passed=False,
                         detail="harness could not compute 'total_revenue' (sum of 'revenue')")],
        [_finding()], tmp_path)

    out = brief(state, config)

    assert out["aborted_reason"] and "never reconciled" in out["aborted_reason"]
    assert "findings withheld" in out["brief"]
    assert "harness could not compute" in out["brief"]
    # The finding is still visible for inspection, but not presented as a result.
    assert "RJ" in out["brief"]
    assert "Recommended action" not in out["brief"]


def test_findings_are_delivered_once_the_control_total_reconciles(tmp_path):
    state, config = _brief_state(
        [InvariantResult(name="control_total::total_revenue", passed=True, detail="drift 0.0")],
        [_finding()], tmp_path)

    out = brief(state, config)

    assert not out.get("aborted_reason")
    assert "Recommended action" in out["brief"]
    assert "withheld" not in out["brief"].lower()


def test_nothing_notable_is_unaffected_by_the_verification_gate(tmp_path):
    """No findings means nothing to withhold — a quiet run stays quiet rather
    than becoming a scary 'withheld' brief."""
    state, config = _brief_state(
        [InvariantResult(name="control_total::total_revenue", passed=False, detail="x")],
        [], tmp_path)

    out = brief(state, config)
    assert not out.get("aborted_reason")
    assert "Nothing notable" in out["brief"]
