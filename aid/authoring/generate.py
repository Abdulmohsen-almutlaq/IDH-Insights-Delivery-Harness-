"""Plain English in, reviewable watch draft out.

Two model calls, deliberately, rather than one.

Retrieval and drafting are different problems. Choosing tables needs a wide,
shallow view of the whole schema; drafting needs a narrow, deep view of four
tables' semantics. Fusing them means either showing full semantics for three
hundred tables — which does not fit and would bury the four that matter — or
choosing tables from one-line summaries too thin to draft against.

Splitting also makes the expensive half cheap: the catalog block in pass 1 is
byte-identical for every question asked against a given schema, so it sits at the
front of the prompt as a cache prefix. On DeepSeek a cache hit is 0.0028 against
0.14 per 1M tokens, which is what makes holding a large schema in context
affordable at all.

Keyword search was the obvious alternative and it is the wrong tool: it matches
letters, not meaning. This schema is unusually friendly — `price`, `customer_state`
— and grep works on it by luck. A real warehouse names that column
`FCT_SLS_TXN.AMT_NET_1`, where grepping "revenue" returns nothing at all.
Retrieval has to run on descriptions, which is why the schema must be described
before any of this is usable.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any

from pydantic import BaseModel, Field

from aid.prompts import get_prompt

from .models import AuthoringContext, DraftWatch, LintReport
from .rules import validate

MAX_DRAFT_RETRIES = 2


# --------------------------------------------------------------------------
# Pass 1 — retrieval
# --------------------------------------------------------------------------


class TableChoice(BaseModel):
    table: str
    why: str = Field(description="measure, dimension, time axis, or join path.")


class TableSelection(BaseModel):
    unsupported: str | None = Field(
        default=None,
        description="Reason the question cannot be answered by any of these tables.",
    )
    tables: list[TableChoice] = Field(default_factory=list)

    @property
    def refused(self) -> bool:
        return bool(self.unsupported and self.unsupported.strip())

    def names(self) -> list[str]:
        return [choice.table for choice in self.tables]


def _catalog_block(ctx: AuthoringContext) -> str:
    """One line per table. This is the cache prefix, so it must be stable —
    derived only from the catalog and semantics, never from the question."""
    if ctx.catalog is None:
        return "  (no catalog — run `aid catalog build`)"

    lines = []
    for profile in sorted(ctx.catalog.tables, key=lambda t: t.name):
        semantics = ctx.semantics_for(profile.name)
        if not semantics:
            continue                       # listed under blocked instead
        grain = semantics.get("grain_keys") or []
        columns = semantics.get("columns") or {}
        measures = [name for name, spec in columns.items()
                    if isinstance(spec, dict) and spec.get("additive") is True]
        dimensions = [name for name, spec in columns.items()
                      if isinstance(spec, dict) and spec.get("role") == "dimension"]
        time_column = semantics.get("time_column")

        lines.append(f"  {profile.name}  ({profile.row_count:,} rows)")
        lines.append(f"      one row = {semantics.get('grain') or 'undeclared'}")
        lines.append(f"      grain_keys={grain}")
        if measures:
            lines.append(f"      summable={measures}")
        if dimensions:
            lines.append(f"      group_by={dimensions[:12]}")
        lines.append(f"      time_column={time_column or 'NONE — needs another table for dates'}")
    return "\n".join(lines) or "  (no documented tables)"


def _blocked_block(ctx: AuthoringContext) -> str:
    if ctx.catalog is None:
        return "  (unknown)"
    blocked = [t.name for t in ctx.catalog.tables if not ctx.semantics_for(t.name)]
    if not blocked:
        return "  (none)"
    return "\n".join(f"  {name}  — no declared grain" for name in sorted(blocked))


def select_tables(question: str, ctx: AuthoringContext, llm: Any,
                  correction: list[str] | None = None) -> TableSelection:
    prompt = get_prompt("select_tables")
    user = prompt.render_user(
        question=question,
        today=date.today().isoformat(),
        catalog=_catalog_block(ctx),
        blocked_tables=_blocked_block(ctx),
        errors=correction,
    )
    return llm.structured(system=prompt.system, user=user, schema=TableSelection)


# --------------------------------------------------------------------------
# Pass 2 — drafting
# --------------------------------------------------------------------------


def _candidates_block(tables: list[str], ctx: AuthoringContext) -> str:
    """Full semantics for the chosen tables.

    `grain`, `grain_keys`, `never_sum`, `time_column` and `warnings` are never
    truncated — they are the safety content and they are small. Only the column
    map is capped, and only on tables wide enough that it would crowd them out.
    """
    import yaml

    blocks = []
    for table in tables:
        semantics = ctx.semantics_for(table)
        if not semantics:
            blocks.append(f"### {table}\n  (no semantics — must not be used)")
            continue

        # No join_keys: relationships are not a per-table fact and no longer
        # live in these files. `_join_graph_block` below renders them once,
        # from the proven catalog, for all the chosen tables together.
        safety = {key: semantics.get(key) for key in
                  ("grain", "grain_keys", "never_sum", "time_column", "warnings")
                  if semantics.get(key) is not None}
        columns = semantics.get("columns") or {}
        capped = dict(list(columns.items())[:40])
        omitted = len(columns) - len(capped)

        body = yaml.safe_dump({**safety, "columns": capped}, sort_keys=False,
                              allow_unicode=True, width=100)
        note = f"\n  ... {omitted} further column(s) omitted" if omitted > 0 else ""
        blocks.append(f"### {table}\n{body}{note}")
    return "\n".join(blocks)


def _join_graph_block(tables: list[str], ctx: AuthoringContext) -> str:
    """Proven cardinality between the chosen tables, fan-out first.

    Ordering is not cosmetic: the fan-out lines are the ones that change the
    draft, and a model that stops reading has read them.
    """
    if ctx.catalog is None:
        return "  (no catalog — cardinality unknown)"

    wanted = set(tables)
    relevant = [j for j in ctx.catalog.joins
                if j.left in wanted and j.right in wanted]
    if not relevant:
        return "  (no shared keys between the selected tables)"

    relevant.sort(key=lambda j: not j.fans_out)
    return "\n".join(
        f"  {'!! ' if j.fans_out else '   '}{j.left} <-> {j.right} on {j.key}: {j.explain()}"
        for j in relevant)


def draft_watch(question: str, tables: list[str], ctx: AuthoringContext, llm: Any,
                correction: list[str] | None = None) -> DraftWatch:
    prompt = get_prompt("draft_watch")
    user = prompt.render_user(
        question=question,
        today=date.today().isoformat(),
        candidates=_candidates_block(tables, ctx),
        join_graph=_join_graph_block(tables, ctx),
        errors=correction,
    )
    return llm.structured(system=prompt.system, user=user, schema=DraftWatch)


# --------------------------------------------------------------------------
# Orchestration
# --------------------------------------------------------------------------


@dataclass
class AuthoringOutcome:
    """Everything that happened, whether or not it worked.

    A failed attempt is kept rather than discarded: the most useful thing to
    show someone whose question could not be turned into a watch is the draft
    that nearly worked and the specific rule that stopped it.
    """

    question: str
    selection: TableSelection | None = None
    draft: DraftWatch | None = None
    report: LintReport | None = None
    attempts: int = 0
    corrections: list[list[str]] = field(default_factory=list)

    @property
    def refused(self) -> bool:
        if self.selection is not None and self.selection.refused:
            return True
        return self.draft is not None and self.draft.refused

    @property
    def refusal_reason(self) -> str:
        if self.selection is not None and self.selection.refused:
            return self.selection.unsupported or ""
        if self.draft is not None and self.draft.refused:
            return self.draft.unsupported or ""
        return ""

    @property
    def ok(self) -> bool:
        return (self.draft is not None and not self.refused
                and self.report is not None and self.report.ok)


def author_watch(question: str, ctx: AuthoringContext, llm: Any, *,
                 watch_id: str | None = None,
                 max_retries: int = MAX_DRAFT_RETRIES,
                 on_selection: Any = None) -> AuthoringOutcome:
    """Question -> validated draft, or a clear account of why not.

    `on_selection` is called with the pass-1 result before the drafting call is
    spent. Bad retrieval is the likeliest failure and a human glancing at four
    table names is the cheapest place to catch it; returning False from the
    callback stops before the second call.

    The retry loop feeds the gate's own errors back. That works because those
    errors are deterministic facts — "these two tables are proven MANY-TO-MANY"
    is actionable in a way that "try again" is not.
    """
    outcome = AuthoringOutcome(question=question)

    outcome.selection = select_tables(question, ctx, llm)
    if outcome.selection.refused:
        return outcome

    tables = outcome.selection.names()
    if on_selection is not None and on_selection(outcome.selection) is False:
        return outcome

    # Pass 2 may only use what pass 1 was shown; the rule enforcing that needs
    # the candidate set, and it must be the retrieved set, not the whole catalog.
    ctx.candidate_tables = set(tables)

    correction: list[str] | None = None
    for attempt in range(max_retries + 1):
        outcome.attempts = attempt + 1
        draft = draft_watch(question, tables, ctx, llm, correction)
        if watch_id:
            draft.id = watch_id
        outcome.draft = draft

        if draft.refused:
            return outcome

        outcome.report = validate(draft, ctx)
        if outcome.report.ok:
            return outcome

        correction = outcome.report.messages()
        outcome.corrections.append(correction)

    return outcome
