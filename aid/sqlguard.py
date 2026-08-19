"""Proving a string is one read-only SELECT, before anything runs it.

This lived inside the `validate_sql` graph node, which made it unreachable from
anywhere else: the node takes `RunState` and returns graph-shaped dicts, so a
second caller had to either import a node and fake a state, or write the check
again. The second option is the dangerous one — two gates drift, and the weaker
one is the one nobody is looking at.

So the check is here, as a plain function over a string, and both callers use
it: `aid/graph/nodes/extract.py` for the extract SELECT the planner writes, and
`aid/describe.py` for the probe queries the semantics loop runs.

**This is defence in depth, not the defence.** The database role is. `aid_reader`
has no DDL or DML grants outside its scratch schema, so a query that got past
this gate would still be refused by Postgres. What this adds is a refusal that
happens before the query is sent, with a message the model can correct from.
"""

from __future__ import annotations

import sqlglot
from sqlglot import exp

# Anything in this set, anywhere in the parse tree, fails the gate. `Command` is
# sqlglot's catch-all for statements it could not parse into a typed node —
# rejecting it means "unparseable" can never be mistaken for "harmless".
FORBIDDEN_NODES = {
    "Alter", "AlterTable", "Attach", "Command", "Copy", "Create", "Delete", "Drop",
    "Grant", "Insert", "Merge", "Set", "Transaction", "Truncate", "Update", "Use",
}


def parse_one_select(sql: str, dialect: str | None = None) -> tuple[exp.Expression | None,
                                                                   list[str]]:
    """Parse and return the single statement, or the reasons it is not one.

    Split out from `check_select` because `validate_sql` needs the parsed tree
    afterwards — it inspects `named_selects` for the watch's required columns.
    Re-parsing to get it back would mean the tree checked and the tree used
    could, in principle, differ.
    """
    sql = (sql or "").strip().rstrip(";")
    if not sql:
        return None, ["no SQL produced"]

    try:
        statements = sqlglot.parse(sql, read=dialect)
    except Exception as exc:                                  # noqa: BLE001
        return None, [f"SQL did not parse: {exc}"]

    statements = [s for s in statements if s is not None]
    if len(statements) != 1:
        return None, [f"expected exactly 1 statement, got {len(statements)}"]

    return statements[0], []


def check_statement(stmt: exp.Expression, *,
                    allowed_tables: set[str] | None = None) -> list[str]:
    """Problems with an already-parsed statement. Empty means it is safe to run."""
    problems: list[str] = []

    if not isinstance(stmt, exp.Select):
        problems.append(f"statement must be a SELECT, got {type(stmt).__name__}")

    for node in stmt.walk():
        name = type(node).__name__
        if name in FORBIDDEN_NODES:
            problems.append(f"forbidden SQL construct: {name}")

    if allowed_tables is not None:
        # CTE names look like table references to the parser; exclude them
        # before checking the allowlist or every WITH clause trips the gate.
        cte_names = {c.alias_or_name.lower() for c in stmt.find_all(exp.CTE)}
        referenced = {t.name.lower() for t in stmt.find_all(exp.Table)} - cte_names
        allowed = {t.lower() for t in allowed_tables}
        unknown = sorted(referenced - allowed)
        if unknown:
            problems.append(
                f"references tables not declared: {unknown} (allowed: {sorted(allowed)})")

    return problems


def check_select(sql: str, *, allowed_tables: set[str] | None = None,
                 dialect: str | None = None) -> list[str]:
    """Problems with treating `sql` as one read-only SELECT. Empty means safe."""
    stmt, problems = parse_one_select(sql, dialect)
    if stmt is None:
        return problems
    return check_statement(stmt, allowed_tables=allowed_tables)


def referenced_tables(stmt: exp.Expression) -> list[str]:
    """Real tables the statement reads, CTE names excluded."""
    cte_names = {c.alias_or_name.lower() for c in stmt.find_all(exp.CTE)}
    return sorted({t.name.lower() for t in stmt.find_all(exp.Table)} - cte_names)
