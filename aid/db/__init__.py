"""Database adapters implementing the DbConnector port."""

import os

from aid.db.postgres import PostgresConnector, ReadOnlyPostgresConnector

__all__ = ["PostgresConnector", "ReadOnlyPostgresConnector", "make_connector"]


def make_connector(dsn: str | None = None):
    """The connector a run should use, per `AID_DB_READONLY`.

    Set it when the DSN points at anything that will not grant CREATE — a read
    replica, a vendor-issued connection, a locked BI role. The run then needs
    SELECT and nothing else; see `ReadOnlyPostgresConnector` for what changes
    (one FROM clause) and what does not (everything downstream).
    """
    if os.environ.get("AID_DB_READONLY", "").strip().lower() in {"1", "true", "yes", "on"}:
        return ReadOnlyPostgresConnector(dsn=dsn)
    return PostgresConnector(dsn=dsn)
