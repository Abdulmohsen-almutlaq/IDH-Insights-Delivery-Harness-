"""Postgres adapter for the DbConnector port.

Runs OUTSIDE the sandbox. This is the only component that touches the
warehouse, and it is the last one to: after `extract_to_parquet` returns, the
run is airgapped and works purely from the hashed Parquet file.

Safety is layered, strongest first:
  1. **The database role.** `aid_reader` has SELECT on public and CREATE on
     `aid_scratch` only, plus a server-side statement_timeout. No prompt and no
     SQL parser is involved. See docker/init/01_roles.sql.
  2. **The validate_sql gate.** Rejects anything but a single SELECT.
  3. **This class.** Wraps the agent's SELECT in CREATE VIEW itself, so the
     agent never emits DDL text at all.
  4. **The connection string** (`harden_dsn`). Layer 1 is bootstrap SQL that
     only ever runs against the local Docker database, so the moment the DSN
     points at a customer's warehouse the timeout is simply gone — and nothing
     says so. These are the guards that must travel with the client.

Optimizations applied on extraction:
  * server-side named cursor with itersize — the result set stays in Postgres,
    not in Python memory
  * pyarrow RecordBatch -> ParquetWriter in chunks — constant memory regardless
    of row count
  * ZSTD compression — ~2x smaller than snappy at similar speed, and the file
    gets hashed and kept for replay
  * max_rows enforced while streaming, so an unexpectedly huge result is cut
    off rather than OOMing the host
"""

from __future__ import annotations

import io
import os
from pathlib import Path
from typing import Any

import psycopg
import pyarrow as pa
import pyarrow.parquet as pq
from psycopg import postgres, sql

from aid.data import load_semantics

DEFAULT_DSN = "postgresql://aid_reader:aid_reader_dev_only@localhost:55432/aid"

# Hosts where an unencrypted connection never leaves the machine. Everything
# else is "somewhere on a network" and gets TLS required by default.
# `host.docker.internal` is the Docker Desktop loopback back to this same host,
# so it belongs here despite looking like a hostname; an empty host is a Unix
# socket, which is local by construction.
LOCAL_HOSTS = {"", "localhost", "127.0.0.1", "::1", "host.docker.internal"}

# Matches the server-side value in docker/init/01_roles.sql, deliberately. A
# client-side `-c statement_timeout` OVERRIDES the role's setting, so a larger
# default here would quietly widen the local guard while claiming to add one.
DEFAULT_STATEMENT_TIMEOUT = "30s"

# A dead host should fail in seconds. libpq's default is to wait on the OS,
# which on a dropped packet can be minutes with nothing on screen.
DEFAULT_CONNECT_TIMEOUT = "10"

# Where the source tables live. `public` is Postgres' own default and is right
# for the bundled demo, but a warehouse rarely uses it — dbt, Fivetran and
# friends all land data in a named schema.
DEFAULT_SOURCE_SCHEMA = "public"


def source_schema_from_env() -> str:
    """The schema holding the tables to analyse.

    Read in one place — `PostgresConnector.__init__` — and passed down from
    there. Resolving it independently in `harden_dsn` would let an explicit
    `source_schema=` argument introspect one schema while the connection's
    `search_path` pointed at another, which is the same split-brain this
    setting exists to remove.
    """
    return (os.environ.get("AID_DB_SCHEMA") or "").strip() or DEFAULT_SOURCE_SCHEMA


def _quoted_schema(name: str) -> str:
    """Quote a schema name for `search_path`.

    Unquoted, Postgres case-folds it: a `search_path` of `Analytics` resolves to
    `analytics`. Introspection would then read one schema — `information_schema`
    compares the text and does not fold — while unqualified analysis SQL read
    another, and both would succeed. Two schemas holding same-named tables is
    exactly how that ends in numbers from the wrong one.

    libpq splits `options` on whitespace and treats backslash as an escape, so a
    name containing either cannot survive the round trip. That is a config error
    worth stating rather than mangling.
    """
    if any(c.isspace() for c in name) or "\\" in name:
        raise ValueError(
            f"schema name {name!r} contains whitespace or a backslash. Postgres "
            f"allows it, but it cannot be passed through the libpq connection "
            f"`options` string. Qualify the tables differently, or rename the schema."
        )
    return '"' + name.replace('"', '""') + '"'


