"""The rule chain a watch must survive.

One registry, two entry points: a freshly generated draft and a hand-written
watch on disk run the *same* rules. That is the point — a gate that only applies
to generated watches cannot be trusted, because it has never been tried against
anything a human actually wrote.

Each rule is a small pure function that yields `Diagnostic`s and consults only
the `AuthoringContext`. Adding a gate means adding one decorated function; it
never means editing a dispatcher. Rules are independent by construction, so
`validate` collects every complaint in one pass rather than stopping at the
first — a model correcting one error at a time burns its retry budget.

Severity discipline:
  **error**   — proven wrong, or unprovable-and-unsafe. Blocks.
  **warning** — worth a reviewer's attention, cannot block. In particular a
                check whose *evidence* is unavailable warns; it must never pass
                silently, and it must never block on its own ignorance.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable, Iterable, Iterator

from pydantic import ValidationError

from .models import TODO_MARKER, AuthoringContext, Diagnostic, DraftWatch, LintReport

ID_RE = re.compile(r"^[a-z][a-z0-9_]*$")
CRON_FIELD_RE = re.compile(r"^[\w*/,\-?]+$")

RuleFn = Callable[[DraftWatch, AuthoringContext], Iterable[Diagnostic]]


@dataclass(frozen=True)
class Rule:
    name: str
    fn: RuleFn
    summary: str


_RULES: list[Rule] = []


def rule(name: str, summary: str) -> Callable[[RuleFn], RuleFn]:
    """Register a rule. Import order fixes execution order, which only affects
    the order complaints are printed in — no rule may depend on another having
    run."""

    def decorate(fn: RuleFn) -> RuleFn:
        _RULES.append(Rule(name=name, fn=fn, summary=summary))
        return fn

    return decorate


def registered_rules() -> list[Rule]:
    return list(_RULES)


def _err(name: str, message: str) -> Diagnostic:
    return Diagnostic(rule=name, severity="error", message=message)


def _warn(name: str, message: str) -> Diagnostic:
    return Diagnostic(rule=name, severity="warning", message=message)


# --------------------------------------------------------------------------
# Identity and shape
# --------------------------------------------------------------------------


@rule("id_format", "The watch id is a safe filename and a valid identifier.")
def _id_format(draft: DraftWatch, ctx: AuthoringContext) -> Iterator[Diagnostic]:
    if not draft.id:
        yield _err("id_format", "watch id is empty")
    elif not ID_RE.match(draft.id):
        yield _err("id_format",
                   f"id {draft.id!r} must match {ID_RE.pattern} — it becomes a filename "
                   f"and a run directory name")


@rule("id_collision", "No existing watch already owns this id.")
def _id_collision(draft: DraftWatch, ctx: AuthoringContext) -> Iterator[Diagnostic]:
    if draft.id and draft.id in ctx.existing_watch_ids:
        yield _err("id_collision",
                   f"watch {draft.id!r} already exists; promoting would overwrite it")


@rule("id_matches_filename", "The `id:` field agrees with the filename.")
def _id_matches_filename(draft: DraftWatch, ctx: AuthoringContext) -> Iterator[Diagnostic]:
    """`aid run <x>` resolves `watches/<x>.yaml`, then everything downstream —
    the run directory, the finding fingerprint, suppression — keys off the `id:`
    inside it. When they disagree, `aid run foo` produces runs filed under `bar`
    and suppression silently tracks a watch nobody can address."""
    if ctx.source_stem and draft.id and draft.id != ctx.source_stem:
        yield _err("id_matches_filename",
                   f"file is {ctx.source_stem}.yaml but declares id: {draft.id!r}. "
                   f"`aid run {ctx.source_stem}` would file its runs and suppression "
                   f"under {draft.id!r}")


@rule("schedule", "The cron expression has five fields.")
def _schedule(draft: DraftWatch, ctx: AuthoringContext) -> Iterator[Diagnostic]:
    fields = (draft.schedule or "").split()
    if len(fields) != 5:
        yield _err("schedule",
                   f"schedule {draft.schedule!r} must be 5 cron fields "
                   f"(min hour dom month dow), got {len(fields)}")
        return
    bad = [f for f in fields if not CRON_FIELD_RE.match(f)]
    if bad:
        yield _err("schedule", f"unparseable cron field(s) {bad} in {draft.schedule!r}")


@rule("question", "The watch states a question a brief can answer.")
def _question(draft: DraftWatch, ctx: AuthoringContext) -> Iterator[Diagnostic]:
    if len(draft.question.strip()) < 15:
        yield _err("question",
                   "question is missing or too short to be answerable; it is the prompt "
                   "the analysis agent receives verbatim")


# --------------------------------------------------------------------------
# Datasets
# --------------------------------------------------------------------------


@rule("datasets_exist", "Every declared dataset is a real table in the catalog.")
def _datasets_exist(draft: DraftWatch, ctx: AuthoringContext) -> Iterator[Diagnostic]:
    if not draft.datasets:
        yield _err("datasets_exist", "no datasets declared")
        return
    if ctx.catalog is None:
        yield _warn("datasets_exist",
                    "no catalog on disk, so dataset existence was NOT checked — "
                    "run `aid catalog build`")
        return
    for table in draft.datasets:
        if not ctx.table_exists(table):
            yield _err("datasets_exist", f"dataset {table!r} does not exist in the catalog")


@rule("datasets_documented", "Every dataset has promoted semantics.")
def _datasets_documented(draft: DraftWatch, ctx: AuthoringContext) -> Iterator[Diagnostic]:
    """Undocumented means unknown grain. A watch over unknown grain cannot be
    checked for double-counting, which is the one failure this system exists to
    catch, so it must not run at all."""
    for table in draft.datasets:
        if ctx.semantics_for(table) is None:
            yield _err("datasets_documented",
                       f"dataset {table!r} has no promoted semantics file, so its grain is "
                       f"unknown and a fan-out through it cannot be detected "
                       f"(try `aid catalog describe {table}`)")


@rule("datasets_offered", "The model only used tables it was actually shown.")
def _datasets_offered(draft: DraftWatch, ctx: AuthoringContext) -> Iterator[Diagnostic]:
    """Guards against a model recalling a table name from training data rather
    than from the catalog it was given. Skipped entirely when linting a
    hand-written watch, where there was no candidate set."""
    if ctx.candidate_tables is None:
        return
    for table in draft.datasets:
        if table not in ctx.candidate_tables:
            yield _err("datasets_offered",
                       f"dataset {table!r} was not in the candidate set shown to the model; "
                       f"it was invented, not retrieved")


# --------------------------------------------------------------------------
# The extract contract
# --------------------------------------------------------------------------


@rule("required_columns", "Everything the watch refers to by name is required.")
def _required_columns(draft: DraftWatch, ctx: AuthoringContext) -> Iterator[Diagnostic]:
    """`required_columns` is what `validate_sql` enforces against the model's
    SELECT. A dimension absent from it is a dimension the extract may not
    contain, and the failure surfaces mid-analysis as a missing column."""
    if not draft.required_columns:
        yield _err("required_columns",
                   "required_columns is empty; without it the extract's column names are "
                   "whatever the model aliases them to and every control total silently "
                   "fails to compute")
        return

    declared = set(draft.required_columns)
    for dim in draft.dimensions:
        if dim not in declared:
            yield _err("required_columns",
                       f"dimension {dim!r} is not in required_columns {draft.required_columns}")
    if draft.time_column and draft.time_column not in declared:
        yield _err("required_columns",
                   f"time column {draft.time_column!r} is not in required_columns")


@rule("control_totals_required", "Control totals name columns the extract must have.")
def _control_totals_required(draft: DraftWatch, ctx: AuthoringContext) -> Iterator[Diagnostic]:
    """Enforced unconditionally, unlike `Watch`'s own validator, which
    early-returns when required_columns is empty and therefore cannot catch
    this on exactly the watches most likely to have it wrong."""
    declared = set(draft.required_columns)
    if not declared:
        return          # already reported by required_columns; do not pile on
    for ct in draft.control_totals:
        if ct.column not in declared:
            yield _err("control_totals_required",
                       f"control total {ct.metric!r} aggregates {ct.column!r}, which is not "
                       f"in required_columns, so the harness cannot compute it")


@rule("has_control_total", "At least one figure is reconciled.")
def _has_control_total(draft: DraftWatch, ctx: AuthoringContext) -> Iterator[Diagnostic]:
    if not draft.control_totals:
        yield _warn("has_control_total",
                    "no control totals: nothing independently checks the agent's arithmetic, "
                    "so a fan-out inside its own SQL would go undetected")


# --------------------------------------------------------------------------
# Additivity — the gate that needs provenance
# --------------------------------------------------------------------------


@rule("additivity", "Summed control totals trace to a genuinely additive column.")
def _additivity(draft: DraftWatch, ctx: AuthoringContext) -> Iterator[Diagnostic]:
    """Reconciling against a column that must not be summed proves nothing.

    Both sides of the comparison would compute the same meaningless number and
    agree, so the control total passes while the analysis is wrong. That makes
    this the one gate whose failure is invisible at runtime.

    Absence is treated as failure, not as permission: a column not declared in
    `measures` has never been asserted additive by anyone, and defaulting to
    "probably fine" is how the check quietly stops working.
    """
    for ct in draft.control_totals:
        if ct.agg != "sum":
            continue

        trace = ct.traces_to()
        if trace is None:
            yield _warn("additivity",
                        f"control total {ct.metric!r} has no dataset+source_column, so its "
                        f"additivity is UNAUDITABLE — set source_column to the column in the "
                        f"source table that {ct.column!r} is derived from")
            continue

        table, column = trace
        semantics = ctx.semantics_for(table)
        if semantics is None:
            yield _warn("additivity",
                        f"control total {ct.metric!r} traces to {table}.{column}, which has no "
                        f"semantics file — additivity NOT checked")
            continue

        if ctx.declares_never_sum(table, column):
            yield _err("additivity",
                       f"control total {ct.metric!r} sums {table}.{column}, which that table's "
                       f"semantics list under never_sum")
            continue

        declared = ctx.column_semantics(table, column)
        if declared is None:
            yield _err("additivity",
                       f"control total {ct.metric!r} sums {table}.{column}, which that table's "
                       f"semantics do not describe at all — nobody has ever asserted it is "
                       f"additive, and absence is not permission")
            continue

        if declared.get("additive") is False:
            yield _err("additivity",
                       f"control total {ct.metric!r} sums {table}.{column}, declared "
                       f"additive: false")
            continue

        if "additive" not in declared:
            yield _warn("additivity",
                        f"control total {ct.metric!r} sums {table}.{column}, which is described "
                        f"but never marked additive either way — the catalog's own proof is "
                        f"the only thing checking it")

        yield from _additivity_against_catalog(ct.metric, table, column, ctx)


def _additivity_against_catalog(metric: str, table: str, column: str,
                                ctx: AuthoringContext) -> Iterator[Diagnostic]:
    """Second opinion from the profiler. Semantics are written by a human or a
    model; these are proofs, and where they disagree the proof wins."""
    if ctx.catalog is None:
        return
    profile = ctx.catalog.table(table)
    if profile is None:
        return
    col = profile.column(column)
    if col is None:
        yield _err("additivity",
                   f"control total {metric!r} traces to {table}.{column}, which the catalog "
                   f"says does not exist")
        return

    if not col.is_numeric:
        yield _err("additivity",
                   f"control total {metric!r} sums {table}.{column}, typed {col.type} — "
                   f"not a number")
        return

    proven = col.never_sum_reason()
    if proven:
        yield _err("additivity",
                   f"control total {metric!r} sums {table}.{column}: {proven}")
        return

    suspicion = col.measure_suspicion()
    if suspicion:
        yield _warn("additivity", f"control total {metric!r} sums {table}.{column}: {suspicion}")


# --------------------------------------------------------------------------
# Fan-out — the failure this project exists to prevent
# --------------------------------------------------------------------------


@rule("fanout", "No two datasets are proven to multiply each other.")
def _fanout(draft: DraftWatch, ctx: AuthoringContext) -> Iterator[Diagnostic]:
    """Two one-to-many children of a common parent, joined on the parent key
    alone, multiply every measure on both sides and exit 0.

    The pairs come from the catalog, which derives them from profiled column
    uniqueness — not from a prose `warnings:` entry someone had to think of.
    """
    if ctx.catalog is None:
        if len(draft.datasets) > 1:
            yield _warn("fanout",
                        "no catalog on disk, so fan-out between the declared datasets was "
                        "NOT checked — run `aid catalog build`")
        return

    for proof in ctx.fanout_between(draft.datasets):
        yield _err("fanout",
                   f"datasets {proof.left} and {proof.right} are both declared: "
                   f"{proof.explain()}")


# --------------------------------------------------------------------------
# Threshold
# --------------------------------------------------------------------------


# A relative threshold beneath this is not a threshold, it is an "always" — and one
# above it is a watch that has decided never to fire. Both are outside anything
# a measurement could justify. Shared with loop.py's own grounded-threshold gate
# so both authoring paths enforce the identical bound, not two similar ones.
MIN_SANE_RELATIVE = 0.005
MAX_SANE_RELATIVE = 2.0


@rule("threshold", "Both thresholds are set, so the watch can stop firing.")
def _threshold(draft: DraftWatch, ctx: AuthoringContext) -> Iterator[Diagnostic]:
    """`min_amount` defaults to 0.0, which is not a threshold — a 40% move
    on a base of three reais clears a relative-only gate forever. The dual threshold
    is the difference between a watch that reports and one that spams."""
    m = draft.threshold
    if m is None:
        yield _err("threshold", "no threshold block; the watch has no threshold at all")
        return
    if m.min_percent_change <= 0:
        yield _err("threshold",
                   f"min_percent_change is {m.min_percent_change}; every change clears it")
    elif not MIN_SANE_RELATIVE <= m.min_percent_change <= MAX_SANE_RELATIVE:
        # The likeliest real mistake, not a hypothetical: min_percent_change is a
        # FRACTION (0.08 = 8%), and a model or a human free-typing a threshold
        # reaches for the percent-looking number (8, or 20) instead. That value
        # sails past the "> 0" check above and produces a watch that requires an
        # 800% or 2000% move to ever fire — silently dead, not obviously so.
        yield _err("threshold",
                   f"min_percent_change {m.min_percent_change} is outside the sane "
                   f"range {MIN_SANE_RELATIVE}..{MAX_SANE_RELATIVE}. It is a fraction, "
                   f"not a percentage — 8% is 0.08, not 8.")
    if m.min_amount <= 0:
        yield _err("threshold",
                   "min_amount is 0, so a large relative move on a negligible base "
                   "still fires. Set it to the smallest move worth a human's attention, in "
                   "the measure's own unit")

    for metric, threshold in (m.per_measure or {}).items():
        if threshold.min_percent_change is not None and threshold.min_percent_change <= 0:
            yield _err("threshold",
                       f"per_measure.{metric}.min_percent_change is "
                       f"{threshold.min_percent_change}; every change clears it")
        if threshold.min_amount is not None and threshold.min_amount <= 0:
            yield _err("threshold",
                       f"per_measure.{metric}.min_amount is "
                       f"{threshold.min_amount}, which is not a threshold")


@rule("threshold_units", "Each measure is gated by a threshold in its own unit.")
def _threshold_units(draft: DraftWatch, ctx: AuthoringContext) -> Iterator[Diagnostic]:
    """One absolute threshold cannot serve two measures with different units.

    `min_amount` is denominated in the measure's own unit, so a watch
    reporting revenue in BRL *and* a customer count is gating one of them
    against a number that means nothing — 100 reais and 100 customers are
    unrelated thresholds. A warning rather than an error: it is a real defect,
    but every watch written before `per_measure` existed has it, and failing
    them all at load would be worse than flagging it.
    """
    m = draft.threshold
    if m is None or len(draft.control_totals) < 2:
        return
    uncovered = sorted({ct.metric for ct in draft.control_totals} - set(m.per_measure or {}))
    if len(uncovered) > 1:
        yield _warn("threshold_units",
                    f"{len(draft.control_totals)} measures share one absolute threshold of "
                    f"{m.min_amount}, but that number is in one measure's unit. "
                    f"Give {', '.join(uncovered)} their own thresholds under "
                    f"`threshold.per_measure`")


# --------------------------------------------------------------------------
# Constructibility — last, because it is the coarsest
# --------------------------------------------------------------------------


@rule("constructible", "The draft can become a real Watch.")
def _constructible(draft: DraftWatch, ctx: AuthoringContext) -> Iterator[Diagnostic]:
    try:
        draft.to_watch()
    except ValidationError as exc:
        for error in exc.errors():
            location = ".".join(str(p) for p in error["loc"]) or "watch"
            yield _err("constructible", f"{location}: {error['msg']}")


# --------------------------------------------------------------------------
# Entry points
# --------------------------------------------------------------------------


def validate(draft: DraftWatch, ctx: AuthoringContext | None = None) -> LintReport:
    """Run every rule and collect every complaint.

    A refusal short-circuits: when the model says the request is unanswerable,
    the remaining fields are placeholders and reporting twelve errors about
    them buries the one sentence that matters.
    """
    ctx = ctx or AuthoringContext()
    report = LintReport(watch_id=draft.id or "<unnamed>")

    if draft.refused:
        report.diagnostics.append(
            _err("unsupported", f"the model declined this request: {draft.unsupported}"))
        return report

    for entry in _RULES:
        report.diagnostics.extend(entry.fn(draft, ctx))
    return report


def validate_rendered(text: str, ctx: AuthoringContext | None = None) -> LintReport:
    """Round-trip check: parse rendered YAML back and re-validate it.

    Rendering is template-based rather than `yaml.dump` (a dump cannot emit the
    comments that carry the PROVEN/GUESSED labels), so an unescaped colon inside
    a question string is a live risk. Nothing is written that fails here.
    """
    import yaml

    report = LintReport(watch_id="<rendered>")
    try:
        loaded = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        report.diagnostics.append(_err("round_trip", f"rendered YAML does not parse: {exc}"))
        return report

    if not isinstance(loaded, dict):
        report.diagnostics.append(
            _err("round_trip", f"rendered YAML is {type(loaded).__name__}, expected a mapping"))
        return report

    try:
        draft = DraftWatch(**loaded)
    except ValidationError as exc:
        report.diagnostics.append(
            _err("round_trip", f"rendered YAML is not a valid draft: {exc.error_count()} error(s)"))
        return report

    return validate(draft, ctx)


def unresolved_todos(text: str) -> list[str]:
    """Lines still awaiting human judgement. `promote` refuses while any remain."""
    return [line.strip() for line in text.splitlines() if TODO_MARKER in line]
