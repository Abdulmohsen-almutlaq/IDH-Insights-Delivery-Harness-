"""Turning a generated file's review markers into decisions a person can make.

A reviewer should not have to read YAML to review. What they actually need is
the short list of places where the file is *not* proven — the values a model
guessed and the judgement calls it deferred — with each one's basis and a way to
accept it or change it.

So the generated files carry **anchored markers**:

    # TODO(review)[materiality.min_absolute_value]: confirm this floor
    # GUESSED[columns.price.unit]: inferred from the column name

The path in brackets is what makes this possible: it names the field the marker
governs, so a comment can be turned into a structured decision without parsing
prose or guessing which key a floating comment belongs to.

They stay **comments** deliberately. A comment cannot be parsed into behaviour,
so `promote` refusing while any TODO remains is a guarantee nothing downstream
can route around — which is exactly what would be lost by moving these into
data fields the model emits.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Literal

import yaml

from aid.authoring.render import scalar

MarkerKind = Literal["todo", "guessed", "suspect"]

# `# KIND[dotted.path]: message`  — the path is optional so an unanchored
# marker in a hand-edited file is still reported rather than silently dropped.
MARKER_RE = re.compile(
    r"^(?P<indent>\s*)#\s*(?P<kind>TODO\(review\)|GUESSED|SUSPECT)"
    r"(?:\[(?P<path>[^\]]+)\])?\s*:?\s*(?P<message>.*)$"
)

KIND_BY_TOKEN = {"TODO(review)": "todo", "GUESSED": "guessed", "SUSPECT": "suspect"}

# What a field accepts, keyed by its last path segment. Pragmatic rather than
# schema-driven: these files have a small, known vocabulary, and a full schema
# would have to be kept in step with two renderers to earn its keep.
FIELD_TYPES: dict[str, str] = {
    "additive": "boolean",
    "min_absolute_value": "number",
    "min_relative_change": "number",
    "max_extract_rows": "number",
    "repeat_window_days": "number",
    "tolerance": "number",
    "grain_keys": "list",
    "dimensions": "list",
    "required_columns": "list",
    "never_sum": "list",
    "role": "enum",
    "agg": "enum",
    "time_column": "string",
    "schedule": "string",
}

ENUM_CHOICES: dict[str, list[str]] = {
    "role": ["key", "dimension", "measure", "timestamp", "metadata"],
    "agg": ["sum", "count", "mean", "min", "max"],
}

# Fields whose value is a column name, or a set of them. Their choices come
# from the profiled table rather than from a fixed vocabulary, so the reviewer
# picks from what exists instead of typing a name that may not.
COLUMN_VALUED_FIELDS = {"grain_keys", "never_sum", "time_column", "dimensions"}

# Human labels for the fields that come up most. Anything absent falls back to
# the path itself, which is ugly but never wrong.
FIELD_LABELS: dict[str, str] = {
    "min_absolute_value": "Absolute materiality floor",
    "min_relative_change": "Relative materiality floor",
    "additive": "Safe to sum?",
    "grain_keys": "Grain — what makes one row unique",
    "unit": "Unit",
    "meaning": "What this column means",
    "description": "Table description",
    "time_column": "Time axis",
    "role": "Column role",
}


@dataclass
class ColumnFact:
    """One column, as evidence for a decision about it.

    Grain is the case this exists for. Asking someone to name the columns that
    make a row unique, without showing them how many distinct values each
    column holds over how many rows, is asking them to guess — and a guessed
    grain is the one thing this whole subsystem is built to prevent. With the
    numbers in front of them, "19,015 distinct over 1,000,163 rows" answers the
    question before it has to be asked.
    """

    name: str
    type: str = ""
    n_distinct: int | None = None
    rows: int | None = None
    null_rate: float | None = None
    is_unique: bool = False
    note: str = ""

    def public(self) -> dict[str, Any]:
        return {
            "name": self.name, "type": self.type, "n_distinct": self.n_distinct,
            "rows": self.rows, "null_rate": self.null_rate,
            "is_unique": self.is_unique, "note": self.note,
        }


@dataclass
class ReviewItem:
    """One decision, extracted from one marker."""

    path: str
    kind: MarkerKind
    message: str
    line: int                          # 0-indexed, for the surgical edit
    label: str = ""
    field_type: str = "string"
    current: Any = None
    present: bool = False              # does the key exist in the document?
    choices: list[str] = field(default_factory=list)
    # Evidence for choosing among `choices`. Empty for every field where the
    # choice is a vocabulary rather than a column.
    facts: list[ColumnFact] = field(default_factory=list)
    # Free-form detail lines that came from the marker's own comment block —
    # for grain, the candidate key sets that were tested and why each failed.
    detail: list[str] = field(default_factory=list)

    @property
    def blocking(self) -> bool:
        """Only TODOs stop promotion. A GUESSED value is usable as-is —
        flagging it is about drawing the eye, not withholding the file."""
        return self.kind == "todo"

    def public(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "kind": self.kind,
            "message": self.message,
            "label": self.label or self.path,
            "field_type": self.field_type,
            "current": self.current,
            "present": self.present,
            "choices": self.choices,
            "facts": [f.public() for f in self.facts],
            "detail": self.detail,
            "blocking": self.blocking,
        }


def _walk(doc: Any, path: str) -> tuple[Any, bool]:
    """Resolve a dotted path. Returns (value, found)."""
    node = doc
    for segment in path.split("."):
        if not isinstance(node, dict) or segment not in node:
            return None, False
        node = node[segment]
    return node, True


def _detail_block(lines: list[str], index: int) -> list[str]:
    """The comment lines beneath a marker, as plain text.

    They carry the reason the decision is being asked for — for grain, the
    candidate key sets that were tested and the duplicate counts that killed
    them. That is the most useful thing a reviewer can be shown, and leaving it
    buried in the raw file is what forces them to open the raw file.
    """
    out: list[str] = []
    cursor = index + 1
    while cursor < len(lines):
        stripped = lines[cursor].strip()
        if not stripped.startswith("#") or MARKER_RE.match(lines[cursor]):
            break
        out.append(stripped.lstrip("#").strip())
        cursor += 1
    return [line for line in out if line]


def extract_items(text: str, facts: list[ColumnFact] | None = None) -> list[ReviewItem]:
    """Every unresolved decision in a generated file, in document order.

    `facts` are the profiled columns of the table this file describes, when the
    caller has them. They turn "name the grain keys" from a free-text field
    into a choice among real columns with real cardinalities attached.
    """
    try:
        doc = yaml.safe_load(text) or {}
    except yaml.YAMLError:
        doc = {}

    column_facts = facts or []
    items: list[ReviewItem] = []
    for index, line in enumerate(text.splitlines()):
        match = MARKER_RE.match(line)
        if not match:
            continue
        kind = KIND_BY_TOKEN.get(match.group("kind"))
        if kind is None:
            continue

        path = (match.group("path") or "").strip()

        # An unanchored GUESSED/SUSPECT is prose, not a decision — the legend at
        # the top of every generated file is written in exactly that shape
        # ("# GUESSED  a model read the column name"), and listing it as
        # something to decide buries the real items. TODOs are kept even
        # unanchored: drafts generated before anchoring existed still carry
        # them, and they still block promotion, so they must stay clearable.
        if not path and kind != "todo":
            continue

        leaf = path.rsplit(".", 1)[-1] if path else ""
        current, present = _walk(doc, path) if path else (None, False)

        # A column-valued field is chosen FROM the table, not typed. Handing the
        # profiled columns over turns it into a pick-list backed by evidence.
        column_valued = leaf in COLUMN_VALUED_FIELDS and column_facts
        choices = ([f.name for f in column_facts] if column_valued
                   else ENUM_CHOICES.get(leaf, []))

        items.append(ReviewItem(
            path=path or f"<unanchored:{index}>",
            kind=kind,                                     # type: ignore[arg-type]
            message=match.group("message").strip(),
            line=index,
            label=FIELD_LABELS.get(leaf, leaf.replace("_", " ") or "unanchored note"),
            field_type=FIELD_TYPES.get(leaf, "string"),
            current=current,
            present=present,
            choices=choices,
            facts=list(column_facts) if column_valued else [],
            detail=_detail_block(text.splitlines(), index),
        ))
    return items


# --------------------------------------------------------------------------
# applying a decision
# --------------------------------------------------------------------------


class ReviewError(ValueError):
    """A decision that cannot be applied to this text."""


def _value_line(indent: str, key: str, value: Any) -> str:
    return f"{indent}{key}: {scalar(value)}"


def _find_key_line(lines: list[str], key: str, start: int) -> int | None:
    """The line declaring `key`, searched outward from the marker.

    Outward rather than forward: the renderer usually puts the marker *above*
    the value it annotates, but a trailing `# GUESSED` comment sits on the same
    line, and a hand-edited file may have moved either. Nearest wins, which is
    the right answer in every layout these files actually take.
    """
    pattern = re.compile(rf"^(\s*){re.escape(key)}\s*:")
    for offset in range(0, 12):
        for candidate in {start + offset, start - offset}:
            if 0 <= candidate < len(lines) and pattern.match(lines[candidate]):
                return candidate
    return None


def apply_decision(text: str, path: str, action: str, value: Any = None) -> str:
    """Resolve one marker. Returns the new text.

    `accept` keeps the value and drops the marker. `set` writes a new value and
    drops the marker. Either way the marker goes — that is what "resolved"
    means, and leaving it would keep blocking promotion after the decision was
    made.
    """
    if action not in {"accept", "set"}:
        raise ReviewError(f"unknown action {action!r}")

    lines = text.splitlines()
    items = {item.path: item for item in extract_items(text)}
    item = items.get(path)
    if item is None:
        raise ReviewError(f"no unresolved marker for {path!r}")

    marker_indent = MARKER_RE.match(lines[item.line]).group("indent")   # type: ignore[union-attr]
    key = path.rsplit(".", 1)[-1]

    # A marker with no path anchors nothing — it is either hand-written or came
    # from a file generated before anchoring existed. It can be acknowledged and
    # cleared, but there is no field to write, so `set` has nothing to act on.
    unanchored = path.startswith("<unanchored:")

    if action == "accept":
        if not item.present and not unanchored:
            raise ReviewError(
                f"{path!r} has no value to accept — the field is absent from the file, "
                f"so it has to be set rather than confirmed")
        return "\n".join(_drop_marker(lines, item.line)) + "\n"

    if unanchored:
        raise ReviewError(
            "this note is not tied to a field, so there is nothing to set. Acknowledge it, "
            "or edit the file directly.")

    # action == "set"
    key_line = _find_key_line(lines, key, item.line) if item.present else None
    if key_line is not None:
        indent = re.match(r"^(\s*)", lines[key_line]).group(1)          # type: ignore[union-attr]
        # Preserve any trailing comment that is not itself a marker; it may be
        # a proof ("PROVEN unique over 112,650 rows") worth keeping.
        _, _, trailing = lines[key_line].partition("#")
        keep = f"   # {trailing.strip()}" if trailing and not MARKER_RE.match(f"#{trailing}") else ""
        lines[key_line] = _value_line(indent, key, value) + keep
        return "\n".join(_drop_marker(lines, item.line)) + "\n"

    # The field is absent — the marker stands in for it. Replace it in place so
    # the new key lands at exactly the indent the renderer intended.
    lines[item.line] = _value_line(marker_indent, key, value)
    return "\n".join(lines) + "\n"


def _drop_marker(lines: list[str], index: int) -> list[str]:
    """Remove the marker and the explanatory comment block beneath it.

    The follow-on lines exist only to explain the decision being asked for
    ("Below this a move is too small to act on..."), so leaving them behind
    after it has been made turns the file into a record of old questions.
    Comment lines that are themselves markers belong to another decision and
    are left alone.
    """
    end = index + 1
    while end < len(lines):
        stripped = lines[end].strip()
        if not stripped.startswith("#") or MARKER_RE.match(lines[end]):
            break
        end += 1
    return lines[:index] + lines[end:]


def apply_decisions(text: str, decisions: list[dict[str, Any]]) -> str:
    """Apply several decisions, re-parsing between each.

    Sequential rather than batched because every edit shifts line numbers, and
    an item's `line` is what locates it. Re-extracting each time costs a YAML
    parse and removes a whole class of off-by-one bug.
    """
    for decision in decisions:
        text = apply_decision(
            text,
            path=decision["path"],
            action=decision.get("action", "accept"),
            value=decision.get("value"),
        )
    return text
