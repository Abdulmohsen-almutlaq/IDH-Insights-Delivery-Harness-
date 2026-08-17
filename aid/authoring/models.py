"""Shapes the authoring pipeline moves through.

The important distinction here is between a **proposal** and an **artifact**.

`DraftWatch` is what a model proposes: it may be incoherent, it may reference a
table that does not exist, and it may legitimately refuse the request. `Watch`
is what the system runs. Nothing becomes a `Watch` without passing the rule
chain, so the two must not be the same type — collapsing them would mean the
only validation a generated watch gets is pydantic's, which checks shape and
knows nothing about grain, fan-out or additivity.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Literal

from pydantic import BaseModel, Field

from aid.contracts import ControlTotal, Materiality, Suppression, Watch

Severity = Literal["error", "warning"]

# Rendered into generated YAML wherever a value needs human judgement. `promote`
# refuses while any remain, which is what makes review a step rather than a
# suggestion.
TODO_MARKER = "TODO(review)"


# --------------------------------------------------------------------------
# Diagnostics
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Diagnostic:
    """One rule's verdict on one watch.

    Carries `rule` so a reviewer can tell *which* gate objected, and severity so
    an advisory (unauditable provenance) never blocks a watch the way a proven
    fan-out does.
    """

    rule: str
    severity: Severity
    message: str

    @property
    def blocking(self) -> bool:
        return self.severity == "error"

    def __str__(self) -> str:
        return f"[{self.severity.upper()}] {self.rule}: {self.message}"


@dataclass
class LintReport:
    """The outcome of running the chain over one watch."""

    watch_id: str
    diagnostics: list[Diagnostic] = field(default_factory=list)

    @property
    def errors(self) -> list[Diagnostic]:
        return [d for d in self.diagnostics if d.blocking]

    @property
    def warnings(self) -> list[Diagnostic]:
        return [d for d in self.diagnostics if not d.blocking]

    @property
    def ok(self) -> bool:
        return not self.errors

    def messages(self) -> list[str]:
        """Error text only — this is what feeds a model's correction block.

        Warnings are deliberately excluded: a retry prompt listing advisories
        the model cannot act on wastes an iteration and teaches it to ignore
        the section.
        """
        return [d.message for d in self.errors]


# --------------------------------------------------------------------------
# The proposal
# --------------------------------------------------------------------------


class DraftWatch(BaseModel):
    """A model's proposed watch, before any of it is believed.

    Every field is optional except the refusal, because a draft that fails
    validation must still be *inspectable* — a pydantic error on `datasets`
    would deny the reviewer the chance to see what the model was reaching for.
    """

    # Checked first and alone. Without an explicit way to say "this data cannot
    # answer that", a model asked for a forecast will invent a plausible watch
    # that monitors something adjacent, and nothing downstream can detect it.
    unsupported: str | None = Field(
        default=None,
        description="Set to the reason when the request cannot be answered by a watch.",
    )

    id: str = ""
    schedule: str = "0 8 * * MON"
    question: str = ""
    datasets: list[str] = Field(default_factory=list)
    dimensions: list[str] = Field(default_factory=list)
    required_columns: list[str] = Field(default_factory=list)
    time_column: str = ""
    control_totals: list[ControlTotal] = Field(default_factory=list)
    materiality: Materiality | None = None
    suppression: Suppression = Field(default_factory=Suppression)
    max_extract_rows: int = 5_000_000

    # Not part of Watch. Kept for the review comment block only — a reviewer
    # deciding whether to promote needs to know what the model was thinking,
    # and that context is worthless once the watch is running.
    rationale: str = ""

    @property
    def refused(self) -> bool:
        return bool(self.unsupported and self.unsupported.strip())

    def to_watch(self) -> Watch:
        """Build the real contract. Raises pydantic's ValidationError if the
        draft cannot be one — which is itself a validation result."""
        return Watch(
            id=self.id,
            schedule=self.schedule,
            question=self.question,
            datasets=self.datasets,
            dimensions=self.dimensions,
            materiality=self.materiality or Materiality(min_relative_change=0.10),
            control_totals=self.control_totals,
            suppression=self.suppression,
            required_columns=self.required_columns,
            max_extract_rows=self.max_extract_rows,
        )

    @classmethod
    def from_watch(cls, watch: Watch, *, time_column: str = "") -> "DraftWatch":
        """Adapt an existing watch so `aid watch lint` and draft validation run
        the *same* rules. Two implementations of a safety gate is one too many."""
        return cls(
            id=watch.id,
            schedule=watch.schedule,
            question=watch.question,
            datasets=list(watch.datasets),
            dimensions=list(watch.dimensions),
            required_columns=list(watch.required_columns),
            time_column=time_column,
            control_totals=list(watch.control_totals),
            materiality=watch.materiality,
            suppression=watch.suppression,
            max_extract_rows=watch.max_extract_rows,
        )


# --------------------------------------------------------------------------
# What the rules get to look at
# --------------------------------------------------------------------------


@dataclass
class AuthoringContext:
    """Everything the rule chain may consult, assembled once.

    Bundled rather than passed as five arguments so adding a rule that needs a
    new fact does not change every rule's signature. Each field is optional and
    every rule states what it needs — a rule whose input is missing must skip
    itself, never guess, because a gate that silently passes when its evidence
    is unavailable is worse than no gate.
    """

    catalog: Any | None = None                       # aid.catalog.Catalog
    semantics: dict[str, dict] = field(default_factory=dict)
    existing_watch_ids: set[str] = field(default_factory=set)

    # Tables shown to the model in pass 1. None means "not applicable" (linting
    # a hand-written watch), which is different from an empty set.
    candidate_tables: set[str] | None = None

    # Path being written, when known — lets the id-collision rule ignore the
    # file it is about to overwrite.
    target_path: Path | None = None

    # Filename stem of the watch being linted, when it came from disk. The CLI
    # addresses watches by filename while everything downstream keys off the
    # `id:` field, so the two disagreeing is a real defect, not a style point.
    source_stem: str | None = None

    def semantics_for(self, table: str) -> dict | None:
        return self.semantics.get(table)

    def column_semantics(self, table: str, column: str) -> dict | None:
        """One column's declared meaning, across both semantics shapes.

        The files on disk describe a *source table* and key columns under
        `columns:`. `SemanticsContract` describes an *extract* and keys measures
        under `measures:`. Both are legitimate and both appear in this
        directory, so the difference is absorbed here rather than in every rule
        that needs to ask whether a column is additive.

        Returns None for "not declared", which callers must treat as an absence
        of evidence — never as permission.
        """
        semantics = self.semantics.get(table)
        if not semantics:
            return None
        for key in ("columns", "measures"):
            block = semantics.get(key)
            if isinstance(block, dict) and column in block:
                declared = block[column]
                return declared if isinstance(declared, dict) else {}
        return None

    def declares_never_sum(self, table: str, column: str) -> bool:
        semantics = self.semantics.get(table) or {}
        return column in (semantics.get("never_sum") or [])

    def table_exists(self, table: str) -> bool | None:
        """None when there is no catalog to check against."""
        if self.catalog is None:
            return None
        return self.catalog.table(table) is not None

    def fanout_between(self, tables: Iterable[str]) -> list[Any]:
        """Proven MANY-TO-MANY pairs where BOTH sides are in `tables`."""
        if self.catalog is None:
            return []
        wanted = set(tables)
        return [j for j in self.catalog.fanout_pairs()
                if j.left in wanted and j.right in wanted]

    @classmethod
    def load(cls, **overrides: Any) -> "AuthoringContext":
        """Assemble from what is on disk. Missing catalog is tolerated; rules
        that need it skip and say so."""
        from aid.catalog import load_catalog
        from aid.data import SEMANTICS_DIR

        import yaml

        semantics: dict[str, dict] = {}
        for path in sorted(SEMANTICS_DIR.glob("*.yaml")):
            if path.stem.startswith("_"):
                continue          # drafts are inert by convention; honour it here too
            try:
                loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
            except yaml.YAMLError:
                continue
            if isinstance(loaded, dict):
                semantics[path.stem] = loaded

        catalog = load_catalog()
        if catalog is not None:
            # A semantics file for a table that no longer exists is not evidence
            # of anything. Keeping it would let `datasets_documented` pass while
            # `datasets_exist` fails, reporting two contradictory diagnostics for
            # one cause and implying the table is merely unbuilt rather than gone.
            live = {t.name for t in catalog.tables}
            semantics = {name: spec for name, spec in semantics.items() if name in live}

        ctx = cls(catalog=catalog, semantics=semantics)
        for key, value in overrides.items():
            setattr(ctx, key, value)
        return ctx
