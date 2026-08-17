"""The button layer: what the catalog alone is allowed to propose.

Every test here builds its catalog by hand. That is the point — these rules
decide what a user is offered before any model or database is involved, so they
must be provable from the profile and nothing else.
"""

from __future__ import annotations

import pytest

from aid.authoring.suggest import (
    HORIZONS,
    Horizon,
    candidate_dimensions,
    candidate_measures,
    horizon,
    span_days,
    suggest,
)
from aid.catalog import Catalog, ColumnProfile, JoinProof, TableProfile


def _col(name: str, type_: str = "numeric", **kw) -> ColumnProfile:
    return ColumnProfile(name=name, type=type_, nullable=kw.pop("nullable", True), **kw)


def _table(name: str, columns: list[ColumnProfile], rows: int = 1000,
           has_semantics: bool = True) -> TableProfile:
    return TableProfile(name=name, row_count=rows, columns=columns,
                        has_semantics=has_semantics)


def _catalog(tables: list[TableProfile], joins: list[JoinProof] | None = None) -> Catalog:
    return Catalog(generated_at="2026-08-18T00:00:00Z", dsn="test",
                   tables=tables, joins=joins or [])


# Two full years, so both horizons are answerable unless a test says otherwise.
WIDE_TIME = _col("ordered_at", "date", min="2024-01-01", max="2026-01-01", n_distinct=700)


def _sales(time_col: ColumnProfile = WIDE_TIME, **kw) -> TableProfile:
    return _table("sales", [
        _col("order_id", "text", n_distinct=1000, is_unique=True),
        _col("revenue", "numeric", n_distinct=900),
        _col("region", "text", n_distinct=5),
        time_col,
    ], **kw)


# --------------------------------------------------------------------------
# horizons — one click sets cadence and window together
# --------------------------------------------------------------------------


def test_each_horizon_pairs_a_schedule_with_a_window():
    """Setting these independently is how a daily job asks a yearly question."""
    for h in HORIZONS:
        assert len(h.schedule.split()) == 5
        assert h.window_days > 0
        assert h.span_required_days == h.window_days * 2


def test_horizon_lookup_is_by_id():
    assert horizon("short").window_days < horizon("long").window_days
    assert horizon("nonexistent") is None


# --------------------------------------------------------------------------
# the refusal — the reason this layer is rules and not a model
# --------------------------------------------------------------------------


def test_long_horizon_is_withheld_when_history_is_too_short():
    short_history = _col("ordered_at", "date", min="2025-11-01", max="2026-01-01",
                         n_distinct=60)
    result = suggest(_catalog([_sales(short_history)]), include_blocked=True)

    long_ones = [s for s in result if s.horizon == "long"]
    assert long_ones and not any(s.available for s in long_ones)
    assert "covers 61" in long_ones[0].blocked_reason

    # 61 days still comfortably answers a 28-day window against the prior one.
    assert any(s.available for s in result if s.horizon == "short")


def test_a_horizon_needs_two_windows_not_one():
    """A window with no prior window to compare against answers nothing."""
    one_window = _col("ordered_at", "date", min="2025-12-04", max="2026-01-01")
    result = suggest(_catalog([_sales(one_window)]), include_blocked=True)
    assert not any(s.available for s in result)


def test_unparseable_time_bounds_are_unknown_not_zero():
    """Refusing over a parse failure would be a claim about the data."""
    assert span_days(_col("t", "date", min="not-a-date", max="also-not")) is None
    result = suggest(_catalog([_sales(_col("t", "date", min="?", max="?"))]),
                     include_blocked=True)
    assert all("history is unknown" in s.blocked_reason for s in result)


# --------------------------------------------------------------------------
# column selection
# --------------------------------------------------------------------------


def test_a_column_is_never_grouped_by_itself():
    """`review_score` passes the measure test AND the dimension test."""
    table = _table("reviews", [
        _col("review_score", "integer", n_distinct=5, min="1", max="5"),
        WIDE_TIME,
    ])
    assert candidate_dimensions(table, exclude="review_score") == []
    for s in suggest(_catalog([table]), include_blocked=True):
        assert s.dimension != s.measure


