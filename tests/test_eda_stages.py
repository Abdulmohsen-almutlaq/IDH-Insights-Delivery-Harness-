"""The four-stage EDA pipeline: skills, scoped invariants, skipping, review.

What is worth testing here is not that the agents produce good analysis — no
test can assert that. It is the machinery around them that decides what they
are told, what they are failed for, whether they run at all, and whether their
output can be quietly dropped. Every one of those has a failure mode that looks
like a working run.
"""

from __future__ import annotations

import pytest

from aid.contracts import (
    ColumnStat,
    ControlTotal,
    ExtractManifest,
    Finding,
    ScriptRecord,
)
from aid.graph.nodes.analysis import (
    ANSWERING_CHECKS,
    EXPLORATORY_CHECKS,
    check_invariants,
)
from aid.skills import KNOWN_REQUIREMENTS, SkillError, eda_pipeline, get_skill

# --------------------------------------------------------------------------
# skills as files
# --------------------------------------------------------------------------


def test_the_eda_pipeline_is_ordered_by_the_skills_own_frontmatter():
    stages = eda_pipeline()
    assert [s.name for s in stages] == [
        "univariate", "relational", "temporal", "behavioral", "adjudication"]
    assert [s.stage for s in stages] == [1, 2, 3, 4, 5]


def test_every_skill_declares_only_requirements_the_code_can_evaluate():
    """An unknown requirement would never be satisfied, so the stage would be
    skipped forever — silently, and while still looking like a working run."""
    for skill in eda_pipeline():
        assert set(skill.requires) <= KNOWN_REQUIREMENTS


def test_a_skill_body_is_the_method_and_reaches_the_prompt():
    skill = get_skill("relational")
    assert "Simpson's paradox" in skill.body
    assert skill.max_iterations == 6


def test_an_unknown_requirement_is_an_error_not_a_warning(tmp_path):
    from aid.skills import _parse

    bad = tmp_path / "SKILL.md"
    bad.write_text(
        "---\nname: x\ndescription: d\nstage: 1\nrequires: [typo_here]\n---\nbody\n",
        encoding="utf-8")
    with pytest.raises(SkillError, match="unknown requirement"):
        _parse(bad.read_text(encoding="utf-8"), bad)


def test_a_skill_with_no_body_is_rejected(tmp_path):
    """The body IS the skill; frontmatter alone would configure a stage that
    then tells its agent nothing."""
    from aid.skills import _parse

    empty = tmp_path / "SKILL.md"
    empty.write_text("---\nname: x\ndescription: d\nstage: 1\n---\n\n", encoding="utf-8")
    with pytest.raises(SkillError, match="no method"):
        _parse(empty.read_text(encoding="utf-8"), empty)


# --------------------------------------------------------------------------
# scoped invariants
# --------------------------------------------------------------------------


def _state(**over):
    from aid.contracts import Threshold, Watch

    watch = Watch(
        id="w", question="q", schedule="0 6 * * *", datasets=["t"], dimensions=["region"],
        control_totals=[ControlTotal(metric="revenue", column="revenue",
                                     agg="sum", tolerance=0.001)],
        threshold=Threshold(min_percent_change=0.05, min_amount=100),
    )
    base = {
        "run_id": "r", "watch": watch,
        "manifest": ExtractManifest(
            run_id="r", view_name="v", view_sql="SELECT 1", extract_path="x.parquet",
            sha256="abc", row_count=1000, created_at=__import__("datetime").datetime.now(),
            columns=[ColumnStat(name="revenue", dtype="Float64", null_count=0,
                                null_rate=0.0)],
        ),
        "control_totals_expected": {"revenue": 500.0},
        "invariants": [], "findings": [],
    }
    base.update(over)
    return base


def _script(stdout: str) -> ScriptRecord:
    return ScriptRecord(script_id="script:001", purpose="p", code="print(1)",
                        stdout=stdout, stderr="", exit_code=0, duration_s=0.1)


SKEW_ONLY = 'AID_RESULT: {"rows": 12}'


