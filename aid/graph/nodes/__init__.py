"""Graph nodes, grouped by pipeline stage.

AGENT nodes call the model. CODE and GATE nodes do not — they are the steps the
model cannot skip, because they are edges in the graph rather than instructions
in a prompt.
"""

from aid.graph.nodes.analysis import (
    check_invariants,
    eda_behavioral,
    eda_judge,
    eda_relational,
    eda_temporal,
    eda_univariate,
    profile,
)
from aid.graph.nodes.extract import introspect, materialize, plan_extract, validate_sql
from aid.graph.nodes.report import abort, brief
from aid.graph.nodes.semantics import assert_semantics, derive_semantics

__all__ = [
    "plan_extract",      # AGENT
    "validate_sql",      # GATE
    "materialize",       # CODE
    "introspect",        # CODE
    "derive_semantics",  # AGENT
    "assert_semantics",  # GATE
    "profile",           # CODE
    "eda_univariate",    # AGENT  stage 1 — skill: univariate
    "eda_relational",    # AGENT  stage 2 — skill: relational
    "eda_temporal",      # AGENT  stage 3 — skill: temporal (answers the question)
    "eda_behavioral",    # AGENT  stage 4 — skill: behavioral (a second, independent answer)
    "eda_judge",         # AGENT  stage 5 — skill: adjudication (no tools)
    "check_invariants",  # GATE (called inline after every run_cell)
    "brief",             # CODE
    "abort",             # CODE
]
