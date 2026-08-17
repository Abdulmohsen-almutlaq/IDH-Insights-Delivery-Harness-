"""Graph nodes, grouped by pipeline stage.

AGENT nodes call the model. CODE and GATE nodes do not — they are the steps the
model cannot skip, because they are edges in the graph rather than instructions
in a prompt.
"""

from aid.graph.nodes.analysis import check_invariants, eda_hypothesis, eda_shape, profile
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
    "eda_shape",         # AGENT
    "eda_hypothesis",    # AGENT
    "check_invariants",  # GATE (called inline after every run_cell)
    "brief",             # CODE
    "abort",             # CODE
]
