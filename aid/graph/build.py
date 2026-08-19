"""Graph wiring.

    START
      → plan_extract      AGENT   SELECT + declared grain
      → validate_sql      GATE    ──retry──> plan_extract     ──abort──> abort
      → materialize       CODE    view → parquet → sha256   [airgap boundary]
      → introspect        CODE    columns + dtypes
      → derive_semantics  AGENT   grain, measures, units, never_sum
      → assert_semantics  GATE    ──retry──> derive_semantics ──abort──> abort
      → profile           CODE    attested statistics
      → eda_univariate    AGENT   stage 1: each variable alone
      → eda_relational    AGENT   stage 2: how they move together   [skippable]
      → eda_temporal      AGENT   stage 3: trend, segments, answer
      → eda_judge         AGENT   stage 4: review, discard, rank    [skippable]
      → brief             CODE    materiality gate + render
    END

Six of the thirteen nodes are deterministic. The model cannot route around them
because they are edges, not instructions.

Two stages are conditional, and the condition is code. `eda_relational` is
skipped when the extract has fewer than two numeric columns; `eda_judge` is
skipped when there is nothing to review. Both read their precondition from the
skill's own frontmatter (`aid/skills/eda/*/SKILL.md`), so adding a stage means
adding a directory, not editing this file twice.

The skip is not a gate and must not be read as one. A gate that cannot decide
aborts; a skip that cannot decide runs the stage. Nothing here lets a model
decline its own checks — `eda_temporal` always runs, because a run that
extracted data and then answered nothing is a failure, not a saving.
"""

from __future__ import annotations

from typing import Any

from langgraph.graph import END, START, StateGraph

from aid.graph import nodes
from aid.graph.routing import (
    after_assert_semantics,
    after_eda_temporal,
    after_eda_univariate,
    after_validate_sql,
)
from aid.graph.state import RunState

_LINEAR: list[tuple[str, str]] = [
    ("materialize", "introspect"),
    ("introspect", "derive_semantics"),
    ("profile", "eda_univariate"),
    ("eda_relational", "eda_temporal"),
    ("eda_judge", "brief"),
]


def build_graph(checkpointer: Any | None = None):
    """Compile the run graph. Pass a checkpointer to make runs resumable."""
    g = StateGraph(RunState)

    for name in (
        "plan_extract", "validate_sql", "materialize", "introspect",
        "derive_semantics", "assert_semantics", "profile",
        "eda_univariate", "eda_relational", "eda_temporal", "eda_judge",
        "brief", "abort",
    ):
        g.add_node(name, getattr(nodes, name))

    g.add_edge(START, "plan_extract")
    g.add_edge("plan_extract", "validate_sql")
    g.add_conditional_edges(
        "validate_sql", after_validate_sql,
        {"ok": "materialize", "retry": "plan_extract", "abort": "abort"},
    )
    g.add_edge("derive_semantics", "assert_semantics")
    g.add_conditional_edges(
        "assert_semantics", after_assert_semantics,
        {"ok": "profile", "retry": "derive_semantics", "abort": "abort"},
    )
    # Stage skipping. Both routers are pure functions of state computed by
    # code; neither asks an agent whether it wants to continue.
    g.add_conditional_edges(
        "eda_univariate", after_eda_univariate,
        {"run": "eda_relational", "skip": "eda_temporal"},
    )
    g.add_conditional_edges(
        "eda_temporal", after_eda_temporal,
        {"run": "eda_judge", "skip": "brief"},
    )
    for src, dst in _LINEAR:
        g.add_edge(src, dst)
    g.add_edge("brief", END)
    g.add_edge("abort", END)

    return g.compile(checkpointer=checkpointer)


def build_with_sqlite_checkpointer(path: str = "runs.db"):
    """A run is minutes long; crashing after `materialize` should not mean
    re-extracting from the warehouse."""
    from langgraph.checkpoint.sqlite import SqliteSaver

    return build_graph(checkpointer=SqliteSaver.from_conn_string(path))
