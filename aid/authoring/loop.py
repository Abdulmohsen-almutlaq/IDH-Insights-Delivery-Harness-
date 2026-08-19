"""Click -> draft. The suggestion-seeded authoring loop.

    suggestion (from suggest.py — rules, already chosen the tables)
      → propose_watch   AGENT   question + semantics -> a draft watch
      → lint_watch      GATE    rules.validate      ──retry──> propose_watch
      → probe_data      CODE    real SQL, real distribution   [no model]
      → ground_floors   AGENT   thresholds, given what was measured
      → verify_floors   GATE    the floors must sit inside the measurement
      → render_draft    CODE    _draft_<id>.yaml, inert until promoted
    END

Two things distinguish this from `author_watch`, which it otherwise reuses:

**Pass 1 is skipped.** `author_watch` spends a model call choosing tables from
the whole catalog. A suggestion already names them — rules picked them from
proven join cardinality — so that call is not made. A click costs one fewer
model call than typing the same question would.

**Floors stop being guessed.** `probe_data` measures the measure, and
`ground_floors` chooses thresholds against that measurement rather than against
a prior. `verify_floors` then checks the answer is inside the observed range,
which is possible precisely because a number was measured first. That is the
house pattern: the model proposes, deterministic code disposes, and the gate
has real evidence to dispose against.

The loop never runs the watch. It ends at a `_draft_` file, which the loaders
cannot see. Promotion stays a human rename.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, Field

from aid.contracts import Materiality
from aid.prompts import get_prompt

from .generate import draft_watch
from .models import AuthoringContext, DraftWatch, LintReport
from .probe import MeasureProbe, probe_measure
from .rules import validate
from .suggest import Suggestion, horizon

MAX_DRAFT_RETRIES = 2
MAX_FLOOR_RETRIES = 2

# A relative floor beneath this is not a threshold, it is an "always" — and one
# above it is a watch that has decided never to fire. Both are outside anything
# a measurement could justify, so they are rejected before the probe is consulted.
MIN_SANE_RELATIVE = 0.005
MAX_SANE_RELATIVE = 2.0


# --------------------------------------------------------------------------
# ground_floors — AGENT
# --------------------------------------------------------------------------


class FloorProposal(BaseModel):
    """Thresholds, and the reason they were chosen. Both are checked."""

    min_relative_change: float = Field(
        description="Fraction, not percent. 0.08 means 8%.")
    min_absolute_value: float = Field(
        description="In the measure's own unit, at one group's per-period total.")
    reasoning: str = Field(
        default="",
        description="Which percentile each floor was taken from, and why.")


def ground_floors(probe: MeasureProbe, question: str, llm: Any,
                  correction: list[str] | None = None) -> FloorProposal:
    """Choose thresholds against the measured distribution."""
    prompt = get_prompt("ground_floors")
    user = prompt.render_user(
        question=question,
        measure=f"{probe.table}.{probe.measure}",
        dimension=probe.dimension or "(none — one total per period)",
        period=probe.period,
        observations=probe.observations,
        groups=probe.groups,
        periods=probe.periods,
        absolute=_percentile_block(probe.absolute, "measure units"),
        volatility=_percentile_block(probe.relative_change, "relative change"),
        errors=correction,
    )
    return llm.structured(system=prompt.system, user=user, schema=FloorProposal)


def _percentile_block(percentiles: Any, unit: str) -> str:
    if percentiles is None:
        return "  (not measurable)"
    return "\n".join([
        f"  min  {percentiles.minimum:,.4f}  ({unit})",
        f"  p10  {percentiles.p10:,.4f}",
        f"  p25  {percentiles.p25:,.4f}",
        f"  p50  {percentiles.p50:,.4f}",
        f"  p75  {percentiles.p75:,.4f}",
        f"  p90  {percentiles.p90:,.4f}",
        f"  max  {percentiles.maximum:,.4f}",
    ])


# --------------------------------------------------------------------------
# verify_floors — GATE, deterministic
# --------------------------------------------------------------------------


def verify_floors(proposal: FloorProposal, probe: MeasureProbe) -> list[str]:
    """Problems with the proposed floors. Empty means accept.

    The check that earns its place is the volatility one. A relative floor at
    or below the median observed movement fires on half of all ordinary periods
    — that is the exact failure that gets a scheduled brief muted in two weeks,
    and it is invisible in review because 5% looks like a reasonable number
    until you know the data moves 20% every week by itself.
    """
    problems: list[str] = []

    rel, absolute = proposal.min_relative_change, proposal.min_absolute_value

    if not MIN_SANE_RELATIVE <= rel <= MAX_SANE_RELATIVE:
        problems.append(
            f"min_relative_change {rel} is outside {MIN_SANE_RELATIVE}..{MAX_SANE_RELATIVE}. "
            f"It is a fraction, not a percentage — 8% is 0.08.")
    if absolute < 0:
        problems.append(f"min_absolute_value {absolute} is negative")

    if not probe.usable:
        problems.append(
            "the probe did not measure enough to ground a floor "
            f"({probe.observations} observations): " + "; ".join(probe.notes))
        return problems

    volatility = probe.relative_change
    assert volatility is not None and probe.absolute is not None   # probe.usable

    if rel <= volatility.p50:
        problems.append(
            f"min_relative_change {rel:.4f} is at or below the median observed "
            f"period-over-period move ({volatility.p50:.4f}). Half of all ordinary "
            f"periods would clear it, which is a muted channel, not a watch. "
            f"The p75 is {volatility.p75:.4f} and the p90 is {volatility.p90:.4f}.")
    elif rel > volatility.maximum:
        problems.append(
            f"min_relative_change {rel:.4f} exceeds the largest move ever observed "
            f"({volatility.maximum:.4f}). This watch cannot fire.")

    scale = probe.absolute
    if absolute > scale.p90:
        problems.append(
            f"min_absolute_value {absolute:,.2f} is above the p90 of per-period group "
            f"totals ({scale.p90:,.2f}), so it silences all but the largest group. "
            f"The p25 is {scale.p25:,.2f} and the median is {scale.p50:,.2f}.")
    elif absolute < scale.p10:
        # The upper bound alone let 0 through, which is the exact thing this
        # field exists to stop: `Materiality` says "leaving it at 0 means a 40%
        # swing on a negligible base fires forever". A floor beneath the
        # smallest group total gates nothing, so it is not a floor.
        problems.append(
            f"min_absolute_value {absolute:,.2f} is below the p10 of per-period group "
            f"totals ({scale.p10:,.2f}), so no group is ever excluded by it and a "
            f"large percentage move on a negligible base still fires. "
            f"The p25 is {scale.p25:,.2f}.")

    return problems


# --------------------------------------------------------------------------
# the outcome
# --------------------------------------------------------------------------


@dataclass
class LoopOutcome:
    """Everything that happened, whether or not it worked.

    A failed attempt is kept rather than discarded — the useful thing to show
    someone whose click produced nothing is the draft that nearly worked and
    the specific gate that stopped it.
    """

    suggestion: Suggestion
    draft: DraftWatch | None = None
    report: LintReport | None = None
    probe: MeasureProbe | None = None
    floors: FloorProposal | None = None
    floor_problems: list[str] = field(default_factory=list)
    draft_attempts: int = 0
    floor_attempts: int = 0
    corrections: list[list[str]] = field(default_factory=list)
    stopped_at: str = ""

    @property
    def grounded(self) -> bool:
        """Whether the floors rest on a measurement rather than on a prior.

        This is what decides if the rendered YAML carries a `TODO(review)` on
        the floor or a PROVEN note — so it must mean "measured and accepted",
        never merely "a probe ran".
        """
        return (self.probe is not None and self.probe.usable
                and self.floors is not None and not self.floor_problems)

    @property
    def ok(self) -> bool:
        return (self.draft is not None and not self.draft.refused
                and self.report is not None and self.report.ok)


# --------------------------------------------------------------------------
# orchestration
# --------------------------------------------------------------------------


def author_from_suggestion(suggestion: Suggestion, ctx: AuthoringContext, llm: Any, *,
                           conn: Any = None, watch_id: str | None = None,
                           schema: str | None = None,
                           max_draft_retries: int = MAX_DRAFT_RETRIES,
                           max_floor_retries: int = MAX_FLOOR_RETRIES) -> LoopOutcome:
    """Run the loop. Returns without writing anything — the caller renders.

    `conn` is optional and its absence is not an error: authoring must still
    work against an unreachable database, it just cannot ground the floors. The
    outcome says which happened, and `grounded` is what the renderer reads.
    """
    outcome = LoopOutcome(suggestion=suggestion)

    if not suggestion.available:
        outcome.stopped_at = "suggestion"
        outcome.floor_problems = [suggestion.blocked_reason or "suggestion unavailable"]
        return outcome

    h = horizon(suggestion.horizon)
    if h is None:
        outcome.stopped_at = "suggestion"
        outcome.floor_problems = [f"unknown horizon {suggestion.horizon!r}"]
        return outcome

    # --- propose_watch + lint_watch -------------------------------------
    # The rules already chose the tables from proven cardinality, so pass 1 of
    # `author_watch` is skipped and its budget goes to drafting instead.
    ctx.candidate_tables = set(suggestion.tables)
    correction: list[str] | None = None

    for attempt in range(max_draft_retries + 1):
        outcome.draft_attempts = attempt + 1
        draft = draft_watch(suggestion.question, suggestion.tables, ctx, llm, correction)
        # The horizon was a click, not a proposal. Whatever the model returned
        # for the cadence, the button said daily-or-monthly and that is what the
        # user chose; letting the draft override it would make the two buttons
        # indistinguishable in the file they produce.
        draft.schedule = h.schedule
        if watch_id:
            draft.id = watch_id
        outcome.draft = draft

        if draft.refused:
            outcome.stopped_at = "propose_watch"
            return outcome

        outcome.report = validate(draft, ctx)
        if outcome.report.ok:
            break
        correction = outcome.report.messages()
        outcome.corrections.append(correction)
    else:
        outcome.stopped_at = "lint_watch"
        return outcome

    # --- probe_data ------------------------------------------------------
    # Neither of these is a failure of the draft: it is complete and lint-clean.
    # They only mean the floors stay a review item rather than becoming PROVEN,
    # which is what `grounded` reports and what the renderer reads.
    if conn is None:
        outcome.stopped_at = "probe_data"
        outcome.floor_problems = [
            "no database connection — floors cannot be grounded and are left for review"]
        return outcome

    if not suggestion.probeable:
        outcome.stopped_at = "probe_data"
        outcome.floor_problems = [
            f"{suggestion.measure_table}.{suggestion.measure} and "
            f"{suggestion.time_table}.{suggestion.time_column} are on different "
            f"tables; probing across the join is the extract's job, so the floors "
            f"are left for review"]
        return outcome

    outcome.probe = probe_measure(
        conn, table=suggestion.measure_table,
        measure=suggestion.measure, time_column=suggestion.time_column,
        dimension=_same_table_dimension(suggestion), schema=schema)

    if not outcome.probe.usable:
        outcome.stopped_at = "probe_data"
        outcome.floor_problems = list(outcome.probe.notes) or [
            "the probe measured too little to ground a floor"]
        return outcome

    # --- ground_floors + verify_floors ----------------------------------
    floor_correction: list[str] | None = None
    for attempt in range(max_floor_retries + 1):
        outcome.floor_attempts = attempt + 1
        proposal = ground_floors(outcome.probe, suggestion.question, llm, floor_correction)
        outcome.floors = proposal
        problems = verify_floors(proposal, outcome.probe)
        outcome.floor_problems = problems
        if not problems:
            break
        floor_correction = problems
        outcome.corrections.append(problems)
    else:
        outcome.stopped_at = "verify_floors"
        return outcome

    outcome.draft.materiality = Materiality(
        min_relative_change=outcome.floors.min_relative_change,
        min_absolute_value=outcome.floors.min_absolute_value,
    )
    # The floors changed the watch, so the rule chain sees the final object
    # rather than the one that happened to be linted three steps ago.
    outcome.report = validate(outcome.draft, ctx)
    outcome.stopped_at = "" if outcome.report.ok else "lint_watch"
    return outcome


def _same_table_dimension(suggestion: Suggestion) -> str | None:
    """The dimension, but only when it lives on the table being probed.

    Probing the measure's own table without the grouping still measures the
    right measure over the right period — it just measures it in aggregate,
    which is a weaker but honest basis for a floor.
    """
    if suggestion.dimension and suggestion.dimension_table == suggestion.measure_table:
        return suggestion.dimension
    return None


def provenance_for(outcome: LoopOutcome) -> dict[str, str]:
    """The comment block each generated value carries into review."""
    notes: dict[str, str] = {
        "datasets": "chosen by rule from proven join cardinality",
        "schedule": f"{outcome.suggestion.horizon} horizon — set by the button, not the model",
    }
    if outcome.grounded and outcome.probe and outcome.floors:
        volatility = outcome.probe.relative_change
        scale = outcome.probe.absolute
        assert volatility is not None and scale is not None
        notes["min_relative_change"] = (
            f"PROVEN against {outcome.probe.observations:,} group-periods: "
            f"median move {volatility.p50:.1%}, p75 {volatility.p75:.1%}")
        notes["min_absolute_value"] = (
            f"PROVEN: per-period group totals p25 {scale.p25:,.0f}, "
            f"median {scale.p50:,.0f}")
    return notes
