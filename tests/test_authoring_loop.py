"""The suggestion-seeded authoring loop: probe, ground, verify.

The point of the loop is that a threshold stops being a guess, so the
tests that matter are the ones proving the gate can tell a grounded threshold from
an ungrounded one — and that it refuses to certify anything when the
measurement is too thin to support a number.
"""

from __future__ import annotations

import os

import pytest

from aid.authoring.loop import (
    ThresholdProposal,
    LoopOutcome,
    author_from_suggestion,
    provenance_for,
    verify_thresholds,
)
from aid.authoring.models import AuthoringContext, DraftWatch, LintReport
from aid.authoring.probe import (
    MIN_OBSERVATIONS,
    MeasureProbe,
    Percentiles,
    _percentiles,
    _relative_changes,
)
from aid.authoring.suggest import Suggestion


def _probe(*, absolute: list[float] | None = None,
           volatility: list[float] | None = None,
           observations: int = 100) -> MeasureProbe:
    probe = MeasureProbe(table="sales", measure="revenue", time_column="ordered_at",
                         dimension="region", period="week")
    probe.observations = observations
    probe.groups, probe.periods = 5, 20
    probe.absolute = _percentiles(absolute if absolute is not None
                                  else [float(n) for n in range(100, 1100, 10)])
    probe.relative_change = _percentiles(volatility if volatility is not None
                                         else [i / 100 for i in range(1, 41)])
    return probe


def _suggestion(**kw) -> Suggestion:
    base = dict(
        id="breakdown__sales__revenue__sales.region__short", intent="breakdown",
        horizon="short", title="Revenue by region — short term",
        question="Did revenue by region shift materially versus the prior 4 weeks?",
        tables=["sales"], measure="revenue", time_column="ordered_at",
        dimension="region", measure_table="sales", time_table="sales",
        dimension_table="sales",
    )
    return Suggestion(**{**base, **kw})


# --------------------------------------------------------------------------
# percentile arithmetic — checked without a database
# --------------------------------------------------------------------------


def test_percentiles_interpolate_between_observations():
    p = _percentiles([0.0, 10.0])
    assert p is not None
    assert p.p50 == 5.0 and p.minimum == 0.0 and p.maximum == 10.0


def test_percentiles_of_one_observation_are_that_observation():
    p = _percentiles([7.0])
    assert p is not None and p.p10 == p.p90 == 7.0


def test_percentiles_of_nothing_are_none_not_zero():
    assert _percentiles([]) is None


def test_relative_changes_never_cross_a_group_boundary():
    """Chaining across groups would record the gap between two unrelated series
    as volatility, and every threshold derived from it would be too high."""
    rows = [("EMEA", 1, 100.0), ("EMEA", 2, 110.0), ("APAC", 1, 5.0), ("APAC", 2, 6.0)]
    changes = sorted(_relative_changes(rows))
    assert changes == pytest.approx([0.1, 0.2])


def test_a_zero_prior_period_is_skipped_not_counted_as_infinite():
    rows = [("EMEA", 1, 0.0), ("EMEA", 2, 50.0), ("EMEA", 3, 60.0)]
    assert _relative_changes(rows) == pytest.approx([0.2])


def test_bracket_names_where_a_threshold_falls():
    p = _percentiles([float(n) for n in range(0, 101)])
    assert p is not None
    assert p.bracket(-1.0) == "below every observation"
    assert p.bracket(1000.0) == "above every observation"
    assert "p50" in p.bracket(50.0)


# --------------------------------------------------------------------------
# verify_thresholds — the gate
# --------------------------------------------------------------------------


# A spread of ordinary moves centred near 20%. Not a flat list: identical moves
# are the degenerate case the probe refuses outright, which would test the wrong
# branch of the gate.
NOISY = [0.10, 0.14, 0.17, 0.19, 0.20, 0.21, 0.23, 0.26, 0.31, 0.44]


def test_a_threshold_below_the_median_move_is_rejected():
    """The failure this gate exists for: 5% looks reasonable until you know the
    data moves 20% every week by itself."""
    probe = _probe(volatility=NOISY)
    problems = verify_thresholds(
        ThresholdProposal(min_percent_change=0.05, min_amount=100.0), probe)
    assert any("median observed" in p for p in problems)


def test_a_threshold_above_every_observed_move_is_rejected():
    probe = _probe(volatility=[i / 100 for i in range(1, 41)])
    problems = verify_thresholds(
        ThresholdProposal(min_percent_change=1.5, min_amount=100.0), probe)
    assert any("cannot fire" in p for p in problems)


