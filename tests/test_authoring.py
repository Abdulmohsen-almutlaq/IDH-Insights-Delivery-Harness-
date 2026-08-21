"""Tests for the rule chain that gates every watch.

Deliberately narrow. The provers have their own tests and the CLI was verified
against live data; what needs a regression net here is the handful of rules
where "passes" and "silently does nothing" look identical from the outside.

No database and no model — every case is constructed so its right answer is
known by hand.
"""

from __future__ import annotations

from types import SimpleNamespace

from aid.authoring import AuthoringContext, DraftWatch, validate
from aid.authoring.render import render_watch_yaml, scalar
from aid.authoring.rules import unresolved_todos, validate_rendered
from aid.contracts import ControlTotal, Threshold

ADDITIVE = {"columns": {"price": {"additive": True}, "rate": {"additive": False}},
            "grain_keys": ["a", "b"], "never_sum": ["rate"]}


def _draft(**over) -> DraftWatch:
    payload = dict(
        id="revenue_by_region",
        schedule="0 8 * * MON",
        question="Did revenue by region shift materially last month?",
        datasets=["sales"],
        dimensions=["region"],
        required_columns=["region", "month", "revenue"],
        time_column="month",
        threshold=Threshold(min_percent_change=0.1, min_amount=5000),
        control_totals=[ControlTotal(metric="total", column="revenue", agg="sum",
                                     dataset="sales", source_column="price")],
    )
    payload.update(over)
    return DraftWatch(**payload)


def _ctx(**over) -> AuthoringContext:
    ctx = AuthoringContext(semantics={"sales": ADDITIVE})
    for key, value in over.items():
        setattr(ctx, key, value)
    return ctx


def _rules_firing(report) -> set[str]:
    return {d.rule for d in report.errors}


def _fake_profile(name: str):
    """A catalog table whose columns are unknown to the profiler.

    `column()` returning None is the real shape of "the catalog has this table
    but not this column", which is what these fan-out cases need — they must
    exercise the fan-out rule without the additivity rule crashing on a stub.
    """
    return SimpleNamespace(name=name, column=lambda _column: None)


# --------------------------------------------------------------------------
# the additivity gate — the one whose failure is invisible at runtime
# --------------------------------------------------------------------------


def test_a_clean_draft_passes():
    assert validate(_draft(), _ctx()).ok


def test_summing_a_never_sum_column_is_blocked():
    draft = _draft(control_totals=[ControlTotal(metric="t", column="revenue", agg="sum",
                                                dataset="sales", source_column="rate")])
    assert "additivity" in _rules_firing(validate(draft, _ctx()))


def test_an_undeclared_column_is_blocked_because_absence_is_not_permission():
    """The hole in the obvious version of this check. `bonus` is not in
    never_sum, so a rule that only consults never_sum waves it through — but
    nobody has ever asserted it is additive."""
    draft = _draft(control_totals=[ControlTotal(metric="t", column="revenue", agg="sum",
                                                dataset="sales", source_column="bonus")])
    assert "additivity" in _rules_firing(validate(draft, _ctx()))


def test_missing_provenance_warns_rather_than_blocking_or_passing_silently():
    """Without source_column the gate has no way to check. That must be visible:
    passing quietly is how a safety check stops working without anyone noticing."""
    draft = _draft(control_totals=[ControlTotal(metric="t", column="revenue", agg="sum")])
    report = validate(draft, _ctx())

    assert report.ok                                    # advisory, not blocking
    assert any(d.rule == "additivity" and "UNAUDITABLE" in d.message
               for d in report.warnings)


def test_a_non_sum_aggregation_is_not_subject_to_additivity():
    draft = _draft(control_totals=[ControlTotal(metric="t", column="revenue", agg="count",
                                                dataset="sales", source_column="rate")])
    assert "additivity" not in _rules_firing(validate(draft, _ctx()))


# --------------------------------------------------------------------------
# fan-out
# --------------------------------------------------------------------------


def test_two_proven_many_to_many_datasets_are_rejected():
    fanout = SimpleNamespace(left="items", right="payments", key="order_id",
                             fans_out=True, kind="MANY-TO-MANY",
                             explain=lambda: "PROVEN MANY-TO-MANY on order_id")
    catalog = SimpleNamespace(
        table=_fake_profile,
        fanout_pairs=lambda: [fanout],
    )
    ctx = _ctx(catalog=catalog,
               semantics={"items": ADDITIVE, "payments": ADDITIVE, "sales": ADDITIVE})
    draft = _draft(datasets=["items", "payments"])

    assert "fanout" in _rules_firing(validate(draft, ctx))


