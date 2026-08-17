"""Steps 1-4: plan the extraction, prove it is safe, materialize it, read its schema.

Design note — the agent never writes DDL. `plan_extract` produces a bare
SELECT; `materialize` is the only thing that wraps it in CREATE VIEW, and it
does so against a fixed scratch schema. That removes DDL injection as a
category rather than trying to detect it.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any

import sqlglot
import yaml
from langchain_core.runnables import RunnableConfig
from sqlglot import exp

from aid.contracts import ColumnStat, ExtractManifest, ExtractPlan
from aid.data import joins_for, load_overview
from aid.graph.state import RunState
from aid.ports import deps_from, set_log_node
from aid.prompts import get_prompt

# Anything in this set, anywhere in the parse tree, fails the gate. `Command` is
# sqlglot's catch-all for statements it could not parse into a typed node —
# rejecting it means "unparseable" can never be mistaken for "harmless".
FORBIDDEN_NODES = {
    "Alter", "AlterTable", "Attach", "Command", "Copy", "Create", "Delete", "Drop",
    "Grant", "Insert", "Merge", "Set", "Transaction", "Truncate", "Update", "Use",
}


def plan_extract(state: RunState, config: RunnableConfig) -> dict[str, Any]:
    """AGENT. Question + source semantics -> SELECT + declared grain."""
    set_log_node(config, "plan_extract")
    deps = deps_from(config)
    watch = state["watch"]
    prompt = get_prompt("plan_extract")

    catalog = {name: deps.db.describe_table(name) for name in watch.datasets}
    user = prompt.render_user(
        question=watch.question,
        dimensions=", ".join(watch.dimensions) or "(overall)",
        required_columns=", ".join(watch.required_columns) or "(none declared)",
        # Three sources, three different reasons to believe them: the overview
        # is unproven orientation, the joins were proven by a query, the
        # per-table semantics were decided by a person. Kept apart in the
        # prompt because the planner should weigh them differently.
        overview=yaml.safe_dump(load_overview(), sort_keys=False, allow_unicode=True),
        joins=yaml.safe_dump(joins_for(watch.datasets), sort_keys=False, allow_unicode=True),
        catalog=json.dumps(catalog, indent=2, default=str),
        errors=(state.get("errors") or [])[-3:],
    )

    plan: ExtractPlan = deps.llm.structured(
        system=prompt.system, user=user, schema=ExtractPlan
    )
    return {
        "view_sql": plan.view_sql,
        "declared_grain": plan.declared_grain,
        "expected_row_magnitude": plan.expected_row_magnitude,
        "observations": [f"plan_extract: {plan.rationale}"],
    }


def validate_sql(state: RunState, config: RunnableConfig, dialect: str | None = None) -> dict[str, Any]:
    """GATE. Deterministic. The model cannot talk its way past this.

    Rejects on: multiple statements, anything that is not a SELECT, any
    forbidden node anywhere in the tree, or a reference to a table the watch
    did not declare.
    """
    sql = (state.get("view_sql") or "").strip().rstrip(";")
    watch = state["watch"]
    problems: list[str] = []

    if not sql:
        return _reject(["no SQL produced"])

    try:
        statements = sqlglot.parse(sql, read=dialect)
    except Exception as exc:
        return _reject([f"SQL did not parse: {exc}"])

    statements = [s for s in statements if s is not None]
    if len(statements) != 1:
        return _reject([f"expected exactly 1 statement, got {len(statements)}"])

    stmt = statements[0]
    if not isinstance(stmt, exp.Select):
        problems.append(f"statement must be a SELECT, got {type(stmt).__name__}")

    for node in stmt.walk():
        node_name = type(node).__name__
        if node_name in FORBIDDEN_NODES:
            problems.append(f"forbidden SQL construct: {node_name}")

    # CTE names look like table references to the parser; exclude them before
    # checking the allowlist or every WITH clause trips the gate.
    cte_names = {c.alias_or_name.lower() for c in stmt.find_all(exp.CTE)}
    referenced = {t.name.lower() for t in stmt.find_all(exp.Table)} - cte_names
    allowed = {d.lower() for d in watch.datasets}
    unknown = sorted(referenced - allowed)
    if unknown:
        problems.append(f"references tables not declared by the watch: {unknown} (allowed: {sorted(allowed)})")

    # Output contract. Checked here, before the query ever runs, because the
    # column names are visible in the parse tree and a mismatch is otherwise
    # only discovered after materialising — as a control total that cannot be
    # computed, which reads like a data problem rather than a naming one.
    if watch.required_columns:
        produced = {name.lower() for name in stmt.named_selects if name and name != "*"}
        if "*" in stmt.named_selects:
            problems.append(
                "SELECT * does not declare column names. List the required columns "
                f"explicitly with aliases: {watch.required_columns}")
        else:
            absent = [c for c in watch.required_columns if c.lower() not in produced]
            if absent:
                problems.append(
                    f"the extract must expose {watch.required_columns} but this SELECT "
                    f"produces {sorted(produced)}. Missing: {absent}. Alias your "
                    f"expressions to these exact names — control totals and the "
                    f"reporting dimensions refer to them.")

    if problems:
        return _reject(problems)
    return {
        "last_gate": {"name": "validate_sql", "passed": True},
        "observations": [f"validate_sql: ok, references {sorted(referenced)}"],
    }


def _reject(problems: list[str]) -> dict[str, Any]:
    return {
        "last_gate": {"name": "validate_sql", "passed": False},
        "errors": problems,
        "retries": {"validate_sql": 1},
        "observations": [f"validate_sql: REJECTED — {'; '.join(problems)}"],
    }


def materialize(state: RunState, config: RunnableConfig) -> dict[str, Any]:
    """CODE. Create the scratch view, pull it to Parquet, hash it.

    This is the airgap boundary. Past this node nothing touches the database.
    """
    deps = deps_from(config)
    run_id = state["run_id"]
    view_name = f"{deps.db.scratch_schema}.v_{run_id}"

    deps.db.create_view(view_name, state["view_sql"])
    dest = deps.extract_path()
    dest.parent.mkdir(parents=True, exist_ok=True)
    row_count = deps.db.extract_to_parquet(view_name, dest, max_rows=state["watch"].max_extract_rows)

    digest = hashlib.sha256()
    with dest.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)

    manifest = ExtractManifest(
        run_id=run_id,
        view_name=view_name,
        view_sql=state["view_sql"],
        extract_path=str(dest),
        sha256=digest.hexdigest(),
        row_count=row_count,
        created_at=datetime.now(timezone.utc),
    )
    (deps.run_dir / "manifest.json").write_text(manifest.model_dump_json(indent=2))

    return {
        "view_name": view_name,
        "manifest": manifest,
        "observations": [f"materialize: {row_count} rows -> {dest.name} (sha256 {manifest.sha256[:12]})"],
    }


def introspect(state: RunState, config: RunnableConfig) -> dict[str, Any]:
    """CODE. Column names and dtypes from the Parquet footer. No model involved."""
    import polars as pl

    deps = deps_from(config)
    schema = pl.read_parquet_schema(deps.extract_path())
    columns = [
        ColumnStat(name=name, dtype=str(dtype), null_count=0, null_rate=0.0)
        for name, dtype in schema.items()
    ]
    return {
        "schema": columns,
        "observations": [f"introspect: {len(columns)} columns"],
    }