def harden_dsn(dsn: str, search_path: str | None = None) -> str:
    """Apply the guards that must live on the client, not on the server.

    Three of them, each filling a hole that only opens once the database is
    somewhere else:

    * **statement_timeout** — set on the `aid_reader` ROLE by
      docker/init/01_roles.sql, which runs only when the local Docker Postgres
      first initialises. A customer's warehouse never executed that file, so the
      cap does not exist there. Profiling runs `count(DISTINCT)` per column, and
      that is precisely the query you do not want unbounded on someone else's
      production replica.
    * **sslmode** — libpq defaults to `prefer`, which silently falls back to
      plaintext when the server declines TLS. Over the internet that is a
      credential and a table of company data in the clear.
    * **connect_timeout** — so an unreachable host is an error, not a hang.

    `search_path` is the fourth, and it is not a guard: the analysis SQL names
    tables unqualified, so a source schema that is not on the path resolves to
    nothing. It is passed in rather than read from the environment here, so the
    schema this connection searches is always the one its connector introspects.

    Anything already stated in the DSN wins, always. The point is to fill
    absences, never to overrule a deliberate choice — a customer who must use
    `sslmode=verify-full` with a CA bundle, or who has a read replica that
    genuinely needs a 5-minute timeout, has said so and is not second-guessed.

    TLS is required only for non-local hosts. Requiring it everywhere would
    break the bundled docker-compose Postgres, which serves no certificate, and
    a guard that forces everyone to disable it is a guard nobody runs.
    """
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    params = {k: v for k, v in conninfo_to_dict(dsn).items() if v is not None}
    host = str(params.get("host") or "").strip().lower()

    params.setdefault("connect_timeout",
                      os.environ.get("AID_DB_CONNECT_TIMEOUT") or DEFAULT_CONNECT_TIMEOUT)

    sslmode = os.environ.get("AID_DB_SSLMODE")
    if not sslmode and host not in LOCAL_HOSTS:
        sslmode = "require"
    if sslmode:
        params.setdefault("sslmode", sslmode)

    timeout = os.environ.get("AID_DB_STATEMENT_TIMEOUT")
    if timeout is None:
        timeout = DEFAULT_STATEMENT_TIMEOUT
    options = str(params.get("options") or "")
    # An explicit statement_timeout in `options` is the caller's decision and is
    # left alone; appending a second `-c` would silently win by being last.
    if timeout and "statement_timeout" not in options:
        options = f"{options} -c statement_timeout={timeout}".strip()

    # `, public` deliberately kept on the tail: extensions, types and helper
    # functions habitually live there even when no table does, and dropping it
    # breaks them for every schema except public itself.
    if search_path and "search_path" not in options:
        wanted = _quoted_schema(search_path)
        if search_path != DEFAULT_SOURCE_SCHEMA:
            wanted = f"{wanted},{DEFAULT_SOURCE_SCHEMA}"
        options = f"{options} -c search_path={wanted}".strip()

    if options:
        params["options"] = options

    return make_conninfo(**params)

# Rows pulled from the server per round trip. Larger = fewer round trips but
# more memory per batch; 50k of ~10 narrow columns is a few MB.
FETCH_BATCH = 50_000

# Postgres type name -> Arrow type. Derived from the cursor description so the
# Parquet schema is declared once, up front.
#
# The alternative — letting pyarrow infer per batch — breaks on a column whose
# first batch is entirely NULL: it infers `null` type, and the next batch with
# real values fails the writer's schema check. Inference also cannot see a
# NUMERIC's scale.
_PG_TO_ARROW: dict[str, pa.DataType] = {
    "bool": pa.bool_(),
    "int2": pa.int16(),
    "int4": pa.int32(),
    "int8": pa.int64(),
    "float4": pa.float32(),
    "float8": pa.float64(),
    "date": pa.date32(),
    "timestamp": pa.timestamp("us"),
    "timestamptz": pa.timestamp("us", tz="UTC"),
    "time": pa.time64("us"),
    "bytea": pa.binary(),
    "uuid": pa.string(),
    "json": pa.string(),
    "jsonb": pa.string(),
}


# Postgres types psycopg already hands back as `str`; anything else falling
# through to the string fallback needs an explicit str() on the way out.
_TEXTUAL = {"text", "varchar", "bpchar", "name", "char", "uuid", "json", "jsonb"}