def test_a_threshold_at_the_p75_is_accepted():
    probe = _probe(volatility=[i / 100 for i in range(1, 41)])
    assert probe.relative_change is not None
    proposal = ThresholdProposal(min_percent_change=probe.relative_change.p75,
                             min_amount=probe.absolute.p25)
    assert verify_thresholds(proposal, probe) == []


def test_a_percentage_mistaken_for_a_fraction_is_caught():
    """`8` instead of `0.08` is the likeliest single mistake in this field."""
    problems = verify_thresholds(
        ThresholdProposal(min_percent_change=8.0, min_amount=1.0), _probe())
    assert any("fraction, not a percentage" in p for p in problems)


def test_an_absolute_threshold_above_the_p90_is_rejected():
    probe = _probe(absolute=[float(n) for n in range(100, 1100, 10)])
    assert probe.absolute is not None
    problems = verify_thresholds(
        ThresholdProposal(min_percent_change=0.5, min_amount=probe.absolute.maximum),
        probe)
    assert any("silences all but the largest group" in p for p in problems)


def test_an_absolute_threshold_of_zero_is_rejected():
    """`Threshold` exists because a 40% swing on a negligible base fires
    forever. A gate that permits 0 permits exactly that."""
    probe = _probe(absolute=[float(n) for n in range(100, 1100, 10)])
    problems = verify_thresholds(
        ThresholdProposal(min_percent_change=0.5, min_amount=0.0), probe)
    assert any("no group is ever excluded" in p for p in problems)


def test_a_thin_probe_cannot_ground_anything():
    """Percentiles over six rows are real numbers and worthless evidence, and
    nothing in the result distinguishes them from good ones."""
    probe = _probe(observations=MIN_OBSERVATIONS - 1)
    assert not probe.usable
    problems = verify_thresholds(
        ThresholdProposal(min_percent_change=0.3, min_amount=1.0), probe)
    assert any("did not measure enough" in p for p in problems)


# --------------------------------------------------------------------------
# the loop
# --------------------------------------------------------------------------


class _FakeLlm:
    """Returns a scripted draft, then scripted thresholds."""

    def __init__(self, drafts: list[DraftWatch], thresholds: list[ThresholdProposal]):
        self.drafts, self.thresholds = list(drafts), list(thresholds)
        self.calls: list[str] = []

    def structured(self, system: str, user: str, schema):
        self.calls.append(schema.__name__)
        if schema is ThresholdProposal:
            return self.thresholds.pop(0)
        return self.drafts.pop(0)


def _draft() -> DraftWatch:
    return DraftWatch(id="revenue_by_region", question="q", datasets=["sales"],
                      dimensions=["region"], time_column="ordered_at",
                      required_columns=["region", "ordered_at", "revenue"])


@pytest.fixture
def ctx(monkeypatch):
    context = AuthoringContext()
    monkeypatch.setattr("aid.authoring.loop.validate",
                        lambda draft, _ctx: LintReport(watch_id=draft.id))
    return context


def test_the_button_owns_the_schedule_not_the_model(ctx):
    """Two horizons that produced the same cadence would be one button."""
    drafted = _draft()
    drafted.schedule = "0 3 * * FRI"          # the model's own idea
    llm = _FakeLlm([drafted], [])
    outcome = author_from_suggestion(_suggestion(horizon="long"), ctx, llm, conn=None)
    assert outcome.draft is not None
    assert outcome.draft.schedule == "0 8 1 * *"


def test_no_database_leaves_the_thresholds_for_review_rather_than_failing(ctx):
    """Authoring must still work against an unreachable database."""
    outcome = author_from_suggestion(_suggestion(), ctx, _FakeLlm([_draft()], []), conn=None)
    assert outcome.ok and not outcome.grounded
    assert outcome.stopped_at == "probe_data"
    assert any("no database connection" in p for p in outcome.threshold_problems)


def test_a_cross_table_measure_is_not_probed_across_the_join(ctx):
    """Guessing the join to get a better-looking number is the fan-out this
    project exists to prevent."""
    suggestion = _suggestion(measure_table="items", time_table="orders",
                             tables=["items", "orders"])
    assert not suggestion.probeable
    outcome = author_from_suggestion(suggestion, ctx, _FakeLlm([_draft()], []),
                                     conn=object())
    assert not outcome.grounded
    assert any("different tables" in p for p in outcome.threshold_problems)


def test_a_blocked_suggestion_never_reaches_the_model(ctx):
    llm = _FakeLlm([_draft()], [])
    outcome = author_from_suggestion(
        _suggestion(blocked_reason="no semantics declared for sales"), ctx, llm)
    assert llm.calls == []
    assert outcome.stopped_at == "suggestion"


