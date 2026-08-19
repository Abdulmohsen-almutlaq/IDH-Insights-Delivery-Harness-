"""Schema profiling — what can be PROVEN about a database, without a model.

This module answers, in SQL, the questions that decide whether an analysis will
be correct:

  * Does a candidate grain actually hold, over every row?
  * When two tables share a key, does joining them FAN OUT?
  * Is a numeric column a real measure, or a ratio that must never be summed?

None of that is a judgement call, so none of it is left to a model. The model's
job (in `aid/describe.py`) is to propose meanings and candidate keys; this
module's job is to prove or kill them.

The distinction is carried all the way to the output: every fact is labelled
PROVEN, SAMPLED or GUESSED, so a human reviewing a generated semantics file
knows exactly which lines actually need their attention.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

import psycopg
from psycopg import sql

from aid import workspace

REPO = Path(__file__).resolve().parent.parent
CATALOG_PATH = workspace.catalog_path()

# Above this many rows, exact count(DISTINCT) stops being free. Past it we
# profile a sample and label the result SAMPLED — never PROVEN.
EXACT_PROFILE_MAX_ROWS = 2_000_000

# Categorical columns get a value distribution; high-cardinality ones do not.
TOPK_MAX_CARDINALITY = 25
TOPK_LIMIT = 10

NUMERIC_TYPES = {
    "smallint", "integer", "bigint", "numeric", "decimal",
    "real", "double precision", "money",
}
TEMPORAL_TYPES = {
    "date", "timestamp without time zone", "timestamp with time zone",
    "time without time zone", "time with time zone",
}


# --------------------------------------------------------------------------
# shapes
# --------------------------------------------------------------------------


@dataclass
class ColumnProfile:
    name: str
    type: str
    nullable: bool
    null_count: int = 0
    null_rate: float = 0.0
    n_distinct: int = 0
    is_unique: bool = False          # distinct == rows and no nulls
    min: str | None = None
    max: str | None = None
    top_k: dict[str, int] | None = None
    bounded_unit_interval: bool = False   # every value in [0,1] — rate-shaped
    ratio_of: tuple[str, str] | None = None   # proven to equal a/b

    @property
    def is_numeric(self) -> bool:
        return self.type in NUMERIC_TYPES

    @property
    def is_temporal(self) -> bool:
        return self.type in TEMPORAL_TYPES

    def never_sum_reason(self) -> str | None:
        """Why this column must not be summed, if it must not be. PROVEN only."""
        if self.ratio_of:
            a, b = self.ratio_of
            # SAMPLED, not PROVEN: `prove_ratio` tests 5,000 rows, not all of
            # them. The distinction is not pedantry — anything that decides to
            # trust a basis string reads that first word, and a sampled result
            # labelled PROVEN is one that skips review it should have had.
            return f"SAMPLED ratio-shaped: equals {a} / {b} across sampled rows"
        if self.is_numeric and self.bounded_unit_interval and self.n_distinct > 10:
            return "PROVEN every value in [0,1] with >10 distinct values — a rate, not a measure"
        return self.coordinate_reason()

    def coordinate_reason(self) -> str | None:
        """Is this a position on the globe rather than a quantity? PROVEN.

        Summing latitude is meaningless in a way summing revenue is not, and no
        amount of reading the column name settles it — the ranges do. A float
        that never leaves ±90 (or ±180) across hundreds of thousands of
        distinct values is a coordinate; a measure that happened to fit would
        need every one of those values to land inside the bound by accident.

        Cardinality is part of the proof, not decoration. Without it a column
        holding only -1, 0 and 1 qualifies, and that is a flag, not a place.
        """
        if not self.is_numeric or self.min is None or self.max is None:
            return None
        if self.n_distinct <= 1_000:
            return None
        try:
            lo, hi = float(self.min), float(self.max)
        except (TypeError, ValueError):
            return None
        # Latitude first: its bound is the tighter one, so a column inside ±90
        # is reported as a latitude rather than as the longitude it also fits.
        for bound, axis in ((90.0, "latitude"), (180.0, "longitude")):
            if -bound <= lo and hi <= bound and (lo < 0 or hi > bound / 2):
                return (f"PROVEN geographic {axis}: {self.n_distinct:,} distinct values, all "
                        f"within ±{bound:g} ({lo:g}..{hi:g}). A coordinate is a position, "
                        f"not a quantity — summing it produces a point in the ocean.")
        return None

    def code_reason(self) -> str | None:
        """Is this a numeric CODE rather than a number? DERIVED, not proven.

        A postcode is stored as an integer and summing it is meaningless, but
        nothing in the data says so: the values are integers in a range, which
        is also what a real count looks like. What distinguishes them is that a
        code never starts at zero, never goes negative, and has far too many
        distinct values to be an ordinal.

        Deliberately DERIVED. It is the strongest thing available short of
        asking a person, and labelling it PROVEN would let it auto-promote on
        evidence that does not actually prove it.
        """
        if not self.is_numeric or self.min is None or self.max is None:
            return None
        if self.type not in {"smallint", "integer", "bigint"}:
            return None
        if self.n_distinct < 100:
            return None                      # an ordinal, handled elsewhere
        try:
            lo, hi = float(self.min), float(self.max)
        except (TypeError, ValueError):
            return None
        if lo <= 0:
            return None                      # a real count reaches zero
        if not any(tag in self.name.lower()
                   for tag in ("zip", "postcode", "postal", "prefix", "code", "_no")):
            return None
        return (f"DERIVED numeric code, not a measure: {self.n_distinct:,} distinct integers "
                f"spanning {lo:g}..{hi:g}, never zero or negative, and named like an "
                f"identifier. Summing a postcode has no meaning.")

    def measure_suspicion(self) -> str | None:
        """A reason to DOUBT this is a measure, where nothing can prove it either way.

        `payment_installments` is the motivating case: 24 distinct integers over
        103k rows. Summing it is not wrong the way summing a ratio is wrong — it
        is just meaningless, which no query can detect. So this is a hint FOR THE
        MODEL to weigh, deliberately not a proof, and it must never be presented
        as one.
        """
        if not self.is_numeric or self.is_unique or self.never_sum_reason():
            return None
        if self.n_distinct <= 30 and self.min is not None:
            try:
                lo, hi = float(self.min), float(self.max or 0)
            except (TypeError, ValueError):
                return None
            if lo >= 0 and hi <= 100 and float(hi - lo) < 200:
                return (f"SUSPECT ordinal/categorical, not a measure: only {self.n_distinct} "
                        f"distinct values spanning {self.min}..{self.max}. Summing a count or "
                        f"a code is meaningless. Judge from the column's purpose.")
        return None


@dataclass
class GrainProof:
    """The result of testing one candidate key set against every row."""

    keys: list[str]
    holds: bool
    total_rows: int
    duplicate_groups: int
    null_key_rows: int
    sampled: bool = False

    def label(self) -> str:
        return "SAMPLED" if self.sampled else "PROVEN"

    def explain(self) -> str:
        if self.holds:
            return (f"{self.label()} unique over {self.total_rows:,} rows "
                    f"(0 duplicate key groups, 0 NULL keys)")
        parts = []
        if self.duplicate_groups:
            parts.append(f"{self.duplicate_groups:,} duplicate key groups")
        if self.null_key_rows:
            parts.append(f"{self.null_key_rows:,} rows with NULL in the key")
        return f"{self.label()} NOT unique over {self.total_rows:,} rows: " + ", ".join(parts)


@dataclass
class JoinProof:
    """Cardinality of a shared key between two tables.

    `kind` is the thing that matters: MANY-TO-MANY means joining these two on
    this key multiplies every measure on both sides, silently, with a zero exit
    code. That is the failure this whole project exists to prevent, and here it
    is a fact rather than a hand-written warning someone had to think of.
    """

    left: str
    right: str
    key: str
    kind: str                    # ONE-TO-ONE | ONE-TO-MANY | MANY-TO-ONE | MANY-TO-MANY
    left_unique: bool
    right_unique: bool

    @property
    def fans_out(self) -> bool:
        return self.kind == "MANY-TO-MANY"

    def explain(self) -> str:
        if self.fans_out:
            return (f"PROVEN MANY-TO-MANY: `{self.key}` is non-unique in BOTH "
                    f"{self.left} and {self.right}. Joining them on it alone multiplies "
                    f"every measure on both sides. Aggregate one side to its own grain first.")
        return (f"PROVEN {self.kind}: `{self.key}` is "
                f"{'unique' if self.left_unique else 'non-unique'} in {self.left}, "
                f"{'unique' if self.right_unique else 'non-unique'} in {self.right}.")


@dataclass
class TableProfile:
    name: str
    row_count: int
    columns: list[ColumnProfile] = field(default_factory=list)
    sampled: bool = False
    has_semantics: bool = False

    def column(self, name: str) -> ColumnProfile | None:
        return next((c for c in self.columns if c.name == name), None)

    def unique_columns(self) -> list[str]:
        return [c.name for c in self.columns if c.is_unique]


@dataclass
class Catalog:
    generated_at: str
    dsn: str
    tables: list[TableProfile] = field(default_factory=list)
    joins: list[JoinProof] = field(default_factory=list)
    grains: dict[str, GrainProof] = field(default_factory=dict)
    orphan_semantics: list[str] = field(default_factory=list)   # yaml with no table

    def table(self, name: str) -> TableProfile | None:
        return next((t for t in self.tables if t.name == name), None)

    def fingerprint(self) -> str:
        """Changes when the schema changes, so a stale catalog is detectable."""
        import hashlib

        parts = sorted(f"{t.name}.{c.name}:{c.type}" for t in self.tables for c in t.columns)
        return hashlib.sha256("|".join(parts).encode()).hexdigest()[:16]

    def fanout_pairs(self) -> list[JoinProof]:
        return [j for j in self.joins if j.fans_out]

    def undocumented(self) -> list[str]:
        return [t.name for t in self.tables if not t.has_semantics]


# --------------------------------------------------------------------------
# provers — each answers one question definitively
# --------------------------------------------------------------------------


def prove_grain(conn: psycopg.Connection, table: str, keys: Iterable[str],
                total_rows: int | None = None) -> GrainProof:
    """Does one row = one unique combination of `keys`? Tested over every row.

    GROUP BY ... HAVING count(*) > 1 rather than count(DISTINCT (a, b)):
    a composite containing NULL compares as unknown, so NULL-bearing keys
    silently drop out of a DISTINCT count and a broken grain can appear to hold.
    """
    keys = list(keys)
    if not keys:
        return GrainProof(keys=[], holds=False, total_rows=0,
                          duplicate_groups=0, null_key_rows=0)

    ident = sql.Identifier(table)
    cols = sql.SQL(", ").join(sql.Identifier(k) for k in keys)

    with conn.cursor() as cur:
        if total_rows is None:
            cur.execute(sql.SQL("SELECT count(*) FROM {}").format(ident))
            total_rows = cur.fetchone()[0]
        if total_rows == 0:
            return GrainProof(keys=keys, holds=False, total_rows=0,
                              duplicate_groups=0, null_key_rows=0)

        cur.execute(sql.SQL(
            "SELECT count(*) FROM (SELECT 1 FROM {} GROUP BY {} HAVING count(*) > 1) d"
        ).format(ident, cols))
        duplicate_groups = cur.fetchone()[0]

        null_pred = sql.SQL(" OR ").join(
            sql.SQL("{} IS NULL").format(sql.Identifier(k)) for k in keys)
        cur.execute(sql.SQL("SELECT count(*) FROM {} WHERE {}").format(ident, null_pred))
        null_key_rows = cur.fetchone()[0]

    return GrainProof(
        keys=keys,
        holds=duplicate_groups == 0 and null_key_rows == 0,
        total_rows=total_rows,
        duplicate_groups=duplicate_groups,
        null_key_rows=null_key_rows,
    )


def prove_join(left: TableProfile, right: TableProfile, key: str) -> JoinProof | None:
    """Classify a shared key. Needs no query — uniqueness is already profiled."""
    lcol, rcol = left.column(key), right.column(key)
    if lcol is None or rcol is None:
        return None

    if lcol.is_unique and rcol.is_unique:
        kind = "ONE-TO-ONE"
    elif lcol.is_unique:
        kind = "ONE-TO-MANY"      # one left row, many right rows
    elif rcol.is_unique:
        kind = "MANY-TO-ONE"
    else:
        kind = "MANY-TO-MANY"     # the dangerous one

    return JoinProof(left=left.name, right=right.name, key=key, kind=kind,
                     left_unique=lcol.is_unique, right_unique=rcol.is_unique)


def prove_ratio(conn: psycopg.Connection, table: str, target: str,
                candidates: list[str], cardinality: dict[str, int] | None = None,
                sample: int = 5_000) -> tuple[str, str] | None:
    """Is `target` equal to a/b for some pair of the other numeric columns?

    A ratio that gets summed produces a number with no meaning that still
    reconciles against itself, so this is worth a few queries. Tested on a
    sample with a relative tolerance — exact float equality would never hold.

    **The cardinality guard is not optional.** In the triangle
    `revenue = qty * unit_price`, BOTH `qty = revenue/unit_price` and
    `unit_price = revenue/qty` hold arithmetically, so a naive test marks the
    legitimate additive `qty` as never-sum and blocks a valid measure. Division
    creates distinct values, so the derived column has at least as many as its
    operands; requiring that breaks the tie in the right direction.
    """
    others = [c for c in candidates if c != target]
    if len(others) < 2:
        return None

    card = cardinality or {}
    target_card = card.get(target)
    if target_card is not None and target_card < 50:
        return None   # too few distinct values to be a computed ratio

    ident = sql.Identifier(table)
    with conn.cursor() as cur:
        for numerator in others:
            for denominator in others:
                if numerator == denominator:
                    continue
                cur.execute(sql.SQL("""
                    SELECT count(*) FILTER (
                        WHERE abs({t} - ({n} / nullif({d}, 0))) > 0.01 * abs(nullif({t}, 0))
                    ), count(*)
                    FROM (SELECT {t}, {n}, {d} FROM {tbl}
                          WHERE {t} IS NOT NULL AND {n} IS NOT NULL
                            AND {d} IS NOT NULL AND {d} <> 0
                          LIMIT %s) s
                """).format(t=sql.Identifier(target), n=sql.Identifier(numerator),
                            d=sql.Identifier(denominator), tbl=ident), (sample,))
                mismatches, checked = cur.fetchone()
                if checked < 50 or mismatches:
                    continue
                # A quotient cannot have fewer distinct values than either
                # operand. Without this, `qty` "equals" revenue/unit_price.
                if target_card is not None:
                    ops = [card.get(numerator), card.get(denominator)]
                    if any(o is not None and target_card < o for o in ops):
                        continue
                return (numerator, denominator)
    return None


# --------------------------------------------------------------------------
# profiling
# --------------------------------------------------------------------------


def _profile_columns(conn: psycopg.Connection, table: str,
                     columns: list[dict[str, Any]], row_count: int) -> list[ColumnProfile]:
    """One aggregate query for every column's stats — a single table scan."""
    profiles = [ColumnProfile(name=c["name"], type=c["type"], nullable=c["nullable"])
                for c in columns]
    if row_count == 0 or not profiles:
        return profiles

    selects: list[sql.Composable] = []
    for col in profiles:
        c = sql.Identifier(col.name)
        selects.append(sql.SQL("count({}) ").format(c))
        selects.append(sql.SQL("count(DISTINCT {}) ").format(c))
        if col.is_numeric or col.is_temporal:
            selects.append(sql.SQL("min({})::text").format(c))
            selects.append(sql.SQL("max({})::text").format(c))
        else:
            selects.append(sql.SQL("NULL::text"))
            selects.append(sql.SQL("NULL::text"))

    with conn.cursor() as cur:
        cur.execute(sql.SQL("SELECT {} FROM {}").format(
            sql.SQL(", ").join(selects), sql.Identifier(table)))
        row = cur.fetchone()

    for i, col in enumerate(profiles):
        non_null, n_distinct, lo, hi = row[i * 4: i * 4 + 4]
        col.null_count = row_count - non_null
        col.null_rate = col.null_count / row_count
        col.n_distinct = n_distinct
        # Unique means a usable key: every row present AND all values distinct.
        col.is_unique = n_distinct == row_count and col.null_count == 0
        col.min, col.max = lo, hi
        if col.is_numeric and lo is not None and hi is not None:
            try:
                col.bounded_unit_interval = 0.0 <= float(lo) and float(hi) <= 1.0
            except (TypeError, ValueError):
                pass

    _add_top_k(conn, table, profiles)
    return profiles


