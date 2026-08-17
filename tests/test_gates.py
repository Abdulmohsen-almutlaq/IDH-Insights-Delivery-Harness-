"""Tests for the deterministic gates.

These are the nodes the model cannot route around, so they are the ones worth
testing without a model, a database, or a container.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import polars as pl
import pytest

from aid.contracts import (
    ControlTotal,
    ExtractManifest,
    Finding,
    Materiality,
    Measure,
    ScriptRecord,
    SemanticsContract,
    Watch,
)
from aid.graph.nodes.analysis import check_invariants, parse_result_block
from aid.graph.nodes.extract import validate_sql
from aid.graph.nodes.semantics import assert_semantics
from aid.ports import Deps

WATCH = Watch(
    id="test_revenue",
    schedule="0 8 * * MON",
    question="Did revenue by region shift?",
    datasets=["orders", "regions"],
    dimensions=["region"],
    materiality=Materiality(min_relative_change=0.08, min_absolute_value=25000),
    control_totals=[ControlTotal(metric="total_revenue", column="revenue",
                                 agg="sum", tolerance=0.001, dataset="orders")],
)


def _config(run_dir: Path) -> dict:
    return {"configurable": {"deps": Deps(
        db=SimpleNamespace(), sandbox=SimpleNamespace(), llm=SimpleNamespace(), run_dir=run_dir,
    )}}


def _passed(result: dict) -> bool:
    return bool(result.get("last_gate", {}).get("passed"))


# --------------------------------------------------------------------------
# validate_sql
# --------------------------------------------------------------------------


def test_accepts_plain_select():
    state = {"watch": WATCH, "view_sql": "SELECT region_id, SUM(line_revenue) AS rev FROM orders GROUP BY 1"}
    assert _passed(validate_sql(state, {}))


def test_accepts_cte_without_treating_it_as_an_unknown_table():
    sql = """
    WITH weekly AS (SELECT region_id, line_revenue FROM orders)
    SELECT region_id, SUM(line_revenue) FROM weekly GROUP BY 1
    """
    assert _passed(validate_sql({"watch": WATCH, "view_sql": sql}, {}))


@pytest.mark.parametrize(
    "sql",
    [
        "DROP TABLE orders",
        "SELECT 1 FROM orders; DROP TABLE orders",
        "DELETE FROM orders WHERE 1=1",
        "INSERT INTO orders VALUES (1)",
        "UPDATE orders SET line_revenue = 0",
        "CREATE VIEW x AS SELECT * FROM orders",
        "GRANT ALL ON orders TO PUBLIC",
    ],
)
def test_rejects_anything_that_writes(sql):
    result = validate_sql({"watch": WATCH, "view_sql": sql}, {})
    assert not _passed(result)
    assert result["retries"] == {"validate_sql": 1}


def test_rejects_table_the_watch_did_not_declare():
    state = {"watch": WATCH, "view_sql": "SELECT * FROM salaries"}
    result = validate_sql(state, {})
    assert not _passed(result)
    assert "salaries" in result["errors"][0]


def test_rejects_empty_sql():
    assert not _passed(validate_sql({"watch": WATCH, "view_sql": ""}, {}))


# --------------------------------------------------------------------------
# assert_semantics — the fan-out catcher
# --------------------------------------------------------------------------


def _write_extract(tmp_path: Path, df: pl.DataFrame) -> Path:
    df.write_parquet(tmp_path / "extract.parquet")
    return tmp_path


def _semantics_state(tmp_path: Path, contract: SemanticsContract, grain: list[str], expected: int = 0):
    return {
        "watch": WATCH,
        "semantics": contract,
        "declared_grain": grain,
        "expected_row_magnitude": expected,
    }, _config(tmp_path)


def test_accepts_a_grain_that_actually_holds(tmp_path):
    _write_extract(tmp_path, pl.DataFrame({
        "region": ["EMEA", "AMER", "APAC"],
        "week": ["2026-01", "2026-01", "2026-01"],
        "revenue": [100.0, 200.0, 300.0],
    }))
    contract = SemanticsContract(
        grain=["region", "week"],
        measures={"revenue": Measure(unit="USD")},
        dimensions=["region", "week"],
    )
    state, config = _semantics_state(tmp_path, contract, ["region", "week"])
    assert _passed(assert_semantics(state, config))


def test_catches_join_fanout_as_a_duplicated_grain(tmp_path):
    # One region-week appearing twice: the join duplicated every measure with it.
    _write_extract(tmp_path, pl.DataFrame({
        "region": ["EMEA", "EMEA", "AMER"],
        "week": ["2026-01", "2026-01", "2026-01"],
        "revenue": [100.0, 100.0, 200.0],
    }))
    contract = SemanticsContract(
        grain=["region", "week"],
        measures={"revenue": Measure(unit="USD")},
    )
    state, config = _semantics_state(tmp_path, contract, ["region", "week"])
    result = assert_semantics(state, config)
    assert not _passed(result)
    assert "not unique" in result["errors"][0]


def test_rejects_contract_naming_a_column_that_does_not_exist(tmp_path):
    _write_extract(tmp_path, pl.DataFrame({"region": ["EMEA"], "revenue": [1.0]}))
    contract = SemanticsContract(grain=["region"], measures={"margin": Measure(unit="USD")})
    state, config = _semantics_state(tmp_path, contract, ["region"])
    result = assert_semantics(state, config)
    assert not _passed(result)
    assert "margin" in result["errors"][0]


def test_grain_drift_warns_but_does_not_reject(tmp_path):
    """`plan_extract` declares a grain blind; this node decides having seen the
    rows. Disagreement is the later node correcting the earlier one, so it is
    recorded and allowed through — uniqueness below is what actually guards."""
    _write_extract(tmp_path, pl.DataFrame({"region": ["EMEA", "AMER"], "revenue": [1.0, 2.0]}))
    contract = SemanticsContract(grain=["region"])
    # The planner promised order-level grain; the contract came back region-level.
    state, config = _semantics_state(tmp_path, contract, ["order_id"])
    result = assert_semantics(state, config)
    assert _passed(result)
    assert any("drifted" in o for o in result["observations"])


def test_grain_drift_does_not_excuse_a_grain_that_does_not_hold(tmp_path):
    """Drift being tolerated must not become a way past the fan-out check."""
    _write_extract(tmp_path, pl.DataFrame({
        "region": ["EMEA", "EMEA"], "revenue": [1.0, 2.0],
    }))
    contract = SemanticsContract(grain=["region"])
    state, config = _semantics_state(tmp_path, contract, ["order_id"])
    result = assert_semantics(state, config)
    assert not _passed(result)
    assert "not unique" in result["errors"][0]
    # The drift is still reported alongside, so the retry sees both.
    assert any("drifted" in e for e in result["errors"])


def test_contract_cannot_declare_a_column_both_summable_and_never_sum():
    with pytest.raises(ValueError, match="never_sum"):
        SemanticsContract(grain=["a"], measures={"x": Measure(unit="USD")}, never_sum=["x"])


# --------------------------------------------------------------------------
# invariants
# --------------------------------------------------------------------------


def _manifest(rows: int = 100) -> ExtractManifest:
    return ExtractManifest(
        run_id="r1", view_name="aid_scratch.v_r1", view_sql="SELECT 1",
        extract_path="x.parquet", sha256="abc", row_count=rows,
        created_at=datetime.now(timezone.utc),
    )


def _script(stdout: str, exit_code: int = 0) -> ScriptRecord:
    return ScriptRecord(script_id="script:001", purpose="t", code="", stdout=stdout,
                        stderr="", exit_code=exit_code)


def _state(**over):
    base = {"watch": WATCH, "manifest": _manifest(), "semantics": None,
            # Normally written by the profile node from the extract.
            "control_totals_expected": {"total_revenue": 1000.0}}
    base.update(over)
    return base


def test_result_block_is_parsed_from_stdout():
    assert parse_result_block('noise\nAID_RESULT: {"rows": 3}\nmore') == {"rows": 3}


def test_script_with_no_result_block_fails_loudly():
    results = check_invariants(_state(), _script("just some prose"))
    assert [r.name for r in results] == ["result_block"]
    assert not results[0].passed


def test_control_total_within_tolerance_passes():
    out = 'AID_RESULT: {"rows": 3, "totals": {"total_revenue": 1000.5}}'
    results = {r.name: r for r in check_invariants(_state(), _script(out))}
    assert results["control_total::total_revenue"].passed


def test_control_total_outside_tolerance_fails():
    # 2x — the classic double-count from a fanned-out join.
    out = 'AID_RESULT: {"rows": 3, "totals": {"total_revenue": 2000.0}}'
    results = {r.name: r for r in check_invariants(_state(), _script(out))}
    assert not results["control_total::total_revenue"].passed


def test_model_cannot_supply_its_own_expected_value():
    """The whole point of the redesign: expected comes from the harness. Even
    if the script reports a matching pair, only its `actual` is read."""
    out = 'AID_RESULT: {"rows": 3, "totals": {"total_revenue": {"expected": 2000.0, "actual": 2000.0}}}'
    results = {r.name: r for r in check_invariants(_state(), _script(out))}
    # harness expects 1000.0, so this is still a 2x miss
    assert not results["control_total::total_revenue"].passed


def test_control_total_the_harness_could_not_compute_fails_loudly():
    state = _state(control_totals_expected={})
    out = 'AID_RESULT: {"rows": 3, "totals": {"total_revenue": 1000.0}}'
    results = {r.name: r for r in check_invariants(state, _script(out))}
    assert not results["control_total::total_revenue"].passed
    assert "could not compute" in results["control_total::total_revenue"].detail


def test_result_larger_than_input_is_flagged_as_fanout():
    out = 'AID_RESULT: {"rows": 500, "totals": {"total_revenue": 1000.0}}'
    results = {r.name: r for r in check_invariants(_state(), _script(out))}
    assert not results["row_count_sanity"].passed


def test_profile_computes_control_totals_from_the_extract():
    """Deterministic, outside the model's control."""
    from aid.graph.nodes.analysis import _compute_control_totals

    df = pl.DataFrame({"region": ["EMEA", "AMER"], "revenue": [1000.0, 234.5]})
    assert _compute_control_totals(df, WATCH) == {"total_revenue": pytest.approx(1234.5)}


