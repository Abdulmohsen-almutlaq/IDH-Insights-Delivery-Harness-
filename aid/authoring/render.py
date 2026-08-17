"""Rendering a draft to reviewable YAML.

`yaml.safe_dump` is not usable here: it cannot emit comments, and the comments
*are* the review surface. A reviewer's whole job is deciding which lines to
believe, so each generated value carries how it was arrived at — PROVEN by a
query, GUESSED by a model, or SUSPECT.

The trade is that structure comes from a template string, which means quoting is
now our problem. Every scalar goes through `yaml.safe_dump` individually, and the
finished text is parsed back and re-validated before anything is written
(`rules.validate_rendered`). A question containing a colon must not be able to
produce a file that loads as something other than what was validated.
"""

from __future__ import annotations

from typing import Any, Iterable

import yaml

from .models import TODO_MARKER, DraftWatch

# Rendered lines are wrapped so a reviewer reads them without scrolling; the
# comment column is where the PROVEN/GUESSED labels live.
_COMMENT_COLUMN = 34


# safe_dump line-wraps at 80 columns by default. That is fine for a whole
# document and catastrophic for a scalar being pasted into a template: the
# continuation line lands at the wrong indent and the file stops parsing, or
# worse, parses as something else. Every dump here is one scalar, so wrapping is
# never wanted.
_NO_WRAP = 1 << 30


def scalar(value: Any) -> str:
    """One YAML scalar, quoted by the YAML library rather than by us."""
    return yaml.safe_dump(value, default_flow_style=True, allow_unicode=True,
                          sort_keys=False, width=_NO_WRAP).strip().rstrip("...").strip()


def flow_list(values: Iterable[Any]) -> str:
    """`[a, b, c]` — flow style keeps a dimension list on one reviewable line."""
    items = list(values)
    return yaml.safe_dump(items, default_flow_style=True, allow_unicode=True,
                          sort_keys=False, width=_NO_WRAP).strip()


def block_text(value: str, indent: int = 2) -> str:
    """A folded block for prose. Avoids quoting questions that contain colons,
    quotes and apostrophes all at once."""
    pad = " " * indent
    words, lines, current = value.split(), [], ""
    for word in words:
        if len(current) + len(word) + 1 > 72:
            lines.append(current)
            current = word
        else:
            current = f"{current} {word}".strip()
    if current:
        lines.append(current)
    body = "\n".join(f"{pad}{line}" for line in lines)
    return f">-\n{body}"


def annotate(line: str, comment: str) -> str:
    """Append an aligned trailing comment, or put it on its own line when the
    value is already long enough that aligning would push past a terminal."""
    if not comment:
        return line
    if len(line) >= _COMMENT_COLUMN + 20:
        indent = " " * (len(line) - len(line.lstrip()))
        return f"{indent}# {comment}\n{line}"
    return f"{line.ljust(_COMMENT_COLUMN)} # {comment}"