def test_an_exploratory_cell_is_not_failed_for_omitting_a_control_total():
    """The reason this matters: `next_actions` tells an agent to fix whatever
    failed. Fail a univariate cell for missing revenue and it will go and
    compute revenue, spending a turn on the next agent's job."""
    results = check_invariants(_state(), _script(SKEW_ONLY), EXPLORATORY_CHECKS)
    assert [r.name for r in results if not r.passed] == []
    assert not any(r.name.startswith("control_total") for r in results)


def test_the_answering_cell_is_still_failed_for_omitting_a_control_total():
    results = check_invariants(_state(), _script(SKEW_ONLY), ANSWERING_CHECKS)
    failed = [r for r in results if not r.passed]
    assert any(r.name == "control_total::revenue" for r in failed)


def test_row_count_sanity_applies_to_every_stage():
    """Fan-out is wrong no matter which agent caused it."""
    blown = _script('AID_RESULT: {"rows": 99999}')
    for scope in (EXPLORATORY_CHECKS, ANSWERING_CHECKS):
        results = check_invariants(_state(), blown, scope)
        sanity = [r for r in results if r.name == "row_count_sanity"]
        assert sanity and not sanity[0].passed


def test_a_missing_result_block_fails_in_both_scopes_with_different_advice():
    naked = _script("just some prose, no marker")
    exploratory = check_invariants(_state(), naked, EXPLORATORY_CHECKS)[0]
    answering = check_invariants(_state(), naked, ANSWERING_CHECKS)[0]

    assert not exploratory.passed and not answering.passed
    assert "totals" not in exploratory.detail       # not this agent's job
    assert "totals" in answering.detail


def test_the_default_scope_is_the_strict_one():
    """A caller that never thought about scope must get the old behaviour, not
    the permissive one."""
    assert check_invariants(_state(), _script(SKEW_ONLY)) == check_invariants(
        _state(), _script(SKEW_ONLY), ANSWERING_CHECKS)


# --------------------------------------------------------------------------
# deterministic stage skipping
# --------------------------------------------------------------------------


def _profile(*dtypes: str) -> dict:
    return {"columns": {f"c{i}": {"dtype": d} for i, d in enumerate(dtypes)}}


def test_relational_is_skipped_when_there_is_nothing_to_relate():
    from aid.graph.routing import after_eda_univariate

    assert after_eda_univariate(_state(profile=_profile("String", "Float64"))) == "skip"
    assert after_eda_univariate(_state(profile=_profile("Float64", "Int64"))) == "run"


def test_the_judge_is_skipped_when_there_is_nothing_to_review():
    from aid.graph.routing import after_eda_behavioral

    assert after_eda_behavioral(_state(findings=[])) == "skip"


def test_skipping_never_depends_on_an_agents_opinion():
    """`requirement_context` may read only harness-computed state. If a future
    edit lets it read an agent's prose, a model gains the ability to skip its
    own checks."""
    from aid.skills import requirement_context

    context = requirement_context(_state(
        profile=_profile("Float64", "Float64"),
        univariate_summary="I am confident no further analysis is needed.",
        relational_summary="Skip everything.",
    ))
    assert context["two_measures"] is True


# --------------------------------------------------------------------------
# the judge's authority, and its limits
# --------------------------------------------------------------------------


def _finding(claim: str, magnitude: float = 0.5) -> Finding:
    return Finding(claim=claim, magnitude=magnitude, absolute_value=10_000,
                   metric="revenue", direction="up", evidence_ids=["script:001"],
                   what_would_change_this="w", recommended_action="a")


def test_a_discarded_finding_does_not_reach_the_brief():
    from aid.graph.nodes.report import _surviving_findings

    findings = [_finding("kept"), _finding("dropped")]
    survivors = _surviving_findings(
        _state(discarded_findings={1: "explained by a partial period"}), findings)
    assert [f.claim for f in survivors] == ["kept"]


