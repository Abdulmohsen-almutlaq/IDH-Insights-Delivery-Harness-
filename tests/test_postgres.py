"""Integration tests for the Postgres connector.

Skipped automatically when no database is reachable, so the unit suite still
runs on a machine without Docker. Start one with `docker compose up -d`.

These do not need the Olist data loaded — they build their own view from a
VALUES list, which is also the only thing `aid_reader` is allowed to create.
"""

from __future__ import annotations

import os

import pytest

pytest.importorskip("psycopg")

import polars as pl  # noqa: E402
import psycopg  # noqa: E402

from aid.data import unsafe_joins  # noqa: E402
from aid.db import make_connector  # noqa: E402
from aid.db.postgres import PostgresConnector, ReadOnlyPostgresConnector  # noqa: E402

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
def db():
    with PostgresConnector(dsn=DSN) as connector:
        yield connector


@pytest.fixture
def sample_view(db):
    """A 5-row view in the scratch schema, dropped afterwards."""
    name = f"{db.scratch_schema}.v_pytest_sample"
    db.create_view(name, """
        SELECT * FROM (VALUES
            ('SP', '2018-01', 1000.0),
            ('RJ', '2018-01',  500.0),
            ('MG', '2018-01',  250.0),
            ('SP', '2018-02', 1200.0),
            ('RJ', '2018-02',  480.0)
        ) AS t(state, month, revenue)
    """)
    yield name
    db.drop_view(name)


# --------------------------------------------------------------------------
# the connection itself
# --------------------------------------------------------------------------


def test_the_statement_timeout_reaches_the_live_session(db):
    """`harden_dsn` is string work in tests/test_dsn_hardening.py; this is the
    one assertion that it actually arrives at the server. Without it the guard
    could be well-formed and silently ignored."""
    from aid.db.postgres import DEFAULT_STATEMENT_TIMEOUT

    with db.conn.cursor() as cur:
        cur.execute("SHOW statement_timeout")
        assert cur.fetchone()[0] == DEFAULT_STATEMENT_TIMEOUT


def test_a_long_query_is_actually_cancelled(db):
    """A timeout nothing enforces is a comment."""
    with pytest.raises(psycopg.errors.QueryCanceled):
        with db.conn.cursor() as cur:
            cur.execute("SET statement_timeout='300ms'; SELECT pg_sleep(3)")


# --------------------------------------------------------------------------
# introspection
# --------------------------------------------------------------------------


def test_lists_the_olist_source_tables(db):
    tables = db.list_tables()
    assert "olist_orders" in tables
    assert "olist_order_items" in tables


def test_describe_table_carries_the_semantics_yaml(db):
    # Asserts on declared Olist content, which a fresh checkout does not have:
    # semantics are written by `aid catalog describe` and promoted by a human,
    # so their absence is a normal starting state, not a failure.
    from aid.data import SEMANTICS_DIR

    if not (SEMANTICS_DIR / "olist_order_items.yaml").exists():
        pytest.skip("olist_order_items semantics not promoted — "
                    "run `aid catalog describe` and promote the draft")

    described = db.describe_table("olist_order_items")
    names = {c["name"] for c in described["columns"]}
    assert {"order_id", "order_item_id", "price"} <= names

    semantics = described["semantics"]
    assert semantics["grain_keys"] == ["order_id", "order_item_id"]
    # The per-table file carries column meaning only. The fan-out that makes
    # this table dangerous is a fact about a PAIR, so it lives in joins.yaml —
    # once, instead of once per side in two different vocabularies.
    assert "join_keys" not in semantics
    pair = {"olist_order_items", "olist_order_payments"}
    assert any(set(e["tables"]) == pair for e in unsafe_joins())


def test_table_without_semantics_is_flagged_not_silently_empty(db):
    """A table whose grain is undeclared must be visibly unusable, not blank."""
    described = db.describe_table("olist_geolocation")
    assert "_error" in described["semantics"]
    assert "grain is unknown" in described["semantics"]["_error"]


# --------------------------------------------------------------------------
# extraction
# --------------------------------------------------------------------------


def test_create_view_then_extract_round_trip(db, sample_view, tmp_path):
    dest = tmp_path / "extract.parquet"
    rows = db.extract_to_parquet(sample_view, dest, max_rows=1000)

    assert rows == 5
    df = pl.read_parquet(dest)
    assert df.height == 5
    assert set(df.columns) == {"state", "month", "revenue"}
    assert df.filter(pl.col("state") == "SP")["revenue"].sum() == pytest.approx(2200.0)


