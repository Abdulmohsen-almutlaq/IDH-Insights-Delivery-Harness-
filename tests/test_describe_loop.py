"""The probe loop, and the line it is not allowed to cross.

The loop lets a model interrogate a table before proposing its semantics. What
these tests actually protect is the thing that did NOT change: `prove_grain`
still decides. A model that probes, reasons, and then proposes a grain that does
not hold must still end UNKNOWN — otherwise the loop has quietly turned an
argument into a fact, which is the one failure this whole system exists to stop.

No database and no network. The connection is a fake that answers the two shapes
of query the code issues; the model is a fake that replays a scripted trail.
"""

from __future__ import annotations

import pytest

from aid.catalog import Catalog, ColumnProfile, TableProfile
from aid.describe import (
    PROBE_MAX_ROWS,
    PROBE_SQL_TOOL,
    SemanticsProposal,
    describe_table,
    probe_handler,
)

# --------------------------------------------------------------------------
# fakes
# --------------------------------------------------------------------------


class FakeCursor:
    def __init__(self, conn: FakeConn):
        self.conn = conn
        self.description = None
        self._rows: list[tuple] = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, query, params=None):
        text = query if isinstance(query, str) else query.as_string(None)
        self.conn.executed.append(text)
        if self.conn.raise_on and self.conn.raise_on in text:
            raise RuntimeError('column "nope" does not exist')

        class Col:
            def __init__(self, name):
                self.name = name

        self.description = [Col("k"), Col("n")]
        self._rows = self.conn.rows

    def fetchmany(self, n):
        return self._rows[:n]

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else (0,)


class FakeConn:
    def __init__(self, rows: list[tuple] | None = None, raise_on: str | None = None):
        self.rows = rows if rows is not None else [("a", 1)]
        self.raise_on = raise_on
        self.executed: list[str] = []
        self.rolled_back = 0

    def cursor(self):
        return FakeCursor(self)

    def rollback(self):
        self.rolled_back += 1


@pytest.fixture
def probes():
    return []


@pytest.fixture
def handler(probes):
    return probe_handler(FakeConn(), "orders", probes)


# --------------------------------------------------------------------------
# the gate on probe_sql
# --------------------------------------------------------------------------


@pytest.mark.parametrize("sql", [
    "INSERT INTO orders VALUES (1)",
    "DROP TABLE orders",
    "UPDATE orders SET id = 2",
    "DELETE FROM orders",
    "TRUNCATE orders",
])
def test_a_write_statement_is_refused(handler, sql):
    assert "error" in handler(sql=sql, purpose="bad")


def test_two_statements_are_refused(handler):
    out = handler(sql="SELECT 1 FROM orders; DROP TABLE orders", purpose="sneaky")
    assert "error" in out


def test_another_table_is_refused(handler):
    """The allowlist is the table being described, and the model cannot widen it."""
    out = handler(sql="SELECT * FROM customers", purpose="wander")
    assert "error" in out
    assert "customers" in str(out["error"])


def test_a_refused_probe_returns_a_result_and_does_not_raise(handler, probes):
    """A rejected query is something to correct from, not a reason to abandon
    the table."""
    out = handler(sql="DROP TABLE orders", purpose="bad")
    assert isinstance(out, dict)
    assert probes[-1]["rejected"]


def test_a_legal_select_runs(handler):
    out = handler(sql="SELECT k, count(*) FROM orders GROUP BY k", purpose="key test")
    assert "error" not in out
    assert out["returned"] == 1


def test_a_cte_does_not_trip_the_allowlist(handler):
    """CTE names look like table references to the parser."""
    out = handler(
        sql="WITH d AS (SELECT k FROM orders) SELECT count(*) FROM d",
        purpose="cte",
    )
    assert "error" not in out


def test_results_are_capped(probes):
    conn = FakeConn(rows=[(f"k{i}", i) for i in range(500)])
    handler = probe_handler(conn, "orders", probes)
    out = handler(sql="SELECT k, n FROM orders", purpose="wide")
    assert out["returned"] == PROBE_MAX_ROWS
    assert out["truncated"] is True


def test_a_database_error_is_reported_and_the_connection_recovered(probes):
    """A failed statement poisons the transaction; the next probe must still work."""
    conn = FakeConn(raise_on="nope")
    handler = probe_handler(conn, "orders", probes)
    out = handler(sql="SELECT nope FROM orders", purpose="typo")
    assert "error" in out
    assert "does not exist" in str(out["error"])
    assert conn.rolled_back == 1


def test_every_probe_is_recorded(handler, probes):
    handler(sql="SELECT k FROM orders", purpose="one")
    handler(sql="DROP TABLE orders", purpose="two")
    assert [p["purpose"] for p in probes] == ["one", "two"]


def test_the_tool_schema_requires_a_purpose():
    """An unexplained query is unreviewable, so the schema does not allow one."""
    assert set(PROBE_SQL_TOOL["input_schema"]["required"]) == {"sql", "purpose"}


# --------------------------------------------------------------------------
# describe_table end to end, with a fake model
# --------------------------------------------------------------------------


def a_catalog(name="orders", row_count=100, columns=("order_id", "item_id")) -> Catalog:
    """The real Catalog, not a stand-in.

    It is a plain dataclass with no I/O, so faking it would only create
    something that drifts — `_prove_column` and `_warnings_for` reach for
    methods a stub keeps discovering it does not have.
    """
    profile = TableProfile(
        name=name, row_count=row_count,
        columns=[ColumnProfile(name=c, type="text", nullable=False) for c in columns],
    )
    return Catalog(generated_at="2026-01-01T00:00:00Z", dsn="fake", tables=[profile])