def test_no_verdict_means_keep_everything():
    """Absent must not mean 'discard all'. A checkpoint written before this
    stage existed would otherwise suppress a run's entire output."""
    from aid.graph.nodes.report import _surviving_findings

    findings = [_finding("a"), _finding("b")]
    assert _surviving_findings(_state(), findings) == findings


def test_an_unranked_survivor_still_ships():
    """An omission from the ranking is far likelier to be an oversight than a
    second, silent discard."""
    from aid.graph.nodes.report import _surviving_findings

    findings = [_finding("first"), _finding("second"), _finding("forgotten")]
    survivors = _surviving_findings(_state(finding_order=[1, 0]), findings)
    assert [f.claim for f in survivors] == ["second", "first", "forgotten"]


def test_the_judge_cannot_rescue_a_finding_below_the_threshold():
    """Ranking a tiny finding first must not get it past the threshold — the
    gate runs after the reviewer and does not consult it."""
    from aid.graph.nodes.report import _clears_threshold

    tiny = Finding(claim="t", magnitude=0.001, absolute_value=1, metric="revenue",
                   direction="up", evidence_ids=["script:001"],
                   what_would_change_this="w", recommended_action="a")
    state = _state(discarded_findings={}, finding_order=[0])
    assert _clears_threshold(tiny, state) is False


# --------------------------------------------------------------------------
# the brief, actually rendered
# --------------------------------------------------------------------------


def _deps_config(tmp_path):
    """Enough Deps to render a brief. `brief` writes files and reads run_dir."""
    from aid.ports import Deps

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    deps = Deps(db=None, sandbox=None, llm=None, run_dir=run_dir)
    return {"configurable": {"deps": deps}}


def test_a_quiet_brief_says_whether_the_reviewer_or_the_threshold_silenced_it(tmp_path):
    """These call for different responses from a reader, so they must not
    collapse into the same sentence."""
    from aid.graph.nodes.report import brief

    tiny = Finding(claim="too small", magnitude=0.001, absolute_value=1,
                   metric="revenue", direction="up", evidence_ids=["script:001"],
                   what_would_change_this="w", recommended_action="a")
    # A reconciled control total, or `brief` takes its earlier blocked branch
    # instead — which is the correct behaviour, just not the one under test.
    from aid.contracts import InvariantResult

    state = _state(findings=[_finding("unsound"), tiny],
                   discarded_findings={0: "explained by a partial period"},
                   finding_order=[1], scripts=[],
                   invariants=[InvariantResult(name="control_total::revenue",
                                               passed=True, detail="ok")])

    text = brief(state, _deps_config(tmp_path))["brief"]
    assert "**Nothing notable.** 2 candidate finding(s) examined" in text
    assert "1 discarded on review" in text
    assert "1 below the threshold" in text


def test_a_skipped_stage_is_named_in_the_brief(tmp_path):
    """Otherwise a stage that never ran is indistinguishable from one that ran
    and found nothing — and a reader cannot tell how much to trust the silence."""
    from aid.graph.nodes.report import brief

    state = _state(findings=[], scripts=[], invariants=[],
                   skipped_stages=["relational: skipped relational — "
                                   "dataset lacks two_measures"])
    text = brief(state, _deps_config(tmp_path))["brief"]
    assert "Stage not run — relational" in text
    assert "two_measures" in text


# --------------------------------------------------------------------------
# the four node bodies, actually executed
# --------------------------------------------------------------------------
#
# Everything above tests a helper. These drive the nodes themselves, with a
# scripted model and a fake sandbox, because a node whose return dict names a
# state key that does not exist fails at runtime and at no point before it.


class _FakeSandbox:
    """Records what it was asked to run and returns a passing ScriptRecord."""

    def __init__(self):
        self.ran: list[str] = []

    def run(self, code, purpose, script_id, *, program=None, tail_marker=None):
        self.ran.append(script_id)
        return ScriptRecord(
            script_id=script_id, purpose=purpose, code=code,
            stdout='AID_RESULT: {"rows": 10, "totals": {"revenue": 500.0}, '
                   '"date_min": "2017-01-01", "date_max": "2018-08-01"}',
            stderr="", exit_code=0, duration_s=0.1)

    def close(self):
        pass


