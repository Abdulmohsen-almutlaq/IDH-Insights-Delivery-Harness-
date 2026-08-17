"""Graph wiring.

    START
      → plan_extract      AGENT   SELECT + declared grain
      → validate_sql      GATE    ──retry──> plan_extract     ──abort──> abort
      → materialize       CODE    view → parquet → sha256   [airgap boundary]
      → introspect        CODE    columns + dtypes
      → derive_semantics  AGENT   grain, measures, units, never_sum
      → assert_semantics  GATE    ──retry──> derive_semantics ──abort──> abort
      → profile           CODE    attested statistics
      → eda_shape         AGENT   what the data looks like
      → eda_hypothesis    AGENT   answers the watch question
      → brief             CODE    materiality gate + render
    END

Six of the eleven nodes are deterministic. The model cannot route around them
because they are edges, not instructions.
"""

from __future__ import annotations

from typing import Any

from langgraph.graph import END, START, StateGraph

from aid.graph import nodes
from aid.graph.routing import after_assert_semantics, after_validate_sql
from aid.graph.state import RunState

_LINEAR: list[tuple[str, str]] = [
    ("materialize", "introspect"),
    ("introspect", "derive_semantics"),
    ("profile", "eda_shape"),
    ("eda_shape", "eda_hypothesis"),
    ("eda_hypothesis", "brief"),
]


def build_graph(checkpointer: Any | None = None):
    """Compile the run graph. Pass a checkpointer to make runs resumable."""
    g = StateGraph(RunState)

    for name in (
        "plan_extract", "validate_sql", "materialize", "introspect",
        "derive_semantics", "assert_semantics", "profile",
        "eda_shape", "eda_hypothesis", "brief", "abort",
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