def test_identifier_columns_are_not_offered_as_dimensions():
    """`order_item_id` is 1,2,3… — low cardinality, and meaningless to group by."""
    table = _table("items", [
        _col("order_item_id", "integer", n_distinct=6, min="1", max="6"),
        _col("price", "numeric", n_distinct=500),
        WIDE_TIME,
    ])
    assert [c.name for c in candidate_dimensions(table)] == []
    assert "order_item_id" not in [c.name for c in candidate_measures(table)]


def test_a_proven_ratio_is_never_offered_as_a_measure():
    table = _table("rates", [
        _col("conversion", "numeric", n_distinct=90, bounded_unit_interval=True),
        _col("revenue", "numeric", n_distinct=500),
        WIDE_TIME,
    ])
    names = [c.name for c in candidate_measures(table)]
    assert "conversion" not in names and "revenue" in names


def test_a_mostly_null_dimension_is_not_offered():
    table = _table("sales", [
        _col("revenue", "numeric", n_distinct=500),
        _col("segment", "text", n_distinct=4, null_rate=0.9),
        WIDE_TIME,
    ])
    assert [c.name for c in candidate_dimensions(table)] == []


def test_a_high_cardinality_column_is_not_a_dimension():
    """A breakdown across 5,000 values is a spreadsheet, not a brief."""
    table = _table("sales", [
        _col("revenue", "numeric", n_distinct=500),
        _col("zip", "text", n_distinct=5000),
        WIDE_TIME,
    ])
    assert [c.name for c in candidate_dimensions(table)] == []


def test_more_than_one_measure_is_offered_rather_than_one_guessed():
    """Nothing in SQL ranks `price` above `freight_value`. Offer both."""
    table = _table("items", [
        _col("price", "numeric", n_distinct=500),
        _col("freight_value", "numeric", n_distinct=400),
        WIDE_TIME,
    ])
    measures = {s.measure for s in suggest(_catalog([table]))}
    assert measures == {"price", "freight_value"}


# --------------------------------------------------------------------------
# joins — the failure this project exists to prevent, kept off the screen
# --------------------------------------------------------------------------


def _two_tables() -> list[TableProfile]:
    return [
        _table("items", [_col("order_id", "text", n_distinct=800),
                         _col("price", "numeric", n_distinct=500), WIDE_TIME]),
        _table("payments", [_col("order_id", "text", n_distinct=800),
                            _col("payment_type", "text", n_distinct=4)]),
    ]


def test_a_safe_join_produces_a_cross_table_suggestion():
    join = JoinProof(left="items", right="payments", key="order_id",
                     kind="MANY-TO-ONE", left_unique=False, right_unique=True)
    result = suggest(_catalog(_two_tables(), [join]))
    cross = [s for s in result if s.intent == "cross_cut"]
    assert cross and cross[0].dimension == "payment_type"
    assert any("MANY-TO-ONE" in e for e in cross[0].evidence)


def test_a_fanout_join_is_never_suggested():
    """Proposing a proven MANY-TO-MANY in a UI makes it look endorsed."""
    join = JoinProof(left="items", right="payments", key="order_id",
                     kind="MANY-TO-MANY", left_unique=False, right_unique=False)
    result = suggest(_catalog(_two_tables(), [join]), include_blocked=True)
    assert not [s for s in result if s.intent == "cross_cut"]


# --------------------------------------------------------------------------
# the handoff to the review queue
# --------------------------------------------------------------------------


def test_a_table_without_semantics_is_blocked_not_hidden():
    """The runner cannot load a table it has no grain for — but 'why is this
    greyed out' has an answer, and it is the review queue."""
    result = suggest(_catalog([_sales(has_semantics=False)]), include_blocked=True)
    assert result and not any(s.available for s in result)
    assert all("no semantics declared" in s.blocked_reason for s in result)
    assert suggest(_catalog([_sales(has_semantics=False)])) == []


def test_every_suggestion_carries_evidence_and_a_unique_id():
    result = suggest(_catalog([_sales()]), include_blocked=True)
    assert len({s.id for s in result}) == len(result)
    assert all(s.evidence for s in result)
    assert all(s.question.endswith("?") for s in result)


def test_suggestions_are_stable_across_calls():
    """A button that reworded itself on refresh would be untrustworthy."""
    catalog = _catalog(_two_tables(), [
        JoinProof(left="items", right="payments", key="order_id",
                  kind="MANY-TO-ONE", left_unique=False, right_unique=True)])
    assert [s.id for s in suggest(catalog)] == [s.id for s in suggest(catalog)]