def render_watch_yaml(draft: DraftWatch, *, provenance: dict[str, str] | None = None,
                      source_question: str = "",
                      grounded_floors: bool = False) -> str:
    """Render a draft as an annotated watch file.

    `provenance` maps a field name to the one-line justification shown beside
    it. Missing entries render bare, which is honest — a value with no stated
    basis is one a reviewer should look at harder, not less.

    `grounded_floors` says the materiality floors were measured against the real
    distribution and accepted by the floor gate, so the review marker on
    `min_absolute_value` is dropped. It must never be set merely because a probe
    ran: the marker is the only thing standing between a guessed threshold and a
    live watch, and a reviewer who finds one unresolved item that was already
    checked learns to skim past the ones that were not.
    """
    notes = provenance or {}
    out: list[str] = []
    add = out.append

    add("# GENERATED DRAFT — not runnable until promoted.")
    add("#")
    add("# `_`-prefixed files are skipped by the runner and the CLI, so this file is")
    add("# structurally inert until `aid watch promote` renames it. Review is a rename,")
    add("# not a convention anyone can forget.")
    add("#")
    if source_question:
        add(f"# Asked: {source_question}")
    if draft.rationale:
        add("#")
        for line in _wrap(draft.rationale, 74):
            add(f"# {line}")
    # Deliberately does not spell the marker out: `unresolved_todos` scans for
    # the literal string, so a line explaining the convention would report
    # itself as an outstanding item and never be resolvable.
    add("# Any review marker below blocks promotion until a human resolves it.")
    add("")

    add(f"id: {scalar(draft.id)}")
    add(annotate(f"schedule: {scalar(draft.schedule)}", notes.get("schedule", "")))
    add(f"question: {block_text(draft.question)}")
    add("")

    add(annotate(f"datasets: {flow_list(draft.datasets)}", notes.get("datasets", "")))
    add(annotate(f"dimensions: {flow_list(draft.dimensions)}", notes.get("dimensions", "")))
    add("")

    add("# The extract's output contract. The model writes the SQL; the watch owns the")
    add("# column names, because control totals, dimensions and the time axis all refer")
    add("# to them by name. validate_sql rejects a SELECT that does not alias to these.")
    add(f"required_columns: {flow_list(draft.required_columns)}")
    add("")

    add("materiality:")
    m = draft.materiality
    rel = m.min_relative_change if m else 0.10
    absolute = m.min_absolute_value if m else 0.0
    add(annotate(f"  min_relative_change: {scalar(rel)}", notes.get("min_relative_change", "")))
    if grounded_floors:
        # Measured and gate-checked. A marker here would be asking a human to
        # re-decide something a query already settled.
        add(f"  # {notes.get('min_absolute_value', 'measured against the real distribution')}")
    else:
        # Anchored to the field it governs, so the review UI can turn it into a
        # single accept-or-change decision instead of showing the whole file.
        add(f"  # {TODO_MARKER}[materiality.min_absolute_value]: "
            f"{notes.get('min_absolute_value', 'confirm this floor against the data scale')}")
    add("  # Below this a move is too small to act on regardless of its percentage.")
    add("  # Leaving it at 0 means a 40% swing on a negligible base fires forever.")
    add(f"  min_absolute_value: {scalar(absolute)}")
    add("")

    if draft.control_totals:
        add("control_totals:")
        add("  # Computed by the harness from the extract and never shown to the agent.")
        add("  # The agent reports its own figure; a mismatch means its aggregation is wrong.")
        for ct in draft.control_totals:
            add(f"  - metric: {scalar(ct.metric)}")
            add(annotate(f"    column: {scalar(ct.column)}", "column in the EXTRACT"))
            add(f"    agg: {scalar(ct.agg)}")
            add(f"    tolerance: {scalar(ct.tolerance)}")
            if ct.dataset:
                add(f"    dataset: {scalar(ct.dataset)}")
            if ct.source_column:
                add(annotate(f"    source_column: {scalar(ct.source_column)}",
                             notes.get("source_column", "what the additivity gate follows")))
            else:
                add(f"    # {TODO_MARKER}: set source_column so `aid watch lint` can audit")
                add("    # additivity. Without it the gate reports UNAUDITABLE and cannot")
                add("    # tell a genuine measure from a ratio.")
        add("")

    add("suppression:")
    add(annotate(f"  repeat_window_days: {scalar(draft.suppression.repeat_window_days)}",
                 "same finding stays quiet this long"))
    add("")
    add(annotate(f"max_extract_rows: {scalar(draft.max_extract_rows)}",
                 notes.get("max_extract_rows", "")))
    add("")

    return "\n".join(out)


def _wrap(text: str, width: int) -> list[str]:
    words, lines, current = text.split(), [], ""
    for word in words:
        if len(current) + len(word) + 1 > width:
            lines.append(current)
            current = word
        else:
            current = f"{current} {word}".strip()
    if current:
        lines.append(current)
    return lines
