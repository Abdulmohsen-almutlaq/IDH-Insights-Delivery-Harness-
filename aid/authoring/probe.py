"""Measure the data before choosing a threshold for it.

A threshold decides whether a finding reaches a human. Today every
generated threshold carries a `TODO(review)` because it was guessed — `render.py`
stamps one unconditionally, and it is the single most common unresolved item in
the review queue. A guessed threshold is not a small problem: too low and the watch
fires on noise until it is muted, too high and it never fires at all, and
neither failure announces itself.

Nothing about that guess needed to be a guess. The database can be asked.

This module runs two aggregates against the real table and reports:

  * **absolute scale** — what one group's measure total actually is per period,
    as percentiles. An absolute threshold is meaningless without it: is 25,000 a
    large number here, or a rounding error?
  * **period-over-period volatility** — the distribution of |relative change|
    between consecutive periods. This is the one that matters. A relative threshold
    set below typical churn fires forever; set at the 75th percentile of
    observed movement, three quarters of ordinary weeks stay quiet by
    construction.

**The SQL here is composed by this file, never written by a model.** Table and
column names arrive as `psycopg.sql.Identifier`, so the only thing a model can
influence is *which* column is measured, not what runs. That is why this step
needs no `validate_sql` gate: there is no model-authored SQL to validate.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Iterable

# Aggregating to a period is what makes "a change" definable at all. Weekly is
# the finest period a scheduled brief can report honestly — daily totals on most
# business measures are dominated by weekday seasonality, which would be
# measured as volatility and inflate every threshold derived from it.
PERIOD_SQL = {"week": "week", "month": "month"}
DEFAULT_PERIOD = "week"

# Below this many observations the percentiles describe the sample, not the
# business, and a threshold derived from them is a guess wearing a number's clothes.
MIN_OBSERVATIONS = 8

# Groups whose total is zero or negative cannot carry a relative change: the
# denominator is zero, and a percentage of nothing is not a fact.
RELATIVE_CHANGE_FLOOR_DENOMINATOR = 0.0

# How much room there must be between the median move and the largest before a
# threshold can sit between them. Compared as a fraction of the median rather than
# absolutely, because the moves are themselves fractions and their scale varies
# by orders of magnitude between measures. It is deliberately a real tolerance
# and not an exact `==`: twelve compounding 10% steps differ in the last bits of
# a float, so exact equality reports a perfectly flat series as having spread.
DEGENERATE_SPREAD = 1e-6


@dataclass
class Percentiles:
    """A distribution, reported at the points a threshold might be set."""

    p10: float
    p25: float
    p50: float
    p75: float
    p90: float
    minimum: float
    maximum: float

    def to_dict(self) -> dict[str, float]:
        return asdict(self)

    def bracket(self, value: float) -> str:
        """Where a proposed threshold falls in the observed data."""
        if value < self.minimum:
            return "below every observation"
        if value > self.maximum:
            return "above every observation"
        for name, edge in (("p10", self.p10), ("p25", self.p25), ("p50", self.p50),
                           ("p75", self.p75), ("p90", self.p90)):
            if value <= edge:
                return f"at or below the {name}"
        return "between the p90 and the maximum"


@dataclass
class MeasureProbe:
    """What the database says about the measure this watch will gate on."""

    table: str
    measure: str
    time_column: str
    dimension: str | None
    period: str

    observations: int = 0            # group-periods measured
    groups: int = 0
    periods: int = 0
    absolute: Percentiles | None = None       # per-group, per-period totals
    relative_change: Percentiles | None = None  # |pct change| between periods
    sql: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def degenerate(self) -> bool:
        """Every observed move is the same size, so no threshold can discriminate.

        When the median move equals the largest, a threshold at or below it fires
        every period and a threshold above it can never fire — there is no value in
        between. A gate asked to accept one would reject everything, and the
        loop feeding it corrections would burn every retry it has. That failure
        mode is worse than no gate, so it is detected here and reported as a
        limit of the measurement rather than as the model's mistake.
        """
        volatility = self.relative_change
        if volatility is None:
            return True
        room = volatility.maximum - volatility.p50
        return room <= abs(volatility.p50) * DEGENERATE_SPREAD

    @property
    def usable(self) -> bool:
        """Whether a threshold may be grounded in this. Explicitly not 'did it run'.

        A query that succeeds over six rows returns percentiles that are real
        numbers and worthless evidence, and nothing in the result distinguishes
        them from good ones. So the check lives here rather than being left to
        whoever reads the output.
        """
        return (self.observations >= MIN_OBSERVATIONS
                and self.absolute is not None
                and self.relative_change is not None
                and not self.degenerate)

    def to_dict(self) -> dict[str, Any]:
        return {
            "table": self.table, "measure": self.measure,
            "time_column": self.time_column, "dimension": self.dimension,
            "period": self.period, "observations": self.observations,
            "groups": self.groups, "periods": self.periods,
            "absolute": self.absolute.to_dict() if self.absolute else None,
            "relative_change": (self.relative_change.to_dict()
                                if self.relative_change else None),
            "usable": self.usable, "notes": list(self.notes),
        }


# --------------------------------------------------------------------------
# the queries
# --------------------------------------------------------------------------


def _percentiles(values: list[float]) -> Percentiles | None:
    """Computed here rather than in SQL so the same code serves every dialect
    and so the tests can check the arithmetic without a database."""
    if not values:
        return None
    ordered = sorted(values)

    def at(fraction: float) -> float:
        if len(ordered) == 1:
            return ordered[0]
        position = fraction * (len(ordered) - 1)
        low = int(position)
        high = min(low + 1, len(ordered) - 1)
        weight = position - low
        return ordered[low] * (1 - weight) + ordered[high] * weight

    return Percentiles(p10=at(0.10), p25=at(0.25), p50=at(0.50), p75=at(0.75),
                       p90=at(0.90), minimum=ordered[0], maximum=ordered[-1])


def _relative_changes(rows: Iterable[tuple[Any, Any, float]]) -> list[float]:
    """|period-over-period relative change|, per group, in observation order.

    Groups are tracked separately: chaining across a group boundary would
    compare EMEA's last week to APAC's first and record the difference between
    two unrelated series as volatility.
    """
    series: dict[Any, list[tuple[Any, float]]] = {}
    for group, period, total in rows:
        series.setdefault(group, []).append((period, float(total)))

    changes: list[float] = []
    for points in series.values():
        points.sort(key=lambda p: p[0])
        for (_, previous), (_, current) in zip(points, points[1:]):
            if previous <= RELATIVE_CHANGE_FLOOR_DENOMINATOR:
                continue
            changes.append(abs(current - previous) / previous)
    return changes


def probe_measure(conn: Any, table: str, measure: str, time_column: str, *,
                  dimension: str | None = None, period: str = DEFAULT_PERIOD,
                  schema: str | None = None) -> MeasureProbe:
    """Aggregate the measure by period (and dimension) and describe the result.

    One query, not two. The absolute distribution and the volatility
    distribution are both derived from the same group-period totals, so
    computing them separately would risk describing two different populations —
    and would double the cost of a step that runs on every click.
    """
    from psycopg import sql

    from aid.db import source_schema_from_env

    # None rather than "public": the probe qualifies the table itself, so a
    # default that ignores AID_DB_SCHEMA would look in a schema the rest of
    # the system does not read.
    schema = schema or source_schema_from_env()

    if period not in PERIOD_SQL:
        raise ValueError(f"period must be one of {sorted(PERIOD_SQL)}, got {period!r}")

    probe = MeasureProbe(table=table, measure=measure, time_column=time_column,
                         dimension=dimension, period=period)

    bucket = sql.SQL("date_trunc({unit}, {col}::timestamp)").format(
        unit=sql.Literal(PERIOD_SQL[period]), col=sql.Identifier(time_column))
    group_expr = (sql.Identifier(dimension) if dimension
                  else sql.SQL("{}").format(sql.Literal("__all__")))

    query = sql.SQL(
        "SELECT {group} AS grp, {bucket} AS period, "
        "SUM({measure})::double precision AS total "
        "FROM {table} "
        "WHERE {time_col} IS NOT NULL AND {measure} IS NOT NULL "
        "GROUP BY 1, 2 "
        "HAVING SUM({measure}) IS NOT NULL "
        "ORDER BY 1, 2"
    ).format(
        group=group_expr, bucket=bucket, measure=sql.Identifier(measure),
        table=sql.Identifier(schema, table), time_col=sql.Identifier(time_column),
    )

    with conn.cursor() as cur:
        probe.sql.append(query.as_string(conn))
        cur.execute(query)
        rows = [(r[0], r[1], float(r[2])) for r in cur.fetchall() if r[2] is not None]

    if not rows:
        # An empty table and a fully-NULL column are different problems with
        # different fixes — "seed the database" versus "pick another column" —
        # and reporting them as one sends the reader to the wrong one.
        with conn.cursor() as cur:
            cur.execute(sql.SQL("SELECT count(*) FROM {}").format(
                sql.Identifier(schema, table)))
            total = int(cur.fetchone()[0])
        probe.notes.append(
            f"{table} is empty — nothing to measure"
            if total == 0 else
            f"{total:,} rows in {table}, but none with both {measure} and "
            f"{time_column} non-NULL. Nothing can be grounded in this.")
        return probe

    totals = [total for _, _, total in rows]
    probe.observations = len(rows)
    probe.groups = len({group for group, _, _ in rows})
    probe.periods = len({bucket for _, bucket, _ in rows})
    probe.absolute = _percentiles(totals)
    probe.relative_change = _percentiles(_relative_changes(rows))

    if probe.relative_change is None:
        probe.notes.append(
            "no period-over-period comparison was possible — every group has a "
            "single period, or every prior total was zero.")
    elif probe.degenerate:
        probe.notes.append(
            f"every period-over-period move is the same size "
            f"({probe.relative_change.p50:.4f}); no threshold sits between firing "
            f"always and never firing, so one cannot be grounded here.")
    if probe.observations < MIN_OBSERVATIONS:
        probe.notes.append(
            f"only {probe.observations} group-period(s) measured; below "
            f"{MIN_OBSERVATIONS} the percentiles describe the sample, not the business.")
    return probe