def _pg_type_name(column: Any) -> str | None:
    info = postgres.types.get(column.type_code)
    return info.name if info is not None else None


def _arrow_type(column: Any) -> pa.DataType:
    """Map one psycopg Column to an Arrow type."""
    name = _pg_type_name(column)

    if name == "numeric":
        # A declared NUMERIC(p,s) — money columns — keeps exact decimal
        # semantics. Aggregates (SUM, AVG) come back with no modifier, where
        # float64 is well inside a 0.001 tolerance and is what every analysis
        # library coerces to anyway.
        if column.precision and column.scale is not None:
            return pa.decimal128(column.precision, column.scale)
        return pa.float64()
    return _PG_TO_ARROW.get(name, pa.string())


def _ident(qualified: str, default_schema: str) -> sql.Composed:
    """Quote a possibly schema-qualified name.

    Must be used on every path that names the view. Quoting it in CREATE and
    interpolating it raw in SELECT means Postgres folds the raw one to
    lowercase, and a run_id containing an uppercase character (a timestamp's
    `T`/`Z`) then fails to resolve.
    """
    schema, _, bare = qualified.rpartition(".")
    return sql.SQL("{}.{}").format(sql.Identifier(schema or default_schema), sql.Identifier(bare))


def _converter(column: Any, arrow_type: pa.DataType):
    """Return a value converter for this column, or None to pass through.

    pyarrow will not silently coerce a `Decimal` into a float64 array, so an
    unmodified NUMERIC (any aggregate) has to be converted explicitly.
    """
    name = _pg_type_name(column)
    if name == "numeric" and pa.types.is_floating(arrow_type):
        return lambda v: None if v is None else float(v)
    if pa.types.is_string(arrow_type) and name not in _TEXTUAL:
        return lambda v: None if v is None else str(v)
    return None