def test_a_fanout_pair_is_ignored_when_only_one_side_is_declared():
    fanout = SimpleNamespace(left="items", right="payments", key="order_id",
                             fans_out=True, kind="MANY-TO-MANY", explain=lambda: "x")
    catalog = SimpleNamespace(table=_fake_profile, fanout_pairs=lambda: [fanout])
    ctx = _ctx(catalog=catalog, semantics={"items": ADDITIVE})

    assert "fanout" not in _rules_firing(validate(_draft(datasets=["items"]), ctx))


def test_no_catalog_warns_instead_of_claiming_the_join_is_safe():
    ctx = _ctx(semantics={"a": ADDITIVE, "b": ADDITIVE})
    report = validate(_draft(datasets=["a", "b"]), ctx)
    assert any(d.rule == "fanout" and "NOT checked" in d.message for d in report.warnings)


# --------------------------------------------------------------------------
# the contract between the watch and the extract
# --------------------------------------------------------------------------


def test_a_dimension_absent_from_required_columns_is_rejected():
    draft = _draft(dimensions=["region", "channel"])
    assert "required_columns" in _rules_firing(validate(draft, _ctx()))


def test_a_control_total_column_outside_required_columns_is_rejected():
    """Enforced here even though `Watch`'s own validator covers the same ground:
    that one early-returns when required_columns is empty."""
    draft = _draft(control_totals=[ControlTotal(metric="t", column="not_extracted",
                                                agg="sum", dataset="sales",
                                                source_column="price")])
    assert "control_totals_required" in _rules_firing(validate(draft, _ctx()))


def test_an_id_that_disagrees_with_its_filename_is_rejected():
    report = validate(_draft(), _ctx(source_stem="something_else"))
    assert "id_matches_filename" in _rules_firing(report)


def test_a_table_the_model_was_never_shown_is_rejected():
    ctx = _ctx(candidate_tables={"other"})
    assert "datasets_offered" in _rules_firing(validate(_draft(), ctx))


def test_an_undocumented_dataset_cannot_be_watched():
    assert "datasets_documented" in _rules_firing(validate(_draft(datasets=["mystery"]), _ctx()))


# --------------------------------------------------------------------------
# threshold
# --------------------------------------------------------------------------


def test_a_zero_absolute_threshold_is_rejected():
    """`min_amount` defaults to 0.0, which is not a threshold — a 40% move
    on a base of three clears a relative-only gate forever."""
    draft = _draft(threshold=Threshold(min_percent_change=0.1))
    assert "threshold" in _rules_firing(validate(draft, _ctx()))


def test_a_percent_scale_number_is_rejected_as_a_fraction_mistake():
    """min_percent_change is a fraction — 0.08 means 8%. Writing 8 (or 20, or
    100) reads as a plausible percentage to a human or a model but produces a
    threshold requiring an 800%/2000%/10000% move, which is silently dead
    rather than obviously wrong. This is the mistake three real drafted
    watches made before this rule existed to catch it."""
    draft = _draft(threshold=Threshold(min_percent_change=20.0, min_amount=5000))
    report = validate(draft, _ctx())
    assert "threshold" in _rules_firing(report)
    assert any("fraction, not a percentage" in d.message for d in report.diagnostics)


# --------------------------------------------------------------------------
# refusal
# --------------------------------------------------------------------------


def test_a_refusal_reports_only_the_reason():
    report = validate(DraftWatch(unsupported="the data ends in 2018"), _ctx())
    assert not report.ok
    assert _rules_firing(report) == {"unsupported"}


# --------------------------------------------------------------------------
# rendering — structure from a template means quoting is our problem
# --------------------------------------------------------------------------


def test_a_question_containing_yaml_punctuation_round_trips():
    nasty = ("Did revenue drop: by more than 10%, per the \"north\" region's "
             "Q3 target - yes or no?")
    text = render_watch_yaml(_draft(question=nasty), source_question=nasty)
    assert validate_rendered(text, _ctx()).ok


def test_a_long_scalar_is_never_line_wrapped():
    """safe_dump wraps at 80 columns by default; a wrapped continuation line
    lands at the wrong indent and the file stops parsing."""
    assert "\n" not in scalar("x" * 400)


def test_the_marker_explanation_does_not_count_itself():
    """The header describing the review convention must not contain the literal
    marker, or a draft can never become promotable."""
    text = render_watch_yaml(_draft())
    todos = unresolved_todos(text)
    assert all("blocks promotion" not in line for line in todos)


def test_a_generated_draft_still_needs_a_human_before_promotion():
    assert unresolved_todos(render_watch_yaml(_draft()))
