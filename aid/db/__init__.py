"""Database adapters implementing the DbConnector port."""

import os

from aid.db.postgres import (
    DEFAULT_SOURCE_SCHEMA,
    PostgresConnector,
    ReadOnlyPostgresConnector,
    source_schema_from_env,
)

__all__ = ["DEFAULT_SOURCE_SCHEMA", "PostgresConnector", "ReadOnlyPostgresConnector",
           "make_connector", "source_schema_from_env"]


def make_connector(dsn: str | None = None, profile: str | None = None):
    """The connector a run should use.

    Three sources, in order: an explicit `dsn`, a named connection profile
    (`profile`, else `AID_PROFILE`), then `AID_DB_DSN`. A profile keeps its
    credential encrypted at rest and carries its own read-only flag — see
    `aid/secrets.py`.

    Read-only matters when the DSN points at anything that will not grant
    CREATE — a read replica, a vendor-issued connection, a locked BI role. The
    run then needs SELECT and nothing else; see `ReadOnlyPostgresConnector` for
    what changes (one FROM clause) and what does not (everything downstream).
    """
    if dsn is not None:
        # An explicit DSN is the caller overriding everything, so the profile's
        # read-only flag would be describing a different database. Fall back to
        # the env var, which is what that DSN was paired with before profiles
        # existed.
        readonly = os.environ.get("AID_DB_READONLY", "").strip().lower() in {
            "1", "true", "yes", "on"}
    else:
        from aid.secrets import resolve_dsn

        dsn, readonly = resolve_dsn(profile)

    return ReadOnlyPostgresConnector(dsn=dsn) if readonly else PostgresConnector(dsn=dsn)
