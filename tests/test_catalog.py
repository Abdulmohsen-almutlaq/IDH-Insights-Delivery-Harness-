"""Tests for the schema provers.

These decide whether a generated semantics file is trustworthy, so each test
uses a constructed case whose right answer is known by hand rather than
asserting whatever the current code happens to produce.

Skipped when no Postgres is reachable.
"""

from __future__ import annotations

import os

import pytest

pytest.importorskip("psycopg")

import psycopg  # noqa: E402
from psycopg import sql  # noqa: E402

from aid.catalog import (  # noqa: E402
    ColumnProfile,
    JoinProof,
    TableProfile,
    prove_grain,
    prove_join,
    prove_ratio,
)

DSN = os.environ.get("AID_DB_DSN",
                     "postgresql://aid_reader:aid_reader_dev_only@localhost:55432/aid")


def _reachable() -> bool:
    try:
        with psycopg.connect(DSN, connect_timeout=3):
            return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _reachable(), reason="no Postgres at AID_DB_DSN")


@pytest.fixture
def fixture_view():
    """A view with known structure: a two-column grain, a real additive
    measure, a low-cardinality base quantity, and a derived ratio."""
    from aid.db import PostgresConnector

    with PostgresConnector(dsn=DSN) as db:
        name = "v_pytest_catalog"
        db.create_view(f"{db.scratch_schema}.{name}", """
            SELECT (n / 10)                                 AS group_id,
                   (n % 10)                                 AS line_no,
                   (n * 3.0)::numeric(12,2)                 AS revenue,
                   (1 + n % 5)::numeric(12,2)               AS qty,
                   ((n * 3.0) / (1 + n % 5))::numeric(12,4) AS unit_price
            FROM generate_series(1, 2000) AS g(n)
        """)
        try:
            with db.conn.cursor() as cur:
                cur.execute(sql.SQL("SET search_path TO {}, public").format(
                    sql.Identifier(db.scratch_schema)))
            yield db.conn, name
        finally:
            db.drop_view(f"{db.scratch_schema}.{name}")


# --------------------------------------------------------------------------
# grain
# --------------------------------------------------------------------------


def test_a_composite_grain_that_holds_is_proven(fixture_view):
    conn, view = fixture_view
    proof = prove_grain(conn, view, ["group_id", "line_no"])

    assert proof.holds
    assert proof.total_rows == 2000
    assert proof.duplicate_groups == 0
    assert "PROVEN unique" in proof.explain()


def test_a_grain_that_does_not_hold_is_rejected_with_the_count(fixture_view):
    conn, view = fixture_view
    proof = prove_grain(conn, view, ["group_id"])

    assert not proof.holds
    assert proof.duplicate_groups == 200
    assert "NOT unique" in proof.explain()


def test_an_empty_key_list_cannot_be_a_grain(fixture_view):
    conn, view = fixture_view
    assert not prove_grain(conn, view, []).holds


# --------------------------------------------------------------------------
# ratios — the never-sum proof
# --------------------------------------------------------------------------


def test_a_derived_ratio_is_detected(fixture_view):
    conn, view = fixture_view
    numerics = ["revenue", "qty", "unit_price"]
    card = {"revenue": 2000, "qty": 5, "unit_price": 2000}

    assert prove_ratio(conn, view, "unit_price", numerics, card) == ("revenue", "qty")


def test_a_low_cardinality_base_quantity_is_not_mistaken_for_a_ratio(fixture_view):
    """The regression that matters. In `revenue = qty * unit_price`, BOTH
    `qty = revenue/unit_price` and `unit_price = revenue/qty` hold
    arithmetically. Without the cardinality guard, the legitimate additive
    `qty` gets marked never-sum and a valid measure is blocked."""
    conn, view = fixture_view
    numerics = ["revenue", "qty", "unit_price"]
    card = {"revenue": 2000, "qty": 5, "unit_price": 2000}

    assert prove_ratio(conn, view, "qty", numerics, card) is None


def test_a_plain_measure_is_not_a_ratio(fixture_view):
    conn, view = fixture_view
    card = {"revenue": 2000, "qty": 5, "unit_price": 2000}

    assert prove_ratio(conn, view, "revenue", ["revenue", "qty", "unit_price"], card) is None


# --------------------------------------------------------------------------
# join cardinality — the fan-out proof
# --------------------------------------------------------------------------


def _table(name: str, **cols: bool) -> TableProfile:
    """cols maps column name -> is_unique."""
    return TableProfile(name=name, row_count=100, columns=[
        ColumnProfile(name=c, type="text", nullable=False, is_unique=u)
        for c, u in cols.items()
    ])


def test_many_to_many_is_the_fan_out_case():
    """Neither side unique on the join key: every measure on both sides is
    multiplied, silently, with a zero exit code."""
    proof = prove_join(_table("items", order_id=False), _table("payments", order_id=False),
                       "order_id")

    assert proof.kind == "MANY-TO-MANY"
    assert proof.fans_out
    assert "multiplies every measure" in proof.explain()


def test_many_to_one_is_safe():
    proof = prove_join(_table("items", order_id=False), _table("orders", order_id=True),
                       "order_id")

    assert proof.kind == "MANY-TO-ONE"
    assert not proof.fans_out


def test_one_to_many_is_directional():
    proof = prove_join(_table("orders", order_id=True), _table("items", order_id=False),
                       "order_id")
    assert proof.kind == "ONE-TO-MANY"


def test_one_to_one():
    proof = prove_join(_table("a", k=True), _table("b", k=True), "k")
    assert proof.kind == "ONE-TO-ONE"
    assert not proof.fans_out


def test_a_key_missing_from_one_side_is_not_a_join():
    assert prove_join(_table("a", k=True), _table("b", other=True), "k") is None


# --------------------------------------------------------------------------
# measure suspicion — a hint, never a proof
# --------------------------------------------------------------------------


def test_a_low_cardinality_integer_is_flagged_suspect_not_proven():
    """`payment_installments` is the real case: 24 distinct integers over 103k
    rows. Summing it is meaningless, but no query can prove that — so it must
    be labelled SUSPECT and left to judgement."""
    col = ColumnProfile(name="payment_installments", type="integer", nullable=False,
                        n_distinct=24, min="0", max="24")

    assert col.never_sum_reason() is None          # not provable
    assert "SUSPECT" in (col.measure_suspicion() or "")


def test_a_real_measure_is_not_flagged_suspect():
    col = ColumnProfile(name="price", type="numeric", nullable=False,
                        n_distinct=29_077, min="0.00", max="13664.08")

    assert col.measure_suspicion() is None
    assert col.never_sum_reason() is None


def test_a_proven_rate_is_never_sum():
    col = ColumnProfile(name="conversion_rate", type="numeric", nullable=False,
                        n_distinct=100, min="0.0", max="1.0", bounded_unit_interval=True)

    assert "PROVEN" in (col.never_sum_reason() or "")
