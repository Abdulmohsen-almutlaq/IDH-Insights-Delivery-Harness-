"""Conditional-edge functions.

Each gate has exactly three exits — pass, retry, abort — and the retry budget is
per-gate. There is deliberately no fourth exit that continues past a failed
gate: a run that cannot verify its own extract has nothing worth delivering.
"""

from __future__ import annotations

from typing import Literal

from aid.graph.state import MAX_RETRIES, RunState, retry_count

GateExit = Literal["ok", "retry", "abort"]


def _route(state: RunState, gate: str) -> GateExit:
    last = state.get("last_gate") or {}
    if last.get("name") == gate and last.get("passed"):
        return "ok"
    if retry_count(state, gate) >= MAX_RETRIES[gate]:
        return "abort"
    return "retry"


def after_validate_sql(state: RunState) -> GateExit:
    return _route(state, "validate_sql")


def after_assert_semantics(state: RunState) -> GateExit:
    return _route(state, "assert_semantics")