def test_extract_refuses_to_exceed_the_row_cap(db, sample_view, tmp_path):
    """A runaway result is cut off rather than pulled into host memory."""
    with pytest.raises(RuntimeError, match="max_extract_rows"):
        db.extract_to_parquet(sample_view, tmp_path / "x.parquet", max_rows=2)


def test_numeric_and_nullable_timestamp_survive_the_round_trip(db, tmp_path):
    """The real Olist columns are NUMERIC(12,2) and nullable TIMESTAMP.

    A VALUES-list view only exercises text and float. Postgres hands psycopg
    `Decimal` and `datetime`, and if the Parquet schema is inferred per batch
    rather than declared once, a leading NULL infers a null-typed column and
    later batches fail the writer's schema check.
    """
    name = f"{db.scratch_schema}.v_pytest_types"
    db.create_view(name, """
        SELECT * FROM (VALUES
            ('SP', NULL::timestamp,               NULL::numeric(12,2)),
            ('RJ', TIMESTAMP '2018-01-15 10:30:00', 1234.56::numeric(12,2)),
            ('MG', TIMESTAMP '2018-02-20 08:00:00',    0.01::numeric(12,2))
        ) AS t(state, purchased_at, price)
    """)
    try:
        dest = tmp_path / "typed.parquet"
        assert db.extract_to_parquet(name, dest, max_rows=100) == 3

        df = pl.read_parquet(dest)
        assert df.height == 3
        assert df["purchased_at"].dtype == pl.Datetime, f"got {df['purchased_at'].dtype}"
        assert df["price"].dtype in (pl.Decimal, pl.Float64), f"got {df['price'].dtype}"
        assert df["purchased_at"].null_count() == 1
        assert float(df["price"].drop_nulls().sum()) == pytest.approx(1234.57)
    finally:
        db.drop_view(name)


def test_all_null_first_batch_does_not_poison_the_schema(db, tmp_path, monkeypatch):
    """The multi-batch case: 250 rows where the first 150 are NULL, pulled in
    batches of 100. Inferring the Parquet schema from batch 1 would type
    `amount` as null and then fail when batch 2 carries real decimals.
    """
    from aid.db import postgres as pg_module

    monkeypatch.setattr(pg_module, "FETCH_BATCH", 100)

    name = f"{db.scratch_schema}.v_pytest_nullfirst"
    db.create_view(name, """
        SELECT n,
               CASE WHEN n <= 150 THEN NULL ELSE (n * 1.5)::numeric(12,2) END AS amount,
               CASE WHEN n <= 150 THEN NULL
                    ELSE TIMESTAMP '2018-01-01' + (n || ' days')::interval END AS seen_at
        FROM generate_series(1, 250) AS g(n)
    """)
    try:
        dest = tmp_path / "nullfirst.parquet"
        assert db.extract_to_parquet(name, dest, max_rows=1000) == 250

        df = pl.read_parquet(dest)
        assert df.height == 250
        assert df["amount"].null_count() == 150
        assert df["seen_at"].null_count() == 150
        assert df["seen_at"].dtype == pl.Datetime
        # 151..250 scaled by 1.5
        expected = sum(n * 1.5 for n in range(151, 251))
        assert float(df["amount"].drop_nulls().sum()) == pytest.approx(expected)
    finally:
        db.drop_view(name)


def test_empty_result_still_writes_a_readable_parquet(db, tmp_path):
    """Downstream nodes read a frame, not a missing-file traceback."""
    name = f"{db.scratch_schema}.v_pytest_empty"
    db.create_view(name, "SELECT * FROM (VALUES ('x', 1.0)) AS t(a, b) WHERE false")
    try:
        rows = db.extract_to_parquet(name, tmp_path / "empty.parquet", max_rows=100)
        assert rows == 0
        assert pl.read_parquet(tmp_path / "empty.parquet").height == 0
    finally:
        db.drop_view(name)


# --------------------------------------------------------------------------
# the safety boundary
# --------------------------------------------------------------------------


def test_refuses_to_create_a_view_outside_the_scratch_schema(db):
    with pytest.raises(ValueError, match="outside aid_scratch"):
        db.create_view("public.v_escape", "SELECT 1 AS x")


