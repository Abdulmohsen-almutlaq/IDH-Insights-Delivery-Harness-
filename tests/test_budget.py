"""Convergence guards.

The first real run reached a conclusion at script 006 and then spent turns
007, 008, ... re-verifying it. The model had no idea a budget existed, and a
run that times out mid-verification rendered as "Nothing notable" — an
inconclusive run wearing an all-clear's clothes.
"""

from __future__ import annotations

from types import SimpleNamespace

from aid.contracts import ControlTotal, InvariantResult, Materiality, ScriptRecord, Watch
from aid.graph.nodes.analysis import _AnalysisSession, _hit_budget
from aid.graph.nodes.report import brief
from aid.ports import Deps

WATCH = Watch(
    id="w", schedule="0 8 * * MON", question="did revenue move?",
    datasets=["orders"], dimensions=["region"], required_columns=["region", "revenue"],
    materiality=Materiality(min_relative_change=0.10, min_absolute_value=5000),
    control_totals=[ControlTotal(metric="total_revenue", column="revenue", agg="sum")],
)


def _session(turns: int, max_iterations: int = 15, must_emit: bool = True) -> _AnalysisSession:
    s = _AnalysisSession({}, SimpleNamespace(), start_index=0,
                         max_iterations=max_iterations, must_emit=must_emit)
    s.turns = turns
    return s


# --------------------------------------------------------------------------
# budget pressure reaches the model
# --------------------------------------------------------------------------


def test_no_pressure_early_in_the_budget():
    assert _session(turns=3)._budget_note() == []


def test_soft_nudge_at_four_left():
    note = " ".join(_session(turns=11)._budget_note())
    assert "4 iteration" in note and "concluding" in note


def test_hard_stop_at_two_left_tells_it_to_emit():
    note = " ".join(_session(turns=13)._budget_note())
    assert "emit_finding" in note
    assert "Do not run another verification script" in note


def test_the_shape_agent_is_told_to_summarise_not_emit():
    note = " ".join(_session(turns=4, max_iterations=5, must_emit=False)._budget_note())
    assert "summary" in note and "emit_finding" not in note


def test_exhausted_budget_is_announced():
    assert "EXHAUSTED" in " ".join(_session(turns=15)._budget_note())


def test_a_session_without_a_declared_budget_stays_silent():
    assert _session(turns=99, max_iterations=0)._budget_note() == []


# --------------------------------------------------------------------------
# truncation is detected, not swallowed
# --------------------------------------------------------------------------


def test_hit_budget_reads_the_marker_the_client_appends():
    assert _hit_budget([{"tool": "run_analysis"}, {"budget_exhausted": True}])
    assert not _hit_budget([{"tool": "run_analysis"}, {"text": "done"}])


def _script(index: int) -> ScriptRecord:
    """A real record, because `brief` reads more than the list's length — it
    also decides which scripts' figures are citable."""
    return ScriptRecord(script_id=f"script:{index:03d}", purpose="", code="",
                        stdout="", stderr="", exit_code=0)


def _brief_state(run_dir, **over):
    state = {
        "run_id": "r1", "watch": WATCH, "findings": [],
        "scripts": [_script(i) for i in (1, 2, 3)],
        "invariants": [InvariantResult(name="control_total::total_revenue",
                                       passed=True, detail="drift 0.0")],
        "manifest": None, "budget_exhausted": False,
    }
    state.update(over)
    return state, {"configurable": {"deps": Deps(
        db=SimpleNamespace(), sandbox=SimpleNamespace(),
        llm=SimpleNamespace(), run_dir=run_dir)}}


def test_running_out_of_turns_does_not_render_as_nothing_notable(tmp_path):
    """The regression: an unanswered question must not read as an all-clear."""
    state, config = _brief_state(tmp_path, budget_exhausted=True)
    text = brief(state, config)["brief"]

    assert "Inconclusive" in text
    assert "ran out of iterations" in text
    assert "NOT the same as nothing notable" in text
    assert "Nothing notable." not in text


def test_a_genuinely_quiet_run_still_says_nothing_notable(tmp_path):
    state, config = _brief_state(tmp_path, budget_exhausted=False)
    text = brief(state, config)["brief"]

    assert "Nothing notable" in text
    assert "Inconclusive" not in text