def _add_top_k(conn: psycopg.Connection, table: str, profiles: list[ColumnProfile]) -> None:
    """Value distribution for genuinely categorical columns only."""
    for col in profiles:
        if col.is_numeric or col.is_temporal or not (0 < col.n_distinct <= TOPK_MAX_CARDINALITY):
            continue
        with conn.cursor() as cur:
            cur.execute(sql.SQL(
                "SELECT {c}::text, count(*) FROM {t} WHERE {c} IS NOT NULL "
                "GROUP BY 1 ORDER BY 2 DESC LIMIT %s"
            ).format(c=sql.Identifier(col.name), t=sql.Identifier(table)), (TOPK_LIMIT,))
            col.top_k = {str(v): int(n) for v, n in cur.fetchall()}


def build_catalog(connector: Any, semantics_dir: Path | None = None,
                  on_progress: Any = None) -> Catalog:
    """Profile every table, then prove every shared-key join between them.

    Loops the existing tested `list_tables()`/`describe_table()` path rather
    than adding a bulk method to the DbConnector port.
    """
    from aid.data import SEMANTICS_DIR

    semantics_dir = semantics_dir or SEMANTICS_DIR
    conn = connector.conn
    tables = connector.list_tables()

    profiles: list[TableProfile] = []
    single_key_grains: dict[str, GrainProof] = {}

    for name in tables:
        if on_progress:
            on_progress(name)
        described = connector.describe_table(name)
        with conn.cursor() as cur:
            cur.execute(sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(name)))
            row_count = cur.fetchone()[0]

        sampled = row_count > EXACT_PROFILE_MAX_ROWS
        columns = _profile_columns(conn, name, described["columns"], row_count)

        # Ratio detection over numeric columns — the never-sum proof.
        numerics = [c.name for c in columns if c.is_numeric]
        cardinality = {c.name: c.n_distinct for c in columns}
        if len(numerics) >= 3:
            for col in columns:
                if col.is_numeric and not col.is_unique:
                    col.ratio_of = prove_ratio(conn, name, col.name, numerics, cardinality)

        profile = TableProfile(
            name=name, row_count=row_count, columns=columns, sampled=sampled,
            has_semantics=(semantics_dir / f"{name}.yaml").exists(),
        )
        profiles.append(profile)

        # A single unique column is a free, already-proven grain.
        for unique in profile.unique_columns():
            single_key_grains.setdefault(name, GrainProof(
                keys=[unique], holds=True, total_rows=row_count,
                duplicate_groups=0, null_key_rows=0, sampled=sampled))

    joins = _prove_all_joins(profiles)

    declared = {p.stem for p in semantics_dir.glob("*.yaml") if not p.name.startswith("_")}
    orphans = sorted(declared - set(tables))

    return Catalog(
        generated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        dsn=f"{conn.info.host}:{conn.info.port}/{conn.info.dbname}",
        tables=profiles, joins=joins, grains=single_key_grains,
        orphan_semantics=orphans,
    )