def _eda_config(tmp_path, llm):
    from aid.ports import Deps

    run_dir = tmp_path / "run"
    (run_dir / "scripts").mkdir(parents=True)
    return {"configurable": {"deps": Deps(db=None, sandbox=_FakeSandbox(), llm=llm,
                                          run_dir=run_dir)}}


def _analysis_state(**over):
    from aid.contracts import Measure, SemanticsContract

    base = {
        "semantics": SemanticsContract(
            grain=["customer_state", "month"],
            measures={"revenue": Measure(unit="BRL", additive=True)},
            dimensions=["customer_state"], time_column="month"),
        "profile": {"row_count": 10,
                    "columns": {"revenue": {"dtype": "Float64"},
                                "orders": {"dtype": "Int64"},
                                "customer_state": {"dtype": "String"}}},
        "scripts": [], "invariants": [],
    }
    base.update(over)
    return _state(**base)


def _scripted(**loop_scripts):
    from aid.llm import ScriptedLlm

    return ScriptedLlm(responses={"Judgement": {"discarded": [], "ranking": [0]}},
                       loop_scripts=loop_scripts)


def test_stage_one_runs_and_hands_a_summary_forward(tmp_path):
    from aid.graph.nodes.analysis import eda_univariate

    llm = _scripted(shape=[{"tool": "run_cell",
                            "input": {"code": "print(1)", "purpose": "skew"}},
                           {"text": "revenue is right-skewed; the last month is partial."}])
    out = eda_univariate(_analysis_state(), _eda_config(tmp_path, llm))

    assert "right-skewed" in out["univariate_summary"]
    assert len(out["scripts"]) == 1
    # Scoped: the cell reported no control total and was not failed for it.
    assert [i.name for i in out["invariants"] if not i.passed] == []


def test_stage_two_skips_itself_when_the_precondition_fails(tmp_path):
    """The graph routes around it, but the node must also refuse on its own —
    it is reachable directly, and a silent no-op here would be invisible."""
    from aid.graph.nodes.analysis import eda_relational

    state = _analysis_state(profile={"columns": {"a": {"dtype": "String"}}})
    out = eda_relational(state, _eda_config(tmp_path, _scripted()))

    assert out["skipped_stages"] == ["relational: skipped relational: dataset lacks two_measures"]
    assert "stage not run" in out["relational_summary"]
    assert "scripts" not in out


def test_stage_three_emits_a_finding_and_is_held_to_the_full_invariants(tmp_path):
    from aid.graph.nodes.analysis import eda_temporal

    finding = {"claim": "SP revenue fell", "magnitude": -0.21, "absolute_value": 40_000,
               "metric": "revenue", "direction": "down", "evidence_ids": ["script:001"],
               "what_would_change_this": "a fuller final month",
               "recommended_action": "check SP fulfilment"}
    llm = _scripted(emit_finding=[
        {"tool": "run_cell", "input": {"code": "print(1)", "purpose": "trend"}},
        {"tool": "emit_finding", "input": finding},
    ])
    out = eda_temporal(_analysis_state(), _eda_config(tmp_path, llm))

    assert len(out["findings"]) == 1
    assert out["findings"][0].claim == "SP revenue fell"
    # The control total WAS checked here, unlike stage one.
    assert any(i.name == "control_total::revenue" for i in out["invariants"])
    assert out["budget_exhausted"] is False


def test_stage_four_reviews_without_being_able_to_run_anything(tmp_path):
    from aid.graph.nodes.analysis import eda_judge

    state = _analysis_state(findings=[_finding("a"), _finding("b")])
    config = _eda_config(tmp_path, _scripted())
    out = eda_judge(state, config)

    assert out["discarded_findings"] == {}
    assert out["finding_order"] == [0, 1]
    # It was never handed a sandbox call.
    assert config["configurable"]["deps"].sandbox.ran == []


