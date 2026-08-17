"""Catalog in, clickable watch proposals out. No model, no tokens, no database.

This is the button layer. It reads `catalog/schema.json` — already PROVEN by
`aid/catalog.py` — and answers one question per candidate: *is there enough
here to ask this kind of question at all?*

Deliberately rule-based rather than model-generated, for three reasons:

  * **It is free.** Rendering the screen costs nothing, so the model is only
    paid for after a human has clicked something.
  * **It is stable.** The same schema produces the same buttons every load. A
    suggestion that reworded itself on refresh would be untrustworthy furniture.
  * **It can say no.** A model asked for ideas always has ideas. A rule that
    checks `max - min` on the time column can withhold the "long term" button
    on four months of data, which is the more useful behaviour.

Every suggestion carries `evidence` — the catalog facts that produced it — so a
button can explain itself rather than appearing by magic. Nothing here decides
whether an analysis is *correct*; that stays with the gates. This only decides
whether it is worth offering.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from typing import Any, Iterable

from aid.catalog import Catalog, ColumnProfile, JoinProof, TableProfile

# A breakdown is a brief, not a spreadsheet. Past this many distinct values the
# finding cannot be read at a glance, and below 2 there is nothing to compare.
DIMENSION_MAX_CARDINALITY = 50
DIMENSION_MIN_CARDINALITY = 2

# A dimension that is mostly NULL splits every finding into "known" and a large
# unlabelled remainder, which reads as a data-quality bug rather than an answer.
DIMENSION_MAX_NULL_RATE = 0.5

# A measure that is mostly NULL cannot carry a total anyone would act on.
MEASURE_MAX_NULL_RATE = 0.2

# Comparing a window against the one before it needs both windows on disk.
PERIODS_REQUIRED = 2

# How many candidate columns become buttons. The catalog cannot rank `price`
# above `freight_value` — both are PROVEN summable and nothing in SQL says which
# one a business cares about. So offer the top few and let the click decide,
# rather than guessing one and hiding the other.
MAX_MEASURES_PER_TABLE = 2
MAX_DIMENSIONS_PER_TABLE = 2

# Suffixes that mark a column as an identifier or a positional index rather than
# something to total or group by. `order_item_id` is 1,2,3… — low cardinality, so
# it passes every statistical test for a dimension while meaning nothing as one.
ID_LIKE_SUFFIXES = ("_id", "_key", "_code", "_no", "_prefix", "_uuid")


# --------------------------------------------------------------------------
# horizons
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Horizon:
    """One click sets cadence and window together.

    They are separate fields in the YAML — `schedule` is a cron expression,
    the window lives inside the question text — and setting them independently
    is how you end up with a daily job asking a year-over-year question. Pairing
    them here means that combination is not expressible from the UI.
    """

    id: str
    label: str
    schedule: str
    window_days: int
    comparison: str

    @property
    def span_required_days(self) -> int:
        """History needed before this horizon can be answered at all."""
        return self.window_days * PERIODS_REQUIRED


HORIZONS: tuple[Horizon, ...] = (
    Horizon("short", "Short term", "0 8 * * *", 28, "the prior 4 weeks"),
    Horizon("long", "Long term", "0 8 1 * *", 365, "the prior 12 months"),
)


def horizon(horizon_id: str) -> Horizon | None:
    return next((h for h in HORIZONS if h.id == horizon_id), None)


# --------------------------------------------------------------------------
# suggestion
# --------------------------------------------------------------------------


@dataclass
class Suggestion:
    """One button. Everything the authoring loop needs to start from."""

    id: str
    intent: str                       # trend | breakdown | cross_cut
    horizon: str
    title: str
    question: str
    tables: list[str]
    measure: str
    time_column: str
    dimension: str | None = None
    # Which table each column lives on. Carried explicitly because a downstream
    # step that probes the measure has to know where to send the query, and
    # inferring it from `tables` guesses wrong the moment there are two.
    measure_table: str = ""
    time_table: str = ""
    dimension_table: str | None = None
    evidence: list[str] = field(default_factory=list)
    blocked_reason: str | None = None

    @property
    def available(self) -> bool:
        return self.blocked_reason is None

    @property
    def probeable(self) -> bool:
        """Whether the measure and its time axis sit on one table.

        Probing across a join would mean reproducing that join here, which is
        the extract's job and is written by a different agent at run time.
        Guessing it to obtain a better-looking number is the fan-out this
        project exists to prevent, so this returns False and the floors stay
        a review item instead.
        """
        return bool(self.measure_table) and self.measure_table == self.time_table

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "available": self.available}


# --------------------------------------------------------------------------
# candidate columns — each rule answers one question about one column
# --------------------------------------------------------------------------


def candidate_measures(table: TableProfile) -> list[ColumnProfile]:
    """Numeric columns it is meaningful to total.

    `never_sum_reason()` is PROVEN and disqualifies outright — summing a ratio
    is arithmetic nonsense. `measure_suspicion()` is explicitly *not* a proof
    (see `aid/catalog.py`), so it demotes rather than excludes: an ordinal like
    `payment_installments` should sort below `price`, not vanish.
    """
    out = [
        c for c in table.columns
        if c.is_numeric
        and not c.is_unique                      # a numeric primary key is an id
        and not c.never_sum_reason()
        and c.null_rate <= MEASURE_MAX_NULL_RATE
        and not c.name.endswith(ID_LIKE_SUFFIXES)
    ]
    return sorted(out, key=lambda c: (bool(c.measure_suspicion()), c.name))


def candidate_dimensions(table: TableProfile,
                         exclude: str | None = None) -> list[ColumnProfile]:
    """Columns a finding can be reported *along* — few enough values to read.

    `exclude` drops the column already chosen as the measure. Without it the
    catalog happily proposes "Review score by Review score": `review_score` is
    numeric with 5 distinct values, so it passes the measure test and the
    dimension test simultaneously, and grouping a column by itself is a tautology.
    """
    out = [
        c for c in table.columns
        if not c.is_unique
        and not c.is_temporal
        and c.name != exclude
        and not c.name.endswith(ID_LIKE_SUFFIXES)
        and DIMENSION_MIN_CARDINALITY <= c.n_distinct <= DIMENSION_MAX_CARDINALITY
        and c.null_rate <= DIMENSION_MAX_NULL_RATE
    ]
    return sorted(out, key=lambda c: (c.n_distinct, c.name))


def candidate_time_columns(table: TableProfile) -> list[ColumnProfile]:
    """Temporal columns with a measurable span. Order matters: the widest span
    is the one most likely to be the event date rather than a status stamp."""
    out = [c for c in table.columns if c.is_temporal and span_days(c) is not None]
    return sorted(out, key=lambda c: (-(span_days(c) or 0), c.name))


def span_days(column: ColumnProfile) -> int | None:
    """How much history the column actually covers, from its PROVEN min/max.

    This is the fact that lets a horizon be refused. Values arrive as strings
    because the catalog is JSON, so a column whose bounds will not parse is
    unknown rather than zero — refusing a button over a parse failure would be
    a lie about the data.
    """
    lo, hi = _parse_temporal(column.min), _parse_temporal(column.max)
    if lo is None or hi is None:
        return None
    return max((hi - lo).days, 0)


def _parse_temporal(raw: str | None) -> date | None:
    if not raw:
        return None
    text = str(raw).strip().replace("Z", "+00:00")
    for parse in (datetime.fromisoformat, date.fromisoformat):
        try:
            value = parse(text)
        except (ValueError, TypeError):
            continue
        return value.date() if isinstance(value, datetime) else value
    return None


# --------------------------------------------------------------------------
# join paths
# --------------------------------------------------------------------------


def safe_joins(catalog: Catalog) -> list[JoinProof]:
    """Join paths a suggestion may cross. MANY-TO-MANY is excluded by name.

    Offering a cross-table button over a proven fan-out would be proposing the
    exact failure the project exists to prevent — and proposing it in a UI,
    where it looks endorsed. The gates would catch it downstream; it should
    never be on screen.
    """
    return [j for j in catalog.joins if not j.fans_out]


def _joined_tables(catalog: Catalog, table: str) -> list[tuple[str, JoinProof]]:
    out: list[tuple[str, JoinProof]] = []
    for proof in safe_joins(catalog):
        if proof.left == table:
            out.append((proof.right, proof))
        elif proof.right == table:
            out.append((proof.left, proof))
    return sorted(out, key=lambda pair: pair[0])


# --------------------------------------------------------------------------
# the rules
# --------------------------------------------------------------------------


def suggest(catalog: Catalog, horizons: Iterable[Horizon] = HORIZONS,
            include_blocked: bool = False) -> list[Suggestion]:
    """Every watch worth offering against this catalog.

    A suggestion is emitted per (shape, horizon) pair, because the horizon can
    fail on its own: the same breakdown may be answerable over 4 weeks and
    unanswerable over 12 months on a table that only has 8 months of history.
    """
    out: list[Suggestion] = []
    for shape in _shapes(catalog):
        for h in horizons:
            out.append(_with_horizon(shape, h, catalog))
    if not include_blocked:
        out = [s for s in out if s.available]
    return sorted(out, key=lambda s: (s.intent, s.tables[0], s.horizon, s.id))


@dataclass
class _Shape:
    """A question shape before a horizon is attached to it."""

    intent: str
    tables: list[str]
    measure_table: str
    measure: ColumnProfile
    time_table: str
    time_column: ColumnProfile
    dimension_table: str | None = None
    dimension: ColumnProfile | None = None
    evidence: list[str] = field(default_factory=list)


def _shapes(catalog: Catalog) -> list[_Shape]:
    shapes: list[_Shape] = []
    for table in catalog.tables:
        times = candidate_time_columns(table)

        for measure in candidate_measures(table)[:MAX_MEASURES_PER_TABLE]:
            dimensions = candidate_dimensions(table, exclude=measure.name)

            # 1. TREND — a measure and a time axis on the same table.
            if times:
                shapes.append(_Shape(
                    intent="trend", tables=[table.name], measure_table=table.name,
                    measure=measure, time_table=table.name, time_column=times[0],
                    evidence=[
                        f"{table.name}.{measure.name} is numeric, "
                        f"{measure.null_rate:.1%} null over {table.row_count:,} rows",
                        f"{table.name}.{times[0].name} spans "
                        f"{span_days(times[0]):,} days ({times[0].min} .. {times[0].max})",
                    ],
                ))

                # 2. BREAKDOWN — same table also carries a readable dimension.
                for dim in dimensions[:MAX_DIMENSIONS_PER_TABLE]:
                    shapes.append(_Shape(
                        intent="breakdown", tables=[table.name], measure_table=table.name,
                        measure=measure, time_table=table.name, time_column=times[0],
                        dimension_table=table.name, dimension=dim,
                        evidence=[
                            f"{table.name}.{measure.name} is numeric and summable",
                            f"{table.name}.{dim.name} has {dim.n_distinct} distinct values "
                            f"— few enough to report along",
                            f"{table.name}.{times[0].name} spans {span_days(times[0]):,} days",
                        ],
                    ))

            # 3. CROSS_CUT — measure here, dimension across a proven-safe join.
            for other_name, proof in _joined_tables(catalog, table.name):
                other = catalog.table(other_name)
                if other is None:
                    continue
                other_dims = candidate_dimensions(other, exclude=measure.name)
                time_source = times or candidate_time_columns(other)
                if not other_dims or not time_source:
                    continue
                time_col = time_source[0]
                time_table = table.name if times else other.name
                for dim in other_dims[:MAX_DIMENSIONS_PER_TABLE]:
                    shapes.append(_Shape(
                        intent="cross_cut", tables=sorted({table.name, other.name}),
                        measure_table=table.name, measure=measure,
                        time_table=time_table, time_column=time_col,
                        dimension_table=other.name, dimension=dim,
                        evidence=[
                            f"{table.name}.{measure.name} is numeric and summable",
                            f"{other.name}.{dim.name} has {dim.n_distinct} distinct values",
                            proof.explain(),
                            f"{time_table}.{time_col.name} spans {span_days(time_col):,} days",
                        ],
                    ))
    return shapes


def _with_horizon(shape: _Shape, h: Horizon, catalog: Catalog) -> Suggestion:
    """Attach a horizon, and refuse it if the data cannot support it."""
    dim_name = shape.dimension.name if shape.dimension else None
    # The dimension's table is part of the id, not decoration: two tables can
    # both carry a `product_category_name`, and an id that collided would have
    # one button silently overwrite another's draft.
    suggestion_id = "__".join(
        [shape.intent, shape.measure_table, shape.measure.name]
        + ([f"{shape.dimension_table}.{dim_name}"] if dim_name else []) + [h.id]
    )

    if dim_name:
        title = f"{_pretty(shape.measure.name)} by {_pretty(dim_name)} — {h.label.lower()}"
        question = (f"Did {_pretty(shape.measure.name).lower()} by "
                    f"{_pretty(dim_name).lower()} shift materially versus "
                    f"{h.comparison}?")
    else:
        title = f"{_pretty(shape.measure.name)} trend — {h.label.lower()}"
        question = (f"Did total {_pretty(shape.measure.name).lower()} shift "
                    f"materially versus {h.comparison}?")

    evidence = list(shape.evidence)
    blocked = _horizon_blocker(shape, h)
    if blocked is None:
        evidence.append(
            f"{h.span_required_days:,} days of history required for "
            f"{h.label.lower()}; {span_days(shape.time_column):,} available"
        )
    if not _has_semantics(catalog, shape.tables):
        undocumented = [t for t in shape.tables
                        if not (catalog.table(t) and catalog.table(t).has_semantics)]
        blocked = blocked or (
            f"no semantics declared for {', '.join(undocumented)} — the runner "
            f"cannot load a table it has no grain for"
        )

    return Suggestion(
        id=suggestion_id, intent=shape.intent, horizon=h.id, title=title,
        question=question, tables=shape.tables, measure=shape.measure.name,
        time_column=shape.time_column.name, dimension=dim_name,
        measure_table=shape.measure_table, time_table=shape.time_table,
        dimension_table=shape.dimension_table,
        evidence=evidence, blocked_reason=blocked,
    )


def _horizon_blocker(shape: _Shape, h: Horizon) -> str | None:
    """Whether this horizon has the history it needs. The point of the layer."""
    span = span_days(shape.time_column)
    if span is None:
        return (f"{shape.time_table}.{shape.time_column.name} has no readable "
                f"min/max, so the available history is unknown")
    if span < h.span_required_days:
        return (f"{h.label.lower()} compares a {h.window_days}-day window against "
                f"the one before it, needing {h.span_required_days:,} days; "
                f"{shape.time_table}.{shape.time_column.name} covers {span:,}")
    return None


def _has_semantics(catalog: Catalog, tables: Iterable[str]) -> bool:
    return all((catalog.table(t) is not None and catalog.table(t).has_semantics)
               for t in tables)


def _pretty(column: str) -> str:
    """`payment_value` -> `Payment value`. Titles are read by humans."""
    return column.replace("_", " ").strip().capitalize()
