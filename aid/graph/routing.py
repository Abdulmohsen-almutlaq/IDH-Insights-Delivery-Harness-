"""Conditional-edge functions.

Each gate has exactly three exits — pass, retry, abort — and the retry budget is
per-gate. There is deliberately no fourth exit that continues past a failed
gate: a run that cannot verify its own extract has nothing worth delivering.

Some rejections skip the retry loop and go straight to abort. That is not a
fourth exit — it is `abort`, reached sooner. A gate marks a rejection `fatal`
when the node the retry edge points at cannot possibly fix it: `derive_semantics`
returns a contract, so it can rename a column or narrow a grain, but it cannot
change how many rows `materialize` already wrote. Sending it back anyway spends
the whole budget re-deriving an identical answer and aborts regardless, with a
diagnosis aimed at a node that was never the problem. Retrying is only mercy
when the retry can succeed.
"""

from __future__ import annotations

from typing import Literal

from aid.graph.state import MAX_RETRIES, RunState, retry_count

GateExit = Literal["ok", "retry", "abort"]


def _route(state: RunState, gate: str) -> GateExit:
    last = state.get("last_gate") or {}
    if last.get("name") == gate:
        if last.get("passed"):
            return "ok"
        # Scoped to this gate on purpose: a fatal marker left by an EARLIER
        # gate must not abort a later one that is merely between attempts.
        if last.get("fatal"):
            return "abort"
    if retry_count(state, gate) >= MAX_RETRIES[gate]:
        return "abort"
    return "retry"


def after_validate_sql(state: RunState) -> GateExit:
    return _route(state, "validate_sql")


def after_assert_semantics(state: RunState) -> GateExit:
    return _route(state, "assert_semantics")


# --------------------------------------------------------------------------
# Stage skipping — deterministic, and deliberately not a gate
# --------------------------------------------------------------------------
#
# These are not gates. A gate decides whether a run may CONTINUE; these decide
# whether a stage is WORTH RUNNING, which is a different question with a
# different safe default. A gate that cannot decide must abort. A skip that
# cannot decide must run the stage.
#
# Every input is code-derived — the semantics contract the gate already
# verified, the profile the harness computed, the watch a human wrote. No model
# is asked whether it has seen enough, because a model that can skip its own
# checks is the property `build.py` exists to remove.

StageExit = Literal["run", "skip"]


def _skip(state: RunState, skill_name: str) -> StageExit:
    from aid.skills import get_skill, requirement_context

    ok, _reason = get_skill(skill_name).satisfied_by(requirement_context(state))
    return "run" if ok else "skip"


def after_eda_univariate(state: RunState) -> StageExit:
    """Is there anything for the relational stage to relate?

    Fewer than two numeric columns and there is no correlation to compute, no
    group difference to test, and no conditioning to do — six scripts spent
    establishing that. The saving is real and the reasoning does not depend on
    what any agent thinks it found.
    """
    return _skip(state, "relational")


def after_eda_behavioral(state: RunState) -> StageExit:
    """Is there anything for the reviewer to adjudicate?

    Zero findings means zero to review. This is where "do not run it all if the
    output is already done" actually pays: a quiet run — the common case for a
    watch that fires nightly — stops here instead of paying for a review of an
    empty list.

    Note the asymmetry with the stages above: this reads `findings`, which an
    agent produced. It is still deterministic, because the question asked is
    "how many are there", not "are they good enough".

    Evaluated after `eda_behavioral`, not after `eda_temporal`, on purpose:
    `findings` can now hold entries from either answering stage, and judge has
    to see both or not run at all. `eda_behavioral` always runs when reached
    — build.py wires it as an unconditional edge straight off `eda_temporal`,
    same as `eda_temporal` itself is never skipped — so this is still the
    single, correct place to ask "is there anything to review".
    """
    return _skip(state, "adjudication")