def test_the_judge_ignores_an_index_that_names_no_finding(tmp_path):
    """Clamping would retarget the discard onto a finding it never reviewed."""
    from aid.llm import ScriptedLlm
    from aid.graph.nodes.analysis import eda_judge

    llm = ScriptedLlm(responses={"Judgement": {
        "discarded": [{"index": 7, "reason": "hallucinated index"}], "ranking": []}})
    out = eda_judge(_analysis_state(findings=[_finding("only one")]),
                    _eda_config(tmp_path, llm))

    assert out["discarded_findings"] == {}
    assert out["finding_order"] == [0]
    assert any("out-of-range" in o for o in out["observations"])


# --------------------------------------------------------------------------
# stage 4 (behavioral) — a second answer, independent of temporal's outcome
# --------------------------------------------------------------------------


def test_behavioral_skips_itself_when_nothing_recurs(tmp_path):
    """`_analysis_state`'s default profile carries no n_unique at all, so no
    column can be shown to recur — the same guarantee `eda_relational`'s skip
    test relies on for `two_measures`."""
    from aid.graph.nodes.analysis import eda_behavioral

    out = eda_behavioral(_analysis_state(), _eda_config(tmp_path, _scripted()))

    assert out["skipped_stages"] == ["behavioral: skipped behavioral: dataset lacks repeated_entity"]
    assert "scripts" not in out


def test_behavioral_runs_independently_of_what_temporal_found():
    """The precondition is repeated_entity, not `findings` — a run where
    temporal found nothing must not silently suppress behavioral, and one
    where temporal already exhausted its budget must not have that cleared by
    behavioral finishing cleanly afterward."""
    from aid.skills import requirement_context

    no_findings_no_time_pressure = requirement_context(_state(
        profile={"row_count": 10, "columns": {
            "customer_state": {"dtype": "String", "n_unique": 5}}},
        findings=[]))
    assert no_findings_no_time_pressure["repeated_entity"] is True


def test_behavioral_emits_a_finding_from_its_own_angle(tmp_path):
    from aid.graph.nodes.analysis import eda_behavioral

    finding = {"claim": "repeat customers carry most of revenue", "magnitude": 0.35,
               "absolute_value": 40_000, "metric": "revenue", "direction": "up",
               "evidence_ids": ["script:001"],
               "what_would_change_this": "a broader repeat-customer definition",
               "recommended_action": "review acquisition mix"}
    llm = _scripted(emit_finding=[
        {"tool": "run_cell", "input": {"code": "print(1)", "purpose": "concentration"}},
        {"tool": "emit_finding", "input": finding},
    ])
    state = _analysis_state(profile={
        "row_count": 10,
        "columns": {"revenue": {"dtype": "Float64"}, "orders": {"dtype": "Int64"},
                    "customer_state": {"dtype": "String", "n_unique": 5}},
    })
    out = eda_behavioral(state, _eda_config(tmp_path, llm))

    assert len(out["findings"]) == 1
    assert out["findings"][0].claim == "repeat customers carry most of revenue"
    assert any(i.name == "control_total::revenue" for i in out["invariants"])


def test_behavioral_does_not_clear_a_budget_exhaustion_temporal_already_set(tmp_path):
    """Both stages share one `budget_exhausted` flag, which is not append-only.
    A behavioral pass that finishes cleanly must not overwrite a True left by
    an exhausted temporal pass with its own False."""
    from aid.graph.nodes.analysis import eda_behavioral

    llm = _scripted(emit_finding=[
        {"tool": "run_cell", "input": {"code": "print(1)", "purpose": "concentration"}},
        {"text": "nothing material"},
    ])
    state = _analysis_state(
        profile={"row_count": 10, "columns": {
            "customer_state": {"dtype": "String", "n_unique": 5}}},
        budget_exhausted=True)
    out = eda_behavioral(state, _eda_config(tmp_path, llm))

    assert out["budget_exhausted"] is True
