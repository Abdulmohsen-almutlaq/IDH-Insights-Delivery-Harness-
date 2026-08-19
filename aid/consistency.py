"""Cross-table checks — the questions no single table's semantics can answer.

`describe_table` works one table at a time, and `describe_many` runs them
concurrently and independently. That is the right shape for the work: proving a
grain is a question about one table's rows. But it means nothing ever compares
the answers, and a warehouse's worst semantic bugs live exactly there — the same
concept described two different ways in two files, each internally consistent.

This module reads the promoted (or draft) semantics as a set and asks what only
the set can be asked.

**The rule that is tempting and wrong** is "a column with the same name must
have the same role everywhere". Checked against a real schema it fires on every
ordinary foreign key: `customer_id` is unique in `olist_customers` — a key — and
non-unique in `olist_orders` — a dimension. That is not an inconsistency, it is
the definition of the relationship. On the Olist catalog that rule flags 4 of 5
shared columns, all of them correct, which would make review harder rather than
easier. So role is checked *modulo* the foreign-key pattern, and the two things
that genuinely must agree — `unit` and `additive` — are checked strictly.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from aid.data import SEMANTICS_DIR

# Roles that describe an identifier. A column may legitimately be a key in the
# table it identifies and a dimension in the tables that reference it, so these
# two are interchangeable across files. `measure` is not: a column that is a
# quantity in one table and an identifier in another is a real contradiction.
IDENTIFIER_ROLES = {"key", "dimension"}


@dataclass(frozen=True)
class Inconsistency:
    """One disagreement between two files, with both sides named.

    Both sides, always. "unit disagrees for price" sends a reviewer to open
    every file that has a `price`; naming the tables and the values is the
    difference between a finding and a chore.
    """

    column: str
    field: str
    detail: str
    tables: tuple[str, ...]
    severity: str = "error"

    def __str__(self) -> str:
        return f"[{self.severity}] {self.column}.{self.field}: {self.detail}"


def _load(directory: Path, include_drafts: bool) -> dict[str, dict[str, Any]]:
    """Every table's semantics, keyed by table name.

    Drafts are opt-in. A draft is by definition not yet agreed, so checking one
    against a promoted file reports disagreements that review has not had a
    chance to resolve — useful while authoring, noise in CI.
    """
    out: dict[str, dict[str, Any]] = {}
    for path in sorted(directory.glob("*.yaml")):
        is_draft = path.name.startswith("_draft_")
        if is_draft and not include_drafts:
            continue
        try:
            doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError:
            continue                       # a broken file is `aid semantics lint`'s problem
        table = doc.get("table") or path.stem.removeprefix("_draft_")
        out[str(table)] = doc
    return out


def check_consistency(directory: Path | None = None, *,
                      include_drafts: bool = False) -> list[Inconsistency]:
    """Disagreements between the semantics files, as a set. Empty means agreed."""
    docs = _load(directory or SEMANTICS_DIR, include_drafts)

    # column name -> [(table, its declaration)]
    uses: dict[str, list[tuple[str, dict[str, Any]]]] = defaultdict(list)
    for table, doc in docs.items():
        for name, spec in (doc.get("columns") or {}).items():
            if isinstance(spec, dict):
                uses[str(name)].append((table, spec))

    found: list[Inconsistency] = []
    for column, appearances in sorted(uses.items()):
        if len(appearances) < 2:
            continue
        found.extend(_compare(column, appearances))
    return found


def _compare(column: str, appearances: list[tuple[str, dict[str, Any]]]) -> list[Inconsistency]:
    out: list[Inconsistency] = []
    tables = tuple(t for t, _ in appearances)

    # -- type. A shared name with two storage types is either two unrelated
    #    columns that collided, or a genuine modelling error. Either way the
    #    join the catalog proved between them is not what it appears to be.
    types = {str(spec.get("type")) for _, spec in appearances if spec.get("type")}
    if len(types) > 1:
        out.append(Inconsistency(
            column, "type", f"declared as {sorted(types)} across {list(tables)}. A shared "
            f"name with two types is either a name collision or a broken join.", tables))

    # -- unit. Strict: the same quantity measured in two units, silently summed
    #    across a join, is the arithmetic error that reconciles against itself.
    units = {str(spec["unit"]) for _, spec in appearances if spec.get("unit")}
    if len(units) > 1:
        out.append(Inconsistency(
            column, "unit", f"declared as {sorted(units)} across {list(tables)}. Summing "
            f"across a join would add two different quantities.", tables))

    # -- additive. Strict, and the expensive one: if one file says a column may
    #    be summed and another says it may not, every aggregate over it is
    #    unverifiable no matter which table it was read from.
    additives = {bool(spec["additive"]) for _, spec in appearances
                 if spec.get("additive") is not None}
    if len(additives) > 1:
        summable = [t for t, s in appearances if s.get("additive")]
        out.append(Inconsistency(
            column, "additive", f"summable in {summable} but not in "
            f"{[t for t in tables if t not in summable]}. One of the two is wrong, and "
            f"nothing downstream can tell which.", tables))

    # -- role, modulo the foreign-key pattern. key-here/dimension-there is what
    #    a foreign key looks like, so only a measure/identifier split is flagged.
    roles = {str(spec.get("role")) for _, spec in appearances if spec.get("role")}
    if len(roles) > 1 and not roles <= IDENTIFIER_ROLES:
        out.append(Inconsistency(
            column, "role", f"declared as {sorted(roles)} across {list(tables)}. A column "
            f"that is a quantity in one table and an identifier in another cannot be "
            f"both.", tables))

    return out