def test_control_total_naming_a_missing_column_yields_nothing_not_a_crash():
    from aid.graph.nodes.analysis import _compute_control_totals

    df = pl.DataFrame({"region": ["EMEA"], "margin": [1.0]})   # no `revenue`
    assert _compute_control_totals(df, WATCH) == {}


def test_nonzero_exit_short_circuits_to_an_execution_failure():
    results = check_invariants(_state(), _script("", exit_code=1))
    assert [r.name for r in results] == ["execution"]


# --------------------------------------------------------------------------
# fabrication guard + fingerprint
# --------------------------------------------------------------------------


def test_finding_rejects_malformed_evidence_ids():
    with pytest.raises(ValueError, match="malformed evidence"):
        Finding(claim="x", magnitude=0.1, direction="up", evidence_ids=["I computed it"],
                what_would_change_this="y", recommended_action="z")


def test_finding_requires_at_least_one_evidence_id():
    with pytest.raises(ValueError):
        Finding(claim="x", magnitude=0.1, direction="up", evidence_ids=[],
                what_would_change_this="y", recommended_action="z")


def test_fingerprint_ignores_magnitude_so_an_ongoing_shift_stays_one_finding():
    """EMEA up 23% on Monday and up 31% on Tuesday is the same finding.
    Include magnitude here and suppression never fires."""
    def make(mag):
        return Finding(claim=f"EMEA up {mag}", magnitude=mag, direction="up",
                       dimension_values={"region": "EMEA"}, evidence_ids=["script:001"],
                       what_would_change_this="y", recommended_action="z")

    assert make(0.234).fingerprint("w") == make(0.31).fingerprint("w")