def test_the_role_itself_cannot_write_to_source_tables(db):
    """Defence in depth: even if every gate above were bypassed and arbitrary
    SQL reached the server, the database rejects it."""
    for statement in (
        "INSERT INTO olist_orders (order_id, customer_id, order_status) VALUES ('a','b','c')",
        "DELETE FROM olist_customers",
        "DROP TABLE olist_orders",
        "CREATE TABLE public.escape_hatch (x int)",
    ):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            with db.conn.cursor() as cur:
                cur.execute(statement)


# --------------------------------------------------------------------------
# read-only warehouses — the same extract, without a CREATE grant
# --------------------------------------------------------------------------

SAMPLE_SQL = """
    SELECT * FROM (VALUES
        ('SP', '2018-01', 1000.0),
        ('RJ', '2018-01',  500.0),
        ('MG', '2018-01',  250.0),
        ('SP', '2018-02', 1200.0),
        ('RJ', '2018-02',  480.0)
    ) AS t(state, month, revenue)
"""


@pytest.fixture
def readonly_db():
    with ReadOnlyPostgresConnector(dsn=DSN) as connector:
        yield connector


def _scratch_views(connector) -> set[str]:
    with connector.conn.cursor() as cur:
        cur.execute("SELECT table_name FROM information_schema.views "
                    "WHERE table_schema = 'aid_scratch'")
        return {r[0] for r in cur.fetchall()}


def test_read_only_extract_matches_the_view_path(readonly_db, tmp_path):
    """Same SQL, same rows, same columns — the view was never load-bearing."""
    name = f"{readonly_db.scratch_schema}.v_pytest_readonly"
    readonly_db.create_view(name, SAMPLE_SQL)

    rows = readonly_db.extract_to_parquet(name, tmp_path / "extract.parquet", max_rows=1000)

    assert rows == 5
    df = pl.read_parquet(tmp_path / "extract.parquet")
    assert set(df.columns) == {"state", "month", "revenue"}
    assert df.filter(pl.col("state") == "SP")["revenue"].sum() == pytest.approx(2200.0)


def test_read_only_extract_creates_nothing_in_the_database(readonly_db, tmp_path):
    """The point of the adapter, asserted positively.

    `aid_reader` DOES hold CREATE on aid_scratch (docker/init/01_roles.sql), so
    this connector would pass every other test here even if it secretly still
    created a view. Counting the views before and after is what proves it does
    not — no second role required.
    """
    before = _scratch_views(readonly_db)
    name = f"{readonly_db.scratch_schema}.v_pytest_no_ddl"

    readonly_db.create_view(name, SAMPLE_SQL)
    readonly_db.extract_to_parquet(name, tmp_path / "extract.parquet", max_rows=1000)

    assert _scratch_views(readonly_db) == before
    readonly_db.drop_view(name)          # no-op, and must not raise
    assert _scratch_views(readonly_db) == before


def test_read_only_still_raises_on_the_row_cap(readonly_db, tmp_path):
    """Cut off loudly, never silently truncated by an injected LIMIT."""
    name = f"{readonly_db.scratch_schema}.v_pytest_cap"
    readonly_db.create_view(name, SAMPLE_SQL)

    with pytest.raises(RuntimeError, match="max_extract_rows"):
        readonly_db.extract_to_parquet(name, tmp_path / "x.parquet", max_rows=2)


def test_read_only_names_the_run_without_naming_a_real_schema(readonly_db):
    """`manifest.view_name` and the brief must not send an operator looking for
    a view that never existed — and the label still has to satisfy
    MANIFEST_ID_RE, or the model can cite no profile figure at all."""
    from aid.contracts import MANIFEST_ID_RE

    assert readonly_db.scratch_schema == "inline"
    view_name = f"{readonly_db.scratch_schema}.v_run__20260816T001140Z"
    assert MANIFEST_ID_RE.match(f"manifest:{view_name}:row_count")


def test_extracting_sql_that_was_never_registered_fails_legibly(readonly_db, tmp_path):
    with pytest.raises(RuntimeError, match="no SQL registered"):
        readonly_db.extract_to_parquet("inline.v_unknown", tmp_path / "x.parquet", max_rows=10)


def test_the_factory_reads_the_environment(monkeypatch):
    monkeypatch.delenv("AID_DB_READONLY", raising=False)
    assert type(make_connector(dsn=DSN)) is PostgresConnector

    monkeypatch.setenv("AID_DB_READONLY", "1")
    assert type(make_connector(dsn=DSN)) is ReadOnlyPostgresConnector
