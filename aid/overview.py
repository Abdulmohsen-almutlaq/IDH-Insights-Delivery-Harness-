"""The database in a paragraph — written once, read by everything after.

`overview.yaml` answers the question no table can answer about itself: what is
this database *for*. A small-range integer column looks identical in every
schema; whether it is a quantity to sum or a code to group by depends entirely
on what the business does, and nothing in the column says which.

That is the whole value, and it is why the file's status is ORIENTATION rather
than evidence. Nothing here is proven. It makes the model's *guesses* better,
and guesses are exactly the part a human still has to review.

**It must never win an argument.** If it contradicts a table's semantics file
or `joins.yaml`, those win — they were proven, this was written. The generator
below is given the catalog's proven facts and told to orient around them, never
to restate them: joins live in `joins.yaml`, column meanings in
`semantics/<table>.yaml`, and repeating either here recreates the drift the
three-file split exists to remove.

**One overview per workspace, never one in the package.** It describes a single
database, so it is profile-scoped like the catalog and the semantics files. An
overview written into `aid/data/` would ship one project's domain to every
other project as though it were a fact about theirs.

Two ways to get one, and they produce the same file:

* `aid catalog overview` — one model call over the built catalog.
* The admin UI — typed by a person who knows the business.

The second is better when someone knows the domain, because the traps are the
valuable part and a model can only infer traps that are visible in the schema.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field

from aid import workspace
from aid.authoring.render import scalar

# Prepended on write, never stored in the model. A reader who opens the file
# without having read this module needs the rule in front of them, and a rule
# that lives only in a docstring is a rule the next person does not see.
HEADER = """\
# ORIENTATION — not evidence, never citable.
#
# What this database is, in a paragraph, so the planner knows where to aim
# before it reads any table. Nothing here is proven and no number here may be
# reported. Column-level facts live in semantics/<table>.yaml; relationships
# live in joins.yaml. Repeating them here would recreate the drift this split
# was made to remove.
"""

RULE = (
    "Use this to decide where to look. Never quote it as a fact, never derive a "
    "number from it, never cite it as evidence. If it contradicts a table's "
    "semantics file or joins.yaml, those win — they were proven, this was written."
)


class Overview(BaseModel):
    """What a person or a model has to say about the database as a whole."""

    what_this_is: str = Field(
        description="What the business does and what the data records, in a few sentences.")
    the_spine: str = Field(
        description="The central table everything hangs off, and what hangs off it how.")
    where_the_money_is: str = Field(
        default="",
        description="Which column is the primary measure, and which lookalike is not it.")
    the_time_axis: str = Field(
        default="",
        description="Which column is THE date, and which other dates are not it.")
    known_traps: list[str] = Field(
        default_factory=list,
        description="Ways an analyst gets this database wrong. The valuable part.")
    table_roles: dict[str, str] = Field(
        default_factory=dict,
        description="One line per table: spine, fact, lookup, unusable.")


def render_overview_yaml(overview: Overview) -> str:
    """The on-disk form. Block scalars, so long prose stays readable in a diff."""

    def block(text: str, indent: str = "") -> str:
        # `>-` folds newlines and strips the trailing one. Chosen over a plain
        # quoted scalar because these values are paragraphs, and a paragraph on
        # one 400-character line is unreviewable in a pull request.
        #
        # Stripping the trailing `...` is not cosmetic. safe_dump closes a
        # block-scalar document with that marker, and leaving it in makes
        # everything after it a SECOND yaml document — which safe_load refuses,
        # so the file would render fine and then fail to load.
        wrapped = yaml.safe_dump(text.strip(), default_style=">", width=76,
                                 allow_unicode=True, sort_keys=False)
        wrapped = wrapped.strip()
        if wrapped.endswith("..."):
            wrapped = wrapped[:-3].strip()
        return wrapped.replace("\n", "\n" + indent) if indent else wrapped

    out = [HEADER, "status: ORIENTATION", f"rule: {block(RULE)}", ""]
    for field in ("what_this_is", "the_spine", "where_the_money_is", "the_time_axis"):
        value = getattr(overview, field)
        if value:
            out.append(f"{field}: {block(value)}")
            out.append("")

    if overview.known_traps:
        out.append("known_traps:")
        for trap in overview.known_traps:
            out.append("  - " + block(trap, indent="    "))
        out.append("")

    if overview.table_roles:
        out.append("table_roles:")
        for table in sorted(overview.table_roles):
            out.append(f"  {scalar(table)}: {scalar(overview.table_roles[table])}")
        out.append("")

    return "\n".join(out)


def catalog_facts(catalog: Any) -> str:
    """What the generator is allowed to reason from: proven facts only.

    Deliberately not the semantics files. Those are per-column and already
    reach the planner on their own; feeding them here invites the overview to
    restate them in different words, which is the drift the file split removed.
    """
    lines = [f"TABLES ({len(catalog.tables)})"]
    for table in catalog.tables:
        keys = catalog.grains.get(table.name)
        grain = f", proven key {keys.keys}" if keys else ", no single-column key"
        lines.append(f"- {table.name}: {table.row_count:,} rows, "
                     f"{len(table.columns)} columns{grain}")
        numeric = [c.name for c in table.columns if c.is_numeric]
        temporal = [c.name for c in table.columns if c.is_temporal]
        if numeric:
            lines.append(f"    numeric: {', '.join(numeric)}")
        if temporal:
            lines.append(f"    temporal: {', '.join(temporal)}")

    lines.append("\nPROVEN JOINS")
    for join in catalog.joins:
        lines.append(f"- {join.left} <-> {join.right} on {join.key}: {join.kind}")

    fanout = catalog.fanout_pairs()
    if fanout:
        lines.append("\nFAN-OUT RISKS (proven, and the most useful thing here)")
        for proof in fanout:
            lines.append(f"- {proof.left} x {proof.right} on {proof.key}")
    return "\n".join(lines)


def _draft_for_prompt(overview: Overview | None) -> str:
    """The running draft as the model sees it mid-loop — plain field dump, not
    the on-disk YAML. `render_overview_yaml`'s header and status comments are
    for a human reading the file later; showing them back to the model here
    would read as an instruction rather than its own last answer."""
    if overview is None:
        return "(none yet — this is the first table)"
    lines = [
        f"what_this_is: {overview.what_this_is}",
        f"the_spine: {overview.the_spine}",
        f"where_the_money_is: {overview.where_the_money_is}",
        f"the_time_axis: {overview.the_time_axis}",
        "known_traps:",
    ]
    lines += [f"  - {trap}" for trap in overview.known_traps] or ["  (none yet)"]
    lines.append("table_roles:")
    lines += [f"  {name}: {role}" for name, role in sorted(overview.table_roles.items())]
    return "\n".join(lines)


def generate_overview(catalog: Any, llm: Any) -> Overview:
    """One model call per table, each refining the last — not one shot over
    the whole schema. A single call asked to characterise every table at once
    spreads its attention thin and never revisits an early guess; looping lets
    table N correct what table 1 got wrong, and each call reasons about one
    table's evidence instead of all of them at once."""
    from aid.prompts import get_prompt

    prompt = get_prompt("database_overview")
    facts = catalog_facts(catalog)
    tables = catalog.tables
    if not tables:
        return Overview()

    draft: Overview | None = None
    for index, table in enumerate(tables, start=1):
        user = prompt.render_user(
            facts=facts,
            draft=_draft_for_prompt(draft),
            table_name=table.name,
            table_index=str(index),
            table_total=str(len(tables)),
        )
        draft = llm.structured(system=prompt.system, user=user, schema=Overview)
    return draft


