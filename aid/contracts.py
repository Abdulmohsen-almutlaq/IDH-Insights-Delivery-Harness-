"""Typed contracts shared across the graph.

These are the shapes that cross node boundaries. Anything a model produces is
parsed into one of these before it enters state, so a malformed agent response
fails at the node that produced it rather than three steps downstream.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

# Evidence IDs are either a script produced in this run or an attested statistic
# recorded in this run's manifest. Nothing else is citable.
SCRIPT_ID_RE = re.compile(r"^script:\d{3}$")
# The view segment carries a schema qualifier ("aid_scratch.v_<run_id>"), so it
# must admit dots — otherwise every id this codebase generates in
# ExtractManifest.attested_ids() fails its own validator.
MANIFEST_ID_RE = re.compile(r"^manifest:[A-Za-z0-9_.]+:[A-Za-z0-9_.]+$")


def is_wellformed_evidence_id(value: str) -> bool:
    return bool(SCRIPT_ID_RE.match(value) or MANIFEST_ID_RE.match(value))


# --------------------------------------------------------------------------
# Watch registry
# --------------------------------------------------------------------------


class ControlTotal(BaseModel):
    """A figure the analysis must reconcile to.

    The expected value is **computed by the harness** from the extract, not
    declared as a magic number and not supplied by the model. A model that
    reports both sides of its own reconciliation is not being checked, and a
    hardcoded number in a YAML goes stale the moment the data moves.

    So the watch declares *how* to compute it — `agg` over `column` — and
    `profile` evaluates that deterministically. The analysis only ever reports
    its own `actual`.
    """

    metric: str = Field(description="Name the analysis reports this under in its result line.")
    column: str = Field(description="Column in the extract to aggregate.")
    agg: Literal["sum", "count", "mean", "min", "max"] = "sum"
    tolerance: float = 0.001
    dataset: str | None = Field(
        default=None, description="Informational: which source table this traces to."
    )
    # Provenance, and the only way the additivity gate can do its job.
    #
    # `column` names the EXTRACT column, which the watch author is free to call
    # anything — olist_revenue aliases `olist_order_items.price` to `revenue`.
    # Additivity, though, is a property of the SOURCE column: `never_sum` and
    # `measures[...].additive` live in the source table's semantics. Matching by
    # name across that rename finds nothing, so without this field the gate
    # cannot audit a control total at all and silently passes everything.
    source_column: str | None = Field(
        default=None,
        description="Column in `dataset` that `column` is derived from. Required for auditing "
                    "additivity; when absent the additivity rule reports it as unauditable "
                    "rather than assuming the total is safe.",
    )

    def traces_to(self) -> tuple[str, str] | None:
        """(dataset, source_column) when provenance is complete, else None."""
        if self.dataset and self.source_column:
            return self.dataset, self.source_column
        return None


class MeasureFloor(BaseModel):
    """A floor for one measure, overriding the watch-level default.

    Both fields are optional so a watch can override only the half that
    actually differs — usually the absolute one, since the relative floor is a
    ratio and travels across measures unchanged.
    """

    min_relative_change: float | None = None
    min_absolute_value: float | None = None


class Materiality(BaseModel):
    """When a change is worth a human's attention.

    Two floors, both of which must be crossed. The relative one asks whether
    the move is large in proportion; the absolute one asks whether the thing
    that moved is large enough to bother with. Relative alone fires forever on
    a tiny base — that is the failure `_materiality` in the rule chain exists
    to reject.

    The absolute floor is **in the measure's own unit**, which is why one
    number cannot serve a watch that reports both revenue in BRL and a
    customer count: 100 reais and 100 customers are not the same threshold and
    never were. `per_measure` holds the per-metric overrides, keyed by the same
    `metric` name `ControlTotal` and `Finding` use, so a floor and the figure
    it gates are named identically or the lookup simply misses.
    """

    min_relative_change: float
    min_absolute_value: float = 0.0

    # Keyed by metric name. Additive on purpose: every watch written before
    # this existed keeps loading, and a metric with no entry falls back to the
    # watch-level pair rather than to zero. Falling back to zero would silently
    # remove the floor from exactly the measures nobody got round to
    # configuring, which is the opposite of what a default is for.
    per_measure: dict[str, MeasureFloor] = Field(default_factory=dict)

    def floor_for(self, metric: str | None) -> tuple[float, float]:
        """(relative, absolute) for one metric, with the watch-level fallback."""
        override = self.per_measure.get(metric or "")
        if override is None:
            return self.min_relative_change, self.min_absolute_value
        return (
            override.min_relative_change
            if override.min_relative_change is not None
            else self.min_relative_change,
            override.min_absolute_value
            if override.min_absolute_value is not None
            else self.min_absolute_value,
        )


class Suppression(BaseModel):
    repeat_window_days: int = 14


class Watch(BaseModel):
    """One declarative monitored question. Loaded from watches/*.yaml."""

    id: str
    schedule: str
    question: str
    datasets: list[str] = Field(min_length=1)
    dimensions: list[str] = Field(default_factory=list)
    materiality: Materiality
    control_totals: list[ControlTotal] = Field(default_factory=list)
    suppression: Suppression = Field(default_factory=Suppression)

    # The extract's output contract. The model chooses the SQL; the watch
    # chooses the column names, because everything downstream — control totals,
    # dimensions, the time axis — refers to them by name. Without this the
    # model picks `total_revenue`, the watch says `revenue`, and every control
    # total silently fails to compute.
    required_columns: list[str] = Field(default_factory=list)

    # Row cap on the extract. A watch that needs more than this is a watch that
    # should be aggregating in SQL instead of pulling rows.
    max_extract_rows: int = 5_000_000

    @model_validator(mode="after")
    def _control_totals_name_required_columns(self) -> "Watch":
        """A watch that reconciles against a column it never requires is
        self-inconsistent, and the failure surfaces only at runtime as an
        uncomputable control total. Catch it at load."""
        if not self.required_columns:
            return self
        missing = sorted({ct.column for ct in self.control_totals} - set(self.required_columns))
        if missing:
            raise ValueError(
                f"watch '{self.id}': control_totals reference column(s) {missing} "
                f"that are absent from required_columns {self.required_columns}"
            )
        return self


# --------------------------------------------------------------------------
# Extraction
# --------------------------------------------------------------------------


class ExtractPlan(BaseModel):
    """Output of the plan_extract agent.

    `declared_grain` is required and is stated *before* the query runs. That
    ordering is the whole point: it turns assert_semantics into a real test
    rather than a description of whatever happened to come back.
    """

    view_sql: str
    declared_grain: list[str] = Field(min_length=1)
    expected_row_magnitude: int = Field(
        description="Order of magnitude of expected rows, e.g. 1000 for ~1k."
    )
    rationale: str


class ColumnStat(BaseModel):
    """Attested statistics. Computed by us, citable by the model without a script."""

    name: str
    dtype: str
    null_count: int
    null_rate: float
    n_unique: int | None = None
    min: str | None = None
    max: str | None = None
    top_k: dict[str, int] | None = None


class ExtractManifest(BaseModel):
    """What makes a run re-executable. Hash first, everything else follows."""

    run_id: str
    view_name: str
    view_sql: str
    extract_path: str
    sha256: str
    row_count: int
    created_at: datetime
    columns: list[ColumnStat] = Field(default_factory=list)

    def attested_ids(self) -> set[str]:
        """Evidence IDs the model may cite without having run a script."""
        ids = {f"manifest:{self.view_name}:row_count"}
        for col in self.columns:
            ids.add(f"manifest:{self.view_name}:{col.name}.null_rate")
            ids.add(f"manifest:{self.view_name}:{col.name}.n_unique")
        return ids


# --------------------------------------------------------------------------
# Semantics
# --------------------------------------------------------------------------


class Measure(BaseModel):
    unit: str
    additive: bool = True
    description: str = ""


class SemanticsContract(BaseModel):
    """What one row *is*. Schema tells you `revenue: DOUBLE`; this tells you
    whether summing it double-counts.
    """

    grain: list[str] = Field(min_length=1, description="One row = one unique combination of these.")
    measures: dict[str, Measure] = Field(default_factory=dict)
    dimensions: list[str] = Field(default_factory=list)
    never_sum: list[str] = Field(default_factory=list)
    time_column: str | None = None
    derived_from: list[str] = Field(default_factory=list)
    notes: str = ""

    @field_validator("never_sum")
    @classmethod
    def _no_overlap_with_measures(cls, v: list[str], info):
        measures = info.data.get("measures") or {}
        clash = sorted(set(v) & set(measures))
        if clash:
            raise ValueError(f"columns declared both additive measure and never_sum: {clash}")
        return v


# --------------------------------------------------------------------------
# Execution + verification
# --------------------------------------------------------------------------


class ScriptRecord(BaseModel):
    """One sandbox execution. The audit trail is a list of these."""

    script_id: str
    purpose: str
    code: str
    stdout: str
    stderr: str
    exit_code: int
    artifacts: list[str] = Field(default_factory=list)
    duration_s: float = 0.0

    @property
    def ok(self) -> bool:
        return self.exit_code == 0


class InvariantResult(BaseModel):
    name: str
    passed: bool
    detail: str = ""

    # Which script this was checked against. Names are not a substitute: they
    # are suffixed with a metric (`control_total::total_revenue`), so nothing
    # in `name` identifies the script, and anything downstream that needs to
    # ask "did THIS script's output survive checking" has no other way to know.
    script_id: str | None = None

    def as_observation(self) -> str:
        status = "PASS" if self.passed else "FAIL"
        return f"[{status}] {self.name}: {self.detail}"


# --------------------------------------------------------------------------
# Findings
# --------------------------------------------------------------------------


class DiscardedFinding(BaseModel):
    """One finding the reviewer threw out, and why."""

    index: int = Field(description="Position in the findings list under review.")
    reason: str = Field(description="One line a non-analyst would accept.")


class Judgement(BaseModel):
    """The reviewer's verdict on a run's findings.

    Discards and an ordering, and nothing else. There is deliberately no field
    for an amended claim or a revised magnitude: the reviewer has no tools and
    cannot recompute a number, so any figure it produced would be invented.
    Its authority is to remove and to rank, which needs no arithmetic.
    """

    discarded: list[DiscardedFinding] = Field(default_factory=list)
    ranking: list[int] = Field(
        default_factory=list,
        description="Surviving indices, most consequential first.",
    )


class Finding(BaseModel):
    """No `confidence` field, deliberately — see idea.md §4."""

    claim: str
    magnitude: float = Field(description="Relative change, e.g. 0.234 for +23.4%.")
    absolute_value: float = 0.0
    # Which measure this finding is about, in the same vocabulary as
    # `ControlTotal.metric`. Without it a per-measure floor cannot be looked up
    # and every finding is gated by the watch-level default — which for a watch
    # reporting both revenue and a headcount means one of the two is judged
    # against a threshold in the wrong unit. Empty is allowed and falls back.
    metric: str = Field(
        default="",
        description="Measure this finding concerns, matching a control total's `metric`.",
    )
    direction: Literal["up", "down", "flat"]
    dimension_values: dict[str, str] = Field(default_factory=dict)
    evidence_ids: list[str] = Field(min_length=1)
    what_would_change_this: str
    recommended_action: str

    @field_validator("evidence_ids")
    @classmethod
    def _wellformed(cls, v: list[str]) -> list[str]:
        bad = [e for e in v if not is_wellformed_evidence_id(e)]
        if bad:
            raise ValueError(
                f"malformed evidence ids {bad}; expected 'script:NNN' or 'manifest:<view>:<stat>'"
            )
        return v

    def fingerprint(self, watch_id: str) -> str:
        """Structural only — magnitude and claim text are excluded on purpose.

        Including either means every re-measurement of the same ongoing shift
        reads as a new finding, suppression never fires, and the loop becomes
        noise. See idea.md §6.
        """
        import hashlib

        parts = [watch_id, *sorted(f"{k}={v}" for k, v in self.dimension_values.items()), self.direction]
        return hashlib.sha256("|".join(parts).encode()).hexdigest()[:16]