def _prove_all_joins(profiles: list[TableProfile]) -> list[JoinProof]:
    """Every shared column name between two tables is a candidate join.

    Only keys that are unique on at least one side, or shared by name and
    plausibly an identifier, are worth reporting — otherwise every table
    sharing a `name` column looks joinable.
    """
    joins: list[JoinProof] = []
    for i, left in enumerate(profiles):
        for right in profiles[i + 1:]:
            shared = {c.name for c in left.columns} & {c.name for c in right.columns}
            for key in sorted(shared):
                lcol, rcol = left.column(key), right.column(key)
                if lcol is None or rcol is None:
                    continue
                # Identifier-ish: unique somewhere, or high cardinality on both.
                identifier_like = (
                    lcol.is_unique or rcol.is_unique
                    or (lcol.n_distinct > 1 and rcol.n_distinct > 1
                        and key.endswith(("_id", "_key", "_code", "_no")))
                )
                if not identifier_like:
                    continue
                proof = prove_join(left, right, key)
                if proof:
                    joins.append(proof)
    return joins


# --------------------------------------------------------------------------
# persistence
# --------------------------------------------------------------------------


def save_catalog(catalog: Catalog, path: Path | None = None) -> Path:
    """Atomic write — a half-written catalog is worse than none."""
    path = path or CATALOG_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = asdict(catalog)
    payload["fingerprint"] = catalog.fingerprint()
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    tmp.replace(path)
    return path