# -- reading and writing ---------------------------------------------------


def overview_path() -> Path:
    """Resolved on every call, not bound at import.

    `--profile` is set on the process after this module may already have been
    imported, and a path captured at import time would keep pointing at the
    previous workspace — writing one database's orientation note into another
    database's directory.
    """
    return workspace.overview_path()


def overview_text() -> str:
    """The file as text, or empty. Text rather than a parsed dict because the
    admin editor round-trips it and a reparse would drop the comments."""
    path = overview_path()
    return path.read_text(encoding="utf-8") if path.exists() else ""


def write_overview_text(text: str) -> Path:
    """Save hand-written or hand-edited text verbatim.

    Verbatim matters: a person who writes a trap in their own words has said
    something a regenerate would lose. Callers validate before calling — this
    only writes.
    """
    path = overview_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def write_overview(overview: Overview) -> Path:
    return write_overview_text(render_overview_yaml(overview))


def overview_for_prompt(max_chars: int = 3_000) -> str:
    """The overview as a model sees it, or an honest statement that there is none.

    An absent overview is reported rather than left blank. A blank section
    reads as "nothing to say about this database", which is a claim; "no
    overview has been written" is the truth and tells the model to lean harder
    on the columns in front of it.
    """
    text = overview_text()
    if not text.strip():
        return ("(no overview has been written for this database yet — reason from the "
                "columns and sample rows alone, and say where that leaves you unsure)")
    body = "\n".join(line for line in text.splitlines() if not line.startswith("#"))
    body = body.strip()
    return body[:max_chars] if len(body) > max_chars else body
