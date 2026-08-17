"""The guards that must live on the client, not on the server.

Deliberately in their own file with no database requirement. `test_postgres.py`
skips wholesale when nothing is listening, and these are exactly the tests that
must still run on a laptop with no Docker — they describe what happens when the
database is somewhere else, which is the case a local Postgres cannot exercise.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytest.importorskip("psycopg")

from psycopg.conninfo import conninfo_to_dict  # noqa: E402

from aid.db.postgres import (  # noqa: E402
    DEFAULT_STATEMENT_TIMEOUT,
    LOCAL_HOSTS,
    harden_dsn,
)

ROLES_SQL = Path(__file__).resolve().parent.parent / "docker" / "init" / "01_roles.sql"


def _hardened(dsn: str) -> dict[str, str]:
    return conninfo_to_dict(harden_dsn(dsn))


# --------------------------------------------------------------------------
# TLS
# --------------------------------------------------------------------------


def test_a_remote_host_gets_tls_required():
    """libpq defaults to `prefer`, which falls back to plaintext without a word
    when the server declines. Over the internet that is a password and a table
    of company data in the clear."""
    assert _hardened("postgresql://u:p@warehouse.example.com/analytics")["sslmode"] \
        == "require"


def test_localhost_is_not_forced_to_use_tls():
    """The bundled docker-compose Postgres serves no certificate, and a guard
    everyone has to switch off is a guard nobody runs."""
    assert "sslmode" not in _hardened("postgresql://u:p@localhost:55432/aid")


@pytest.mark.parametrize("host", sorted(h for h in LOCAL_HOSTS if h))
def test_every_loopback_form_counts_as_local(host):
    assert "sslmode" not in _hardened(f"postgresql://u:p@{host}/aid")


def test_a_unix_socket_has_no_host_and_is_local():
    assert "sslmode" not in _hardened("dbname=aid")


def test_an_explicit_tls_choice_in_the_dsn_always_wins():
    """A customer needing verify-full with a CA bundle has already said so."""
    assert _hardened(
        "postgresql://u:p@warehouse.example.com/db?sslmode=verify-full"
    )["sslmode"] == "verify-full"


# --------------------------------------------------------------------------
# statement timeout
# --------------------------------------------------------------------------


def test_a_statement_timeout_is_added_wherever_the_database_lives():
    """`docker/init/01_roles.sql` sets this on the ROLE, and that file runs only
    when the local Docker Postgres first initialises. A customer's warehouse
    never executed it, so the cap does not exist there — and profiling runs
    `count(DISTINCT)` per column, which is precisely the query you do not want
    unbounded on someone else's production replica."""
    for dsn in ("postgresql://u:p@localhost/aid",
                "postgresql://u:p@warehouse.example.com/analytics"):
        assert f"statement_timeout={DEFAULT_STATEMENT_TIMEOUT}" in _hardened(dsn)["options"]


def test_the_client_default_does_not_widen_the_server_setting():
    """A client-side `-c statement_timeout` OVERRIDES the role's value, so a
    larger default here would quietly loosen the local guard while claiming to
    add one. The two numbers are the same on purpose, so this fails if either
    side is changed alone."""
    declared = re.search(r"statement_timeout\s*=\s*'([^']+)'",
                         ROLES_SQL.read_text(encoding="utf-8"))
    assert declared, "01_roles.sql no longer sets a statement_timeout"
    assert declared.group(1) == DEFAULT_STATEMENT_TIMEOUT


def test_a_caller_supplied_timeout_is_not_doubled():
    """Appending a second `-c` would silently win by being last."""
    options = _hardened(
        "postgresql://u:p@remote/db?options=-c%20statement_timeout%3D5min")["options"]
    assert "5min" in options
    assert options.count("statement_timeout") == 1


# --------------------------------------------------------------------------
# reachability and fidelity
# --------------------------------------------------------------------------


def test_a_dead_host_fails_rather_than_hanging():
    hardened = _hardened("postgresql://u:p@10.255.255.1/db")
    assert int(hardened["connect_timeout"]) > 0


def test_the_environment_can_override_every_default(monkeypatch):
    monkeypatch.setenv("AID_DB_SSLMODE", "disable")
    monkeypatch.setenv("AID_DB_STATEMENT_TIMEOUT", "5s")
    monkeypatch.setenv("AID_DB_CONNECT_TIMEOUT", "3")
    hardened = _hardened("postgresql://u:p@warehouse.example.com/db")
    assert hardened["sslmode"] == "disable"
    assert "statement_timeout=5s" in hardened["options"]
    assert hardened["connect_timeout"] == "3"


def test_an_empty_timeout_setting_disables_the_option_rather_than_erroring():
    """Someone whose warehouse rejects `options` needs a way out that is not
    editing the source."""
    import os

    os.environ["AID_DB_STATEMENT_TIMEOUT"] = ""
    try:
        assert "options" not in _hardened("postgresql://u:p@remote/db")
    finally:
        del os.environ["AID_DB_STATEMENT_TIMEOUT"]


def test_hardening_preserves_the_credentials_and_the_target():
    """Filling absences must never rewrite what the caller actually said."""
    hardened = _hardened(
        "postgresql://bi_user:s3cret@warehouse.example.com:5439/analytics")
    assert hardened["user"] == "bi_user"
    assert hardened["password"] == "s3cret"
    assert hardened["host"] == "warehouse.example.com"
    assert hardened["port"] == "5439"
    assert hardened["dbname"] == "analytics"


def test_the_connector_keeps_the_dsn_it_was_given():
    """Hardening happens at connect time. `self.dsn` is what error messages and
    the manifest describe, and reporting a DSN nobody wrote sends a reader
    hunting for a config file that does not exist."""
    from aid.db.postgres import PostgresConnector

    original = "postgresql://u:p@warehouse.example.com/analytics"
    assert PostgresConnector(dsn=original).dsn == original