def test_rejected_thresholds_are_retried_with_the_gate_message(ctx, monkeypatch):
    probe = _probe(volatility=NOISY)
    monkeypatch.setattr("aid.authoring.loop.probe_measure",
                        lambda *a, **kw: probe)

    assert probe.absolute is not None
    grounded = probe.absolute.p25
    too_low = ThresholdProposal(min_percent_change=0.01, min_amount=grounded)
    good = ThresholdProposal(min_percent_change=0.30, min_amount=grounded)
    llm = _FakeLlm([_draft()], [too_low, good])

    outcome = author_from_suggestion(_suggestion(), ctx, llm, conn=object())

    assert outcome.threshold_attempts == 2
    assert outcome.grounded and outcome.threshold_problems == []
    assert outcome.draft is not None
    assert outcome.draft.threshold is not None
    assert outcome.draft.threshold.min_percent_change == 0.30
    # The retry carried the measurement, not "try again".
    assert any("median observed" in c for correction in outcome.corrections
               for c in correction)


def test_thresholds_that_never_pass_stop_at_the_gate(ctx, monkeypatch):
    monkeypatch.setattr("aid.authoring.loop.probe_measure",
                        lambda *a, **kw: _probe(volatility=NOISY))
    stubborn = [ThresholdProposal(min_percent_change=0.01, min_amount=1.0)
                for _ in range(4)]
    outcome = author_from_suggestion(_suggestion(), ctx, _FakeLlm([_draft()], stubborn),
                                     conn=object())
    assert outcome.stopped_at == "verify_thresholds"
    assert not outcome.grounded


def test_provenance_claims_proven_only_when_it_is(ctx, monkeypatch):
    monkeypatch.setattr("aid.authoring.loop.probe_measure", lambda *a, **kw: _probe())
    good = ThresholdProposal(min_percent_change=0.35, min_amount=200.0)
    outcome = author_from_suggestion(_suggestion(), ctx, _FakeLlm([_draft()], [good]),
                                     conn=object())
    assert outcome.grounded
    assert "PROVEN" in provenance_for(outcome)["min_amount"]

    ungrounded = LoopOutcome(suggestion=_suggestion())
    assert "min_amount" not in provenance_for(ungrounded)


def test_a_grounded_draft_renders_without_a_threshold_review_marker():
    """The marker is the only thing between a guessed threshold and a live
    watch, so it must disappear exactly when the threshold was measured."""
    from aid.authoring.models import TODO_MARKER
    from aid.authoring.render import render_watch_yaml

    draft = _draft()
    guessed = render_watch_yaml(draft, grounded_thresholds=False)
    proven = render_watch_yaml(draft, grounded_thresholds=True,
                               provenance={"min_amount": "PROVEN: p25 200"})

    assert f"{TODO_MARKER}[threshold.min_amount]" in guessed
    assert f"{TODO_MARKER}[threshold.min_amount]" not in proven
    assert "PROVEN: p25 200" in proven


# --------------------------------------------------------------------------
# the probe, against a real database
# --------------------------------------------------------------------------


ADMIN_DSN = os.environ.get(
    "AID_ADMIN_DSN", "postgresql://aid_admin:aid_dev_only@localhost:55432/aid")


def _reachable() -> bool:
    try:
        import psycopg

        with psycopg.connect(ADMIN_DSN, connect_timeout=3):
            return True
    except Exception:
        return False


requires_db = pytest.mark.skipif(not _reachable(), reason="no Postgres at AID_ADMIN_DSN")


# Weekly totals with a deliberate, hand-computable spread of moves. Constant
# growth would be the wrong fixture: it makes the median move equal the largest,
# which is the degenerate case, and a probe that only ever sees it would prove
# nothing about a threshold sitting between them.
PLANTED_TOTALS = [100.0, 110.0, 104.5, 125.4, 118.0, 129.8,
                  123.3, 148.0, 140.6, 154.7, 147.0, 176.4]


@pytest.fixture
def planted_table():
    """One group, twelve weeks, moves varying from ~5% to ~20%."""
    import psycopg

    with psycopg.connect(ADMIN_DSN) as conn:
        with conn.cursor() as cur:
            cur.execute("DROP TABLE IF EXISTS public.pytest_probe")
            cur.execute("CREATE TABLE public.pytest_probe "
                        "(region text, ordered_at date, revenue double precision)")
            cur.executemany(
                "INSERT INTO public.pytest_probe VALUES (%s, %s, %s)",
                [("EMEA", _monday(week), total)
                 for week, total in enumerate(PLANTED_TOTALS)])
        conn.commit()
        yield conn
        with conn.cursor() as cur:
            cur.execute("DROP TABLE IF EXISTS public.pytest_probe")
        conn.commit()