class PostgresConnector:
    """Implements the DbConnector protocol against a Postgres instance."""

    def __init__(self, dsn: str | None = None, scratch_schema: str = "aid_scratch",
                 source_schema: str | None = None):
        self.dsn = dsn or os.environ.get("AID_DB_DSN", DEFAULT_DSN)
        self.scratch_schema = scratch_schema
        # None means "whatever AID_DB_SCHEMA says"; an explicit argument is a
        # caller who knows better and is not overruled by the environment.
        self.source_schema = source_schema or source_schema_from_env()
        self._conn: psycopg.Connection | None = None

    # -- connection ---------------------------------------------------------

    @property
    def conn(self) -> psycopg.Connection:
        if self._conn is None or self._conn.closed:
            # Hardened at connect time rather than in __init__ so `self.dsn`
            # stays the string the caller passed. It is what error messages and
            # the run manifest describe, and reporting a DSN nobody wrote sends
            # a reader hunting for a config file that does not exist.
            self._conn = psycopg.connect(
                harden_dsn(self.dsn, search_path=self.source_schema), autocommit=True)
        return self._conn

    def close(self) -> None:
        if self._conn is not None and not self._conn.closed:
            self._conn.close()
        self._conn = None

    def __enter__(self) -> "PostgresConnector":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # -- introspection ------------------------------------------------------

    def list_tables(self) -> list[str]:
        """Base tables and views alike. A raw table with no provable grain
        (duplicate rows, no natural key) is otherwise a permanent dead end —
        `assert_semantics` will keep rejecting it forever, no matter how the
        semantics draft is worded, because the duplicates are real. The only
        fix is a deduplicating or de-fanned-out VIEW with a grain that does
        hold, defined once by a human with schema-write access; this is what
        lets the harness discover and describe it exactly like a base table
        once it exists, with no special case anywhere downstream."""
        with self.conn.cursor() as cur:
            cur.execute(
                """
                SELECT table_name
                FROM information_schema.tables
                WHERE table_schema = %s AND table_type IN ('BASE TABLE', 'VIEW')
                ORDER BY table_name
                """,
                (self.source_schema,),
            )
            return [r[0] for r in cur.fetchall()]

    def describe_table(self, name: str) -> dict[str, Any]:
        """Schema, row estimate, and — the part that matters — the semantics YAML.

        Row count comes from pg_class.reltuples (an estimate maintained by
        ANALYZE) rather than count(*), because the planner does not need to
        scan 100k rows to tell the agent 'this table is large'.
        """
        with self.conn.cursor() as cur:
            cur.execute(
                """
                SELECT column_name, data_type, is_nullable
                FROM information_schema.columns
                WHERE table_schema = %s AND table_name = %s
                ORDER BY ordinal_position
                """,
                (self.source_schema, name),
            )
            columns = [
                {"name": c, "type": t, "nullable": n == "YES"} for c, t, n in cur.fetchall()
            ]
            # Not `to_regclass('schema.table')`: that argument is parsed as an
            # SQL identifier, so an unquoted mixed-case schema folds to
            # lowercase and resolves to NULL — an unexplained `approx_rows: None`
            # rather than an error. Joining the catalogs compares the text.
            cur.execute(
                """
                SELECT c.reltuples::bigint
                FROM pg_class c
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = %s AND c.relname = %s
                """,
                (self.source_schema, name),
            )
            row = cur.fetchone()
            approx_rows = int(row[0]) if row and row[0] and row[0] > 0 else None

        try:
            semantics = load_semantics(name)
        except FileNotFoundError:
            # A table with no declared grain must be visible but clearly unusable.
            semantics = {
                "_error": f"no semantics declared for '{name}'. Do not query it: "
                          f"its grain is unknown, so any aggregate over it is unverifiable."
            }

        return {"table": name, "approx_rows": approx_rows,
                "columns": columns, "semantics": semantics}

    # -- extraction ---------------------------------------------------------

    def create_view(self, view_name: str, select_sql: str) -> None:
        """Wrap the agent's validated SELECT in a scratch view.

        The agent never writes DDL — this method is the only place CREATE VIEW
        appears, and the role can only create inside aid_scratch anyway.
        """
        schema, _, _bare = view_name.rpartition(".")
        if (schema or self.scratch_schema) != self.scratch_schema:
            raise ValueError(
                f"refusing to create a view outside {self.scratch_schema}: got '{view_name}'"
            )
        ident = _ident(view_name, self.scratch_schema)
        with self.conn.cursor() as cur:
            cur.execute(sql.SQL("DROP VIEW IF EXISTS {}").format(ident))
            # select_sql has already passed the validate_sql gate: single SELECT,
            # no DDL/DML nodes, only watch-declared tables.
            cur.execute(sql.SQL("CREATE VIEW {} AS {}").format(ident, sql.SQL(select_sql)))

    def _extract_source(self, view_name: str) -> sql.Composable:
        """What `SELECT * FROM ...` reads. The seam a read-only connector moves.

        Quoted, never interpolated raw — see `_ident`. Overriding this is all it
        takes to extract without creating anything, so the streaming, the type
        mapping and the row cap below are shared rather than reimplemented.
        """
        return _ident(view_name, self.scratch_schema)

    def extract_to_bytes(self, view_name: str, max_rows: int) -> tuple[bytes, int]:
        """Select the view into Parquet bytes. Returns (bytes, rows written).

        This is the airgap boundary, and it is the only method the run path
        uses: the extract is never written to disk, so there is no path to hand
        back. `extract_to_parquet` below is the same call with a file on the
        end, kept for tooling that genuinely wants a file.
        """
        buffer = io.BytesIO()
        written = self._extract_to_sink(view_name, buffer, max_rows)
        return buffer.getvalue(), written

    def extract_to_parquet(self, view_name: str, dest: Path, max_rows: int) -> int:
        """Same extract, spilled to `dest`. Returns rows written.

        Not on the run path — a run holds its extract in memory. This exists
        for the local dev sandbox, which executes real subprocesses and so
        needs a real file, and for tests that assert on Parquet output.
        """
        dest.parent.mkdir(parents=True, exist_ok=True)
        with dest.open("wb") as fh:
            return self._extract_to_sink(view_name, fh, max_rows)

    def _extract_to_sink(self, view_name: str, sink: Any, max_rows: int) -> int:
        """Stream the view into any writable binary sink. Returns rows written.

        A server-side cursor keeps the result set in Postgres and pulls it in
        batches, so peak memory during the read is one batch. The finished
        Parquet is another matter: an in-memory extract is resident in full,
        which is what `max_extract_rows` is now also protecting.
        """
        written = 0
        writer: pq.ParquetWriter | None = None

        # A named cursor is server-side, and DECLARE CURSOR is only legal inside
        # a transaction block. The connection is autocommit, so open one
        # explicitly rather than relying on an implicit BEGIN.
        with self.conn.transaction(), self.conn.cursor(name="aid_extract") as cur:
            cur.itersize = FETCH_BATCH
            cur.execute(sql.SQL("SELECT * FROM {}").format(self._extract_source(view_name)))
            column_names = [d.name for d in cur.description]
            arrow_types = [_arrow_type(d) for d in cur.description]
            schema = pa.schema(list(zip(column_names, arrow_types)))
            converters = [_converter(d, t) for d, t in zip(cur.description, arrow_types)]

            try:
                while True:
                    remaining = max_rows - written
                    if remaining <= 0:
                        raise RuntimeError(
                            f"extract exceeded max_extract_rows ({max_rows:,}). "
                            f"Aggregate in SQL instead of pulling raw rows."
                        )
                    rows = cur.fetchmany(min(FETCH_BATCH, remaining))
                    if not rows:
                        break
                    data = {}
                    for i, name in enumerate(column_names):
                        values = [r[i] for r in rows]
                        convert = converters[i]
                        data[name] = [convert(v) for v in values] if convert else values
                    batch = pa.RecordBatch.from_pydict(data, schema=schema)
                    if writer is None:
                        writer = pq.ParquetWriter(sink, schema, compression="zstd")
                    writer.write_batch(batch)
                    written += len(rows)
            finally:
                if writer is not None:
                    writer.close()

        if writer is None:
            # Empty result: still emit valid, schema-bearing Parquet so downstream
            # nodes read an empty frame with the right columns rather than
            # crashing on zero bytes.
            pq.write_table(pa.table({f.name: pa.array([], type=f.type) for f in schema},
                                    schema=schema), sink, compression="zstd")

        return written

    def drop_view(self, view_name: str) -> None:
        with self.conn.cursor() as cur:
            cur.execute(sql.SQL("DROP VIEW IF EXISTS {}").format(
                _ident(view_name, self.scratch_schema)))


