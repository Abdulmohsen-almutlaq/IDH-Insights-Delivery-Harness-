"""Tests for the prompt registry.

The registry is data plus a renderer, so the failure modes worth testing are
mechanical: unresolved placeholders, marker drift, and correction rendering.
"""

from __future__ import annotations

import pytest

from aid.prompts import get_prompt, result_marker

ALL_PROMPTS = ["plan_extract", "derive_semantics",
               "eda_univariate", "eda_relational", "eda_temporal", "eda_judge",
               "describe_table", "select_tables", "draft_watch", "ground_thresholds"]

# The three EDA stages that run code. `eda_judge` is deliberately absent: it has
# no tools, so a sandbox contract in its system text would describe a capability
# it does not have.
CODE_RUNNING_EDA = ["eda_univariate", "eda_relational", "eda_temporal"]


def test_every_prompt_loads_with_a_fully_resolved_system():
    for name in ALL_PROMPTS:
        prompt = get_prompt(name)
        assert "{{" not in prompt.system, f"{name} has unresolved tokens"
        assert prompt.system.strip()


def test_unknown_prompt_fails_with_the_available_names():
    with pytest.raises(KeyError, match="plan_extract"):
        get_prompt("does_not_exist")


def test_result_marker_is_baked_into_every_code_running_eda_system():
    marker = result_marker()
    assert marker == "AID_RESULT:"
    for name in CODE_RUNNING_EDA:
        assert marker in get_prompt(name).system


def test_the_judge_is_never_told_how_to_run_code():
    """Its whole authority rests on not being able to generate new evidence."""
    system = get_prompt("eda_judge").system
    assert result_marker() not in system
    assert "run_cell" not in system


def test_parser_and_prompts_share_one_marker():
    """If these drift apart, every script the model writes is 'unverifiable'."""
    from aid.graph.nodes.analysis import RESULT_MARKER

    assert RESULT_MARKER == result_marker()


def test_iteration_budgets_come_from_the_json():
    assert get_prompt("eda_univariate").max_iterations == 5
    assert get_prompt("eda_relational").max_iterations == 6
    assert get_prompt("eda_temporal").max_iterations == 15
    assert get_prompt("plan_extract").max_iterations is None


PLAN_ARGS = {"question": "q", "dimensions": "d",
             "required_columns": "region, week, revenue", "catalog": "{}",
             # Fed separately from the per-table catalog: the overview is
             # unproven orientation and the joins were proven by a query.
             "overview": "status: ORIENTATION", "joins": "[]"}


def test_render_user_fills_all_tokens():
    text = get_prompt("plan_extract").render_user(
        **{**PLAN_ARGS, "question": "Did revenue shift?", "catalog": '{"orders": {}}'})
    assert "Did revenue shift?" in text
    assert "{{" not in text


def test_required_columns_reach_the_planner():
    """The contract the model has to honour must actually be in its prompt."""
    text = get_prompt("plan_extract").render_user(**PLAN_ARGS)
    assert "REQUIRED OUTPUT COLUMNS" in text
    assert "region, week, revenue" in text


def test_render_user_without_errors_omits_the_correction_block():
    assert "PREVIOUS ATTEMPT REJECTED" not in get_prompt("plan_extract").render_user(**PLAN_ARGS)


def test_render_user_with_errors_renders_them_as_bullets():
    text = get_prompt("plan_extract").render_user(
        **PLAN_ARGS,
        errors=["forbidden SQL construct: Drop", "references tables not declared: ['salaries']"],
    )
    assert "PREVIOUS ATTEMPT REJECTED" in text
    assert "- forbidden SQL construct: Drop" in text


def test_missing_token_raises_instead_of_leaking_into_the_prompt():
    args = {k: v for k, v in PLAN_ARGS.items() if k != "catalog"}
    with pytest.raises(KeyError, match="catalog"):
        get_prompt("plan_extract").render_user(**args)


def test_json_braces_in_prompt_text_survive_rendering():
    """The AID_RESULT example line contains literal JSON braces; the {{token}}
    syntax must leave them intact."""
    system = get_prompt("eda_temporal").system
    assert '{"rows": <int>' in system