def test_fingerprint_separates_different_dimensions():
    def make(region):
        return Finding(claim="c", magnitude=0.2, direction="up",
                       dimension_values={"region": region}, evidence_ids=["script:001"],
                       what_would_change_this="y", recommended_action="z")

    assert make("EMEA").fingerprint("w") != make("APAC").fingerprint("w")


def test_manifest_attested_ids_are_citable():
    """Regression: view names are schema-qualified, so attested ids contain a
    dot. If the evidence-id validator rejects them, every id this codebase
    generates fails its own guard."""
    from aid.contracts import ColumnStat

    m = _manifest()
    m.columns = [ColumnStat(name="revenue", dtype="Float64", null_count=0,
                            null_rate=0.0, n_unique=5)]
    ids = m.attested_ids()
    assert "manifest:aid_scratch.v_r1:row_count" in ids
    assert "manifest:aid_scratch.v_r1:revenue.null_rate" in ids

    # every attested id must survive Finding validation
    for attested in sorted(ids):
        Finding(claim="c", magnitude=0.2, direction="up", evidence_ids=[attested],
                what_would_change_this="y", recommended_action="z")


# --------------------------------------------------------------------------
# Per-measure materiality
#
# The absolute floor is denominated in the measure's own unit, so one number
# cannot gate a watch that reports both revenue in currency and a headcount.
# These tests pin the two ways that goes wrong: a floor that is never read, and
# a missing floor that degrades to no floor.
# --------------------------------------------------------------------------


def _finding(metric: str, magnitude: float, absolute: float) -> Finding:
    return Finding(claim="c", magnitude=magnitude, absolute_value=absolute, metric=metric,
                   direction="up", evidence_ids=["script:001"],
                   what_would_change_this="y", recommended_action="z")


def test_per_measure_floor_overrides_the_watch_level_default():
    from aid.contracts import MeasureFloor

    materiality = Materiality(
        min_relative_change=0.10, min_absolute_value=8000,
        per_measure={"customer_count": MeasureFloor(min_absolute_value=40)},
    )
    assert materiality.floor_for("customer_count") == (0.10, 40)
    # An unlisted measure keeps the watch-level pair, NOT zero. Falling back to
    # zero would strip the floor from exactly the measures nobody configured.
    assert materiality.floor_for("revenue") == (0.10, 8000)
    assert materiality.floor_for("") == (0.10, 8000)
    assert materiality.floor_for(None) == (0.10, 8000)