# --------------------------------------------------------------------------
# read-only warehouses
# --------------------------------------------------------------------------


class ReadOnlyPostgresConnector(PostgresConnector):
    """For a connection with no CREATE privilege anywhere.

    The scratch view was never load-bearing. What makes a run reproducible is
    the Parquet extract and its sha256; the view is one way of naming the SELECT
    that produced them, and it costs a DDL grant that a read replica, a
    vendor-issued DSN or a locked-down BI role will not give you.

    So this keeps the SELECT in memory and inlines it as a derived table. The
    streaming cursor, the Arrow type mapping, the NUMERIC handling and the
    `max_rows` guard are inherited unchanged — the only difference between the
    two connectors is which FROM clause the extract reads.

    What is lost: nothing downstream. `manifest.view_sql` already records the
    SQL verbatim, and `validate_sql` has already rejected anything that is not a
    single SELECT before this class ever sees it. What is gained: the run needs
    SELECT and nothing else.
    """

    # Not a schema — no object is created anywhere. It labels the manifest and
    # the brief so an operator debugging a run does not go looking in the
    # database for a view that never existed. Kept to [A-Za-z0-9_.] because
    # `attested_ids` builds `manifest:<view_name>:<stat>` and `MANIFEST_ID_RE`
    # would reject anything else — the model could then cite no profile figure
    # at all.
    INLINE_SCHEMA = "inline"

    def __init__(self, dsn: str | None = None, source_schema: str | None = None):
        super().__init__(dsn=dsn, scratch_schema=self.INLINE_SCHEMA,
                         source_schema=source_schema)
        self._inline: dict[str, str] = {}

    def create_view(self, view_name: str, select_sql: str) -> None:
        """Remember the SELECT instead of creating anything."""
        self._inline[view_name] = select_sql

    def drop_view(self, view_name: str) -> None:
        """Forget it. There is nothing in the database to clean up."""
        self._inline.pop(view_name, None)

    def _extract_source(self, view_name: str) -> sql.Composable:
        try:
            select_sql = self._inline[view_name]
        except KeyError:
            raise RuntimeError(
                f"no SQL registered for '{view_name}'. This connector holds the "
                f"SELECT in memory, so create_view must be called on the same "
                f"instance that extracts."
            ) from None
        # Postgres requires an alias on a derived table; `FROM (SELECT ...)`
        # alone is a syntax error.
        return sql.SQL("({}) AS aid_src").format(sql.SQL(select_sql))