@pytest.mark.parametrize("h", HORIZONS, ids=lambda h: h.id)
def test_the_question_names_the_comparison_period(h: Horizon):
    result = suggest(_catalog([_sales()]), horizons=[h])
    assert result and all(h.comparison in s.question for s in result)


# --------------------------------------------------------------------------
# the endpoint
# --------------------------------------------------------------------------


@pytest.fixture
def client():
    from fastapi.testclient import TestClient

    from aid.api import app

    return TestClient(app)


def test_the_screen_renders_without_authoring_enabled(client, monkeypatch):
    """It is a GET with no side effects and no token cost. Reading which
    questions are answerable is not a write, and gating it would mean a
    read-only instance could not explain itself."""
    monkeypatch.delenv("AID_ENABLE_AUTHORING", raising=False)
    response = client.get("/api/admin/suggestions")
    assert response.status_code == 200
    assert response.json()["authoring_enabled"] is False


def test_no_catalog_is_reported_as_unprofiled_not_as_no_suggestions(client, monkeypatch):
    """Blaming the data for a profiling step nobody ran sends the user hunting
    for the wrong problem."""
    import aid.catalog

    monkeypatch.setattr(aid.catalog, "load_catalog", lambda *a, **kw: None)
    body = client.get("/api/admin/suggestions").json()

    assert body["catalog"] is None
    assert body["suggestions"] == []
    assert "aid catalog build" in body["next_action"]


def test_authoring_from_a_click_is_refused_when_writes_are_off(client, monkeypatch):
    monkeypatch.delenv("AID_ENABLE_AUTHORING", raising=False)
    response = client.post("/api/admin/suggestions/author",
                           json={"suggestion_id": "anything"},
                           headers={"X-AID-Authoring": "1"})
    assert response.status_code == 403


def test_a_click_without_the_ui_header_is_refused(client, monkeypatch):
    """An <img> or a plain form POST cannot set a custom header, so this is what
    stops any page the operator visits from spending their credits."""
    monkeypatch.setenv("AID_ENABLE_AUTHORING", "1")
    response = client.post("/api/admin/suggestions/author",
                           json={"suggestion_id": "anything"})
    assert response.status_code == 400


def test_a_stale_suggestion_id_names_the_fix(client, monkeypatch):
    """A browser tab holding an id from a previous schema is the normal cause."""
    import time

    import aid.catalog

    # Its own catalog, not the repo's: on a fresh checkout there is none, and
    # the job would then fail on "no catalog" before reaching what is tested.
    monkeypatch.setattr(aid.catalog, "load_catalog",
                        lambda *a, **kw: _catalog([_sales()]))
    monkeypatch.setenv("AID_ENABLE_AUTHORING", "1")
    started = client.post("/api/admin/suggestions/author",
                          json={"suggestion_id": "gone__from__this__catalog"},
                          headers={"X-AID-Authoring": "1"})
    assert started.status_code == 202

    job_id = started.json()["job_id"]
    for _ in range(50):
        job = client.get(f"/api/admin/jobs/{job_id}").json()
        if job["state"] != "running":
            break
        time.sleep(0.05)

    assert job["state"] == "failed"
    assert "reload the suggestions" in job["error"]


def test_semantics_are_resolved_live_not_from_the_catalog_snapshot(client, monkeypatch, tmp_path):
    """`has_semantics` is frozen when the catalog is built, so promoting a draft
    would leave its buttons greyed out until someone reprofiled the schema."""
    import aid.api
    import aid.catalog

    stale = _catalog([_sales(has_semantics=False)])
    monkeypatch.setattr(aid.catalog, "load_catalog", lambda *a, **kw: stale)
    monkeypatch.setattr(aid.api, "SEMANTICS_DIR", tmp_path)

    # Nothing on disk: the stale flag and the filesystem agree it is blocked.
    assert client.get("/api/admin/suggestions").json()["counts"]["available"] == 0

    # Promote it the way `aid semantics promote` does — a rename into place.
    (tmp_path / "sales.yaml").write_text("table: sales\n", encoding="utf-8")
    assert client.get("/api/admin/suggestions").json()["counts"]["available"] > 0