def _expected_moves() -> list[float]:
    return [abs(b - a) / a for a, b in zip(PLANTED_TOTALS, PLANTED_TOTALS[1:])]


def _monday(offset: int) -> str:
    from datetime import date, timedelta

    return (date(2026, 1, 5) + timedelta(weeks=offset)).isoformat()


@requires_db
def test_the_probe_measures_the_planted_volatility(planted_table):
    """The SQL, the grouping and the arithmetic, checked against numbers
    computed here in Python from the same planted totals."""
    from aid.authoring.probe import _percentiles, probe_measure

    probe = probe_measure(planted_table, "pytest_probe", "revenue", "ordered_at",
                          dimension="region")

    assert probe.usable
    assert probe.observations == 12 and probe.groups == 1 and probe.periods == 12
    assert probe.absolute is not None and probe.relative_change is not None
    assert probe.absolute.maximum == pytest.approx(max(PLANTED_TOTALS))

    expected = _percentiles(_expected_moves())
    assert expected is not None
    assert probe.relative_change.p50 == pytest.approx(expected.p50, rel=1e-9)
    assert probe.relative_change.p75 == pytest.approx(expected.p75, rel=1e-9)


@requires_db
def test_a_threshold_grounded_in_that_probe_survives_the_gate(planted_table):
    from aid.authoring.probe import probe_measure

    probe = probe_measure(planted_table, "pytest_probe", "revenue", "ordered_at",
                          dimension="region")
    assert probe.absolute is not None and probe.relative_change is not None

    # Below the median planted move: rejected — half of all weeks would fire.
    assert verify_thresholds(
        ThresholdProposal(min_percent_change=probe.relative_change.minimum,
                      min_amount=probe.absolute.p25), probe)
    # At the p75, where three quarters of ordinary movement stays quiet.
    assert verify_thresholds(
        ThresholdProposal(min_percent_change=probe.relative_change.p75,
                      min_amount=probe.absolute.p25), probe) == []


@requires_db
def test_constant_growth_is_reported_as_ungroundable_not_retried(planted_table):
    """A gate that can accept nothing must say so, not consume every retry."""
    import psycopg

    from aid.authoring.probe import probe_measure

    with psycopg.connect(ADMIN_DSN) as conn:
        with conn.cursor() as cur:
            cur.execute("DROP TABLE IF EXISTS public.pytest_flat")
            cur.execute("CREATE TABLE public.pytest_flat "
                        "(ordered_at date, revenue double precision)")
            total, rows = 100.0, []
            for week in range(12):
                rows.append((_monday(week), total))
                total *= 1.10                       # exactly 10%, every week
            cur.executemany("INSERT INTO public.pytest_flat VALUES (%s, %s)", rows)
        conn.commit()
        probe = probe_measure(conn, "pytest_flat", "revenue", "ordered_at")
        with conn.cursor() as cur:
            cur.execute("DROP TABLE public.pytest_flat")
        conn.commit()

    assert probe.degenerate and not probe.usable
    assert any("firing always and never firing" in note for note in probe.notes)


@requires_db
def test_the_probe_runs_through_the_connector_the_endpoint_uses(planted_table):
    """The one wire between the probe and the click, and every other test in
    this file mocks past it — with `conn=None`, a sentinel, or a patched
    `probe_measure`. `PostgresConnector.conn` is a property, so the endpoint
    reaching for it the wrong way fails on every click and on no test."""
    from aid.authoring.probe import probe_measure
    from aid.db import make_connector

    connector = make_connector(dsn=ADMIN_DSN)
    try:
        conn = connector.conn
        assert not callable(conn), "conn is a property; calling it would TypeError"
        probe = probe_measure(conn, "pytest_probe", "revenue", "ordered_at",
                              dimension="region")
    finally:
        connector.close()

    assert probe.usable and probe.observations == 12


@requires_db
def test_an_empty_table_says_so_rather_than_blaming_the_column():
    """'seed the database' and 'pick another column' are different fixes."""
    import psycopg

    from aid.authoring.probe import probe_measure

    with psycopg.connect(ADMIN_DSN) as conn:
        with conn.cursor() as cur:
            cur.execute("DROP TABLE IF EXISTS public.pytest_empty")
            cur.execute("CREATE TABLE public.pytest_empty "
                        "(ordered_at date, revenue double precision)")
        conn.commit()
        probe = probe_measure(conn, "pytest_empty", "revenue", "ordered_at")
        with conn.cursor() as cur:
            cur.execute("DROP TABLE public.pytest_empty")
        conn.commit()

    assert not probe.usable
    assert any("is empty" in note for note in probe.notes)