def load_catalog(path: Path | None = None) -> Catalog | None:
    path = path or CATALOG_PATH
    if not path.is_file():
        return None
    raw = json.loads(path.read_text(encoding="utf-8"))
    tables = [
        TableProfile(
            name=t["name"], row_count=t["row_count"], sampled=t.get("sampled", False),
            has_semantics=t.get("has_semantics", False),
            columns=[ColumnProfile(**{**c, "ratio_of": tuple(c["ratio_of"])
                                      if c.get("ratio_of") else None})
                     for c in t["columns"]],
        )
        for t in raw["tables"]
    ]
    return Catalog(
        generated_at=raw["generated_at"], dsn=raw["dsn"], tables=tables,
        joins=[JoinProof(**j) for j in raw.get("joins", [])],
        grains={k: GrainProof(**v) for k, v in raw.get("grains", {}).items()},
        orphan_semantics=raw.get("orphan_semantics", []),
    )


def summary_line(table: TableProfile, catalog: Catalog) -> str:
    """One compact line per table — the retrieval prompt's cacheable prefix."""
    grain = catalog.grains.get(table.name)
    grain_txt = f"key={'+'.join(grain.keys)}" if grain else "key=unknown"
    measures = [c.name for c in table.columns
                if c.is_numeric and not c.is_unique and not c.never_sum_reason()][:4]
    times = [c.name for c in table.columns if c.is_temporal][:2]
    bits = [f"{table.row_count:,} rows", grain_txt]
    if measures:
        bits.append(f"numeric={','.join(measures)}")
    if times:
        bits.append(f"time={','.join(times)}")
    if not table.has_semantics:
        bits.append("NO SEMANTICS")
    return f"{table.name}\t{' | '.join(bits)}"
