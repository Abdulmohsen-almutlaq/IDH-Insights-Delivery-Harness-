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

import yaml
from langchain_core.runnables import RunnableConfig

from aid.contracts import ColumnStat, ExtractManifest, ExtractPlan
from aid.data import joins_for, load_overview
from aid.graph.state import RunState, last_rejection
from aid.ports import deps_from, set_log_node
from aid.prompts import get_prompt
from aid.sqlguard import (
    FORBIDDEN_NODES,
    check_statement,
    parse_one_select,
    referenced_tables,
)

# Re-exported, not redefined. The gate itself lives in aid/sqlguard.py so the
# semantics loop can run the same check on its probe queries — two copies would
# drift, and the weaker one is the one nobody is looking at.
__all__ = ["FORBIDDEN_NODES", "introspect", "materialize", "plan_extract", "validate_sql"]


def plan_extract(state: RunState, config: RunnableConfig) -> dict[str, Any]:
    """AGENT. Question + source semantics -> SELECT + declared grain."""
    set_log_node(config, "plan_extract")
    deps = deps_from(config)
    watch = state["watch"]
    prompt = get_prompt("plan_extract")

    catalog = {name: deps.describe_table(name) for name in watch.datasets}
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
        # The full problem list from the most recent rejection, not a tail
        # slice of the run's whole error log. See `last_rejection` — the same
        # reasoning applies verbatim at `derive_semantics`, which is why it
        # lives in state.py rather than here.
        errors=last_rejection(state, "validate_sql"),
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
    watch = state["watch"]

    stmt, problems = parse_one_select(state.get("view_sql") or "", dialect)
    if stmt is None:
        return _reject(problems)

    # The shared gate: one SELECT, no forbidden construct, nothing outside the
    # allowlist. The watch-specific rules below are this node's own.
    problems = check_statement(stmt, allowed_tables=set(watch.datasets))
    # Same wording as before the extraction — "not declared" alone does not say
    # what would have to change, and it is a watch file that has to change.
    problems = [p.replace("references tables not declared:",
                          "references tables not declared by the watch:")
                for p in problems]
    referenced = referenced_tables(stmt)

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
        "observations": [f"validate_sql: ok, references {referenced}"],
    }


def _reject(problems: list[str]) -> dict[str, Any]:
    return {
        "last_gate": {"name": "validate_sql", "passed": False, "problems": problems},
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