class FakeLlm:
    """Replays a scripted loop, then returns a scripted proposal."""

    def __init__(self, proposal: SemanticsProposal, probe_queries: list[str] | None = None):
        self.proposal = proposal
        self.probe_queries = probe_queries or []
        self.loop_calls = 0
        self.structured_calls = 0

    def loop(self, *, system, user, tools, handlers, max_iterations):
        self.loop_calls += 1
        for sql in self.probe_queries[:max_iterations]:
            handlers["probe_sql"](sql=sql, purpose="scripted")
        return []

    def structured(self, *, system, user, schema, max_tokens=4096):
        self.structured_calls += 1
        return self.proposal


@pytest.fixture
def catalog():
    return a_catalog()


def test_the_loop_runs_before_the_proposal(catalog, monkeypatch):
    llm = FakeLlm(SemanticsProposal(grain_candidates=[["order_id"]]),
                  probe_queries=["SELECT order_id FROM orders"])
    monkeypatch.setattr("aid.describe.prove_grain",
                        lambda conn, table, keys, total_rows=None: _proof(keys, True))
    monkeypatch.setattr("aid.describe._sample_block", lambda *a, **k: "(sample)")

    result = describe_table(FakeConn(), "orders", catalog, llm)

    assert llm.loop_calls == 1
    assert llm.structured_calls == 1
    assert result.grain_known
    assert result.probes and result.probes[0]["sql"].startswith("SELECT order_id")


def test_the_proof_overrides_the_reasoning(catalog, monkeypatch):
    """THE test. A model that probed, reasoned and proposed a grain that does
    not hold still ends UNKNOWN. Reasoning is evidence; SQL is the verdict."""
    llm = FakeLlm(SemanticsProposal(grain_candidates=[["order_id"]]),
                  probe_queries=["SELECT order_id FROM orders"])
    monkeypatch.setattr("aid.describe.prove_grain",
                        lambda conn, table, keys, total_rows=None: _proof(keys, False))
    monkeypatch.setattr("aid.describe._sample_block", lambda *a, **k: "(sample)")

    result = describe_table(FakeConn(), "orders", catalog, llm)

    assert not result.grain_known
    assert result.rejected_grains


def test_probe_false_restores_the_single_shot_path(catalog, monkeypatch):
    llm = FakeLlm(SemanticsProposal(grain_candidates=[["order_id"]]))
    monkeypatch.setattr("aid.describe.prove_grain",
                        lambda conn, table, keys, total_rows=None: _proof(keys, True))
    monkeypatch.setattr("aid.describe._sample_block", lambda *a, **k: "(sample)")

    describe_table(FakeConn(), "orders", catalog, llm, probe=False)
    assert llm.loop_calls == 0


def test_a_client_without_a_loop_degrades_to_single_shot(catalog, monkeypatch):
    """Scripted fixtures and providers with no tool support must still work."""

    class NoLoop:
        structured_calls = 0

        def structured(self, *, system, user, schema, max_tokens=4096):
            NoLoop.structured_calls += 1
            return SemanticsProposal(grain_candidates=[["order_id"]])

    monkeypatch.setattr("aid.describe.prove_grain",
                        lambda conn, table, keys, total_rows=None: _proof(keys, True))
    monkeypatch.setattr("aid.describe._sample_block", lambda *a, **k: "(sample)")

    result = describe_table(FakeConn(), "orders", catalog, NoLoop())
    assert result.grain_known


def test_an_empty_table_calls_no_model_at_all():
    """`prove_grain` returns holds=False at 0 rows, so probing an empty table
    spends the whole budget learning nothing."""
    catalog = a_catalog(row_count=0, columns=("order_id",))

    class Exploding:
        def loop(self, **kw):
            raise AssertionError("the model must not be called for an empty table")

        def structured(self, **kw):
            raise AssertionError("the model must not be called for an empty table")

    result = describe_table(FakeConn(), "orders", catalog, Exploding())

    assert not result.grain_known
    # "empty" and "unknown" are different problems with different fixes.
    assert any("no rows" in w for w in result.warnings)


def test_a_failing_loop_does_not_lose_the_table(catalog, monkeypatch):
    """Exploration is an optimisation. Losing it must not cost the description."""

    class BrokenLoop(FakeLlm):
        def loop(self, **kw):
            raise RuntimeError("provider fell over")

    llm = BrokenLoop(SemanticsProposal(grain_candidates=[["order_id"]]))
    monkeypatch.setattr("aid.describe.prove_grain",
                        lambda conn, table, keys, total_rows=None: _proof(keys, True))
    monkeypatch.setattr("aid.describe._sample_block", lambda *a, **k: "(sample)")

    result = describe_table(FakeConn(), "orders", catalog, llm)
    assert result.grain_known
    assert any(p.get("rejected") for p in result.probes)


def _proof(keys, holds):
    from aid.catalog import GrainProof

    return GrainProof(keys=list(keys), holds=holds, total_rows=100,
                      duplicate_groups=0 if holds else 7, null_key_rows=0)


def test_an_unexpected_argument_is_a_correctable_result(handler, probes):
    """The loop calls this as handler(**tool_input). A model that invents an
    argument must get a message back, not take the whole table down with a
    TypeError."""
    out = handler(sql="SELECT k FROM orders", purpose="capped", limit=5)
    assert "error" in out
    assert "limit" in str(out["error"])


def test_an_empty_sql_argument_is_refused_not_run(handler, probes):
    out = handler(sql="", purpose="nothing")
    assert "error" in out
    assert probes[-1]["rejected"]