def test_clears_gate_uses_the_findings_own_measure():
    """A headcount move of 50 is material; 50 reais is not. One shared floor
    cannot express both, and this is the assertion that it no longer has to."""
    from aid.contracts import MeasureFloor
    from aid.graph.nodes.report import _clears_gate

    watch = WATCH.model_copy(update={"materiality": Materiality(
        min_relative_change=0.10, min_absolute_value=8000,
        per_measure={"customer_count": MeasureFloor(min_absolute_value=40)},
    )})
    state = {"watch": watch}

    assert _clears_gate(_finding("customer_count", 0.20, 50), state)
    assert not _clears_gate(_finding("revenue", 0.20, 50), state)
    assert _clears_gate(_finding("revenue", 0.20, 9000), state)
    # Below the relative floor is below the bar however large the absolute move.
    assert not _clears_gate(_finding("revenue", 0.01, 900000), state)


def test_every_per_measure_floor_is_named_in_the_prompt():
    """The regression this guards is a floor nothing can ever read.

    `_clears_gate` selects by `Finding.metric`, and the model only emits names
    it was shown. A per-measure floor absent from the rendered prompt is dead
    configuration that the admin UI nonetheless displays as handled — strictly
    worse than leaving the floor unset.
    """
    from aid.contracts import MeasureFloor
    from aid.graph.nodes.analysis import _render_measure_floors

    watch = WATCH.model_copy(update={"materiality": Materiality(
        min_relative_change=0.10, min_absolute_value=8000,
        per_measure={"customer_count": MeasureFloor(min_absolute_value=40),
                     "revenue": MeasureFloor(min_absolute_value=8000)},
    )})
    rendered = _render_measure_floors(watch)
    for metric in watch.materiality.per_measure:
        assert repr(metric) in rendered, f"{metric} has a floor the model is never told about"
    assert "40" in rendered and "8000" in rendered


def test_no_per_measure_floors_says_so_rather_than_rendering_nothing():
    assert "watch-level" in _render_measure_floors_for(WATCH)


def _render_measure_floors_for(watch):
    from aid.graph.nodes.analysis import _render_measure_floors

    return _render_measure_floors(watch)


def test_applying_one_floor_preserves_the_others():
    """Approving a floor for one measure must not un-gate the rest.

    The UI sends only what was approved in this sitting. A block rewrite that
    replaced `per_measure` wholesale would delete every override approved
    earlier, and the deletion is invisible: the watch still loads, still lints,
    and quietly falls back to a floor in another measure's unit.
    """
    import yaml

    from aid.materiality import apply_floors

    text = (
        "id: w\n"
        "materiality:\n"
        "  min_relative_change: 0.1\n"
        "  min_absolute_value: 100.0\n"
        "  per_measure:\n"
        "    revenue:\n"
        "      min_absolute_value: 8000.0\n"
        "    customer_count:\n"
        "      min_absolute_value: 40.0\n"
        "\n"
        "control_totals: []\n"
    )
    updated = apply_floors(text, {"customer_count": 55.0})
    per_measure = yaml.safe_load(updated)["materiality"]["per_measure"]

    assert per_measure["customer_count"]["min_absolute_value"] == 55.0
    assert per_measure["revenue"]["min_absolute_value"] == 8000.0, "an untouched floor was dropped"
    # The section that follows the block must survive intact.
    assert "control_totals: []" in updated


def test_every_scripted_fixture_names_a_real_watch():
    """`--scripted` is the only free path through the whole pipeline.

    Its mapping is keyed by watch id, so renaming a watch silently orphans the
    fixture: `scripted_llm_for` starts returning None for everything and the
    no-cost path disappears without any test noticing. That is exactly what
    happened when `olist_revenue` became `olist_revenue_by_state`.
    """
    from aid.cli import _watch_ids
    from aid.scripted_run import SCRIPTED_FOR_WATCH

    known = _watch_ids()
    if not known:
        # The drift this guards against is a RENAME: a watch still exists, under
        # a new id, and the fixture quietly stops matching. With no watches
        # declared at all the repo has been reset rather than drifted, and every
        # fixture is trivially orphaned — which says nothing about the mapping.
        pytest.skip("no watches declared — the orphan check has nothing to compare")

    orphans = sorted(set(SCRIPTED_FOR_WATCH) - set(known))
    assert not orphans, (
        f"scripted fixtures point at watches that do not exist: {orphans}. "
        f"Known watches: {sorted(known)}")
