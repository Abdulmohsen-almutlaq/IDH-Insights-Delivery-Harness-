"""Step 11: threshold gate and brief rendering.

The gate is magnitude-only. There is no `confidence` field to threshold on,
deliberately — a model-emitted float compared against a number reads like
statistics and is not one (idea.md §4).

Suppression against previously-seen fingerprints belongs here too, but it needs
the findings store, so this node records the fingerprints and leaves the
cross-run lookup to `aid/report/store.py`.
"""

from __future__ import annotations

from typing import Any

from langchain_core.runnables import RunnableConfig

from aid.contracts import Finding
from aid.graph.state import RunState, last_failed_gate, last_rejection
from aid.ports import deps_from


IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".svg", ".webp"}

# Where the sandbox mounts /artifacts on the host, relative to the brief. The
# brief is written into run_dir, so a relative link resolves for anyone who
# opens the file, moves the directory, or serves it over HTTP.
ARTIFACTS_SUBDIR = "artifacts"


def _verified_script_ids(state: RunState) -> set[str]:
    """Scripts that ran AND passed every invariant checked against them.

    A figure is a claim in picture form, and a chart drawn by a script whose
    row-count or control-total check failed is a picture of a wrong number.
    Nothing about a PNG announces that, so the filter has to happen here — a
    reader cannot audit an image.
    """
    # Attribution comes from `InvariantResult.script_id`, not from parsing the
    # name: names are suffixed with a metric (`control_total::total_revenue`),
    # so no part of a name identifies a script. An unattributed result is
    # treated as global and does not disqualify an individual figure.
    failed_by_script = {
        result.script_id
        for result in state.get("invariants") or []
        if not result.passed and result.script_id
    }

    return {
        script.script_id
        for script in state.get("scripts") or []
        if script.ok and script.script_id not in failed_by_script
    }


def _figures(state: RunState, findings: list[Finding]) -> list[tuple[str, str, str]]:
    """(script_id, purpose, relative_path) for every image worth showing.

    Restricted to scripts that a delivered finding actually cites. An
    exploratory chart from a discarded line of enquiry is not evidence for the
    claim beside it, and putting it there invites a reader to treat it as such.
    """
    cited = {evidence for finding in findings for evidence in finding.evidence_ids}
    verified = _verified_script_ids(state)

    figures: list[tuple[str, str, str]] = []
    for script in state.get("scripts") or []:
        if script.script_id not in cited or script.script_id not in verified:
            continue
        for artifact in script.artifacts:
            if any(artifact.lower().endswith(suffix) for suffix in IMAGE_SUFFIXES):
                figures.append((script.script_id, script.purpose,
                                f"{ARTIFACTS_SUBDIR}/{artifact}"))
    return figures


def _orphaned_artifact_note(state: RunState, shown: int) -> str | None:
    """Say when figures exist but were not shown, and why.

    Silently dropping them would leave a reader who saw the files on disk
    wondering whether the brief was truncated.
    """
    total = sum(
        1
        for script in state.get("scripts") or []
        for artifact in script.artifacts
        if any(artifact.lower().endswith(suffix) for suffix in IMAGE_SUFFIXES)
    )
    if total <= shown:
        return None
    return (f"{total - shown} further figure(s) were produced by scripts that no delivered "
            f"finding cites, or whose invariants failed. They are in the run directory and "
            f"are deliberately not shown here.")


def _clears_threshold(finding: Finding, state: RunState) -> bool:
    """Both thresholds, resolved for this finding's own measure.

    `threshold_for` is what makes a watch reporting revenue *and* a headcount
    coherent: the absolute threshold is denominated in the measure's unit, so the
    two cannot share one number. An unnamed or unconfigured metric falls back
    to the watch-level pair — never to zero.
    """
    relative, absolute = state["watch"].threshold.threshold_for(finding.metric)
    return abs(finding.magnitude) >= relative and abs(finding.absolute_value) >= absolute


def unreconciled_control_totals(state: RunState) -> list[str]:
    """Control totals the run never once reconciled against.

    A control total exists to prove the analysis's arithmetic against a figure
    the harness computed independently. If it never passed, no number in the
    run has been checked — and a brief that ships findings anyway has turned
    the guard into a footnote. Failing open here is the exact failure mode
    idea.md §5 exists to prevent, so this is what blocks delivery.
    """
    watch = state["watch"]
    if not watch.control_totals:
        return []
    results = state.get("invariants") or []
    unreconciled = []
    for ct in watch.control_totals:
        name = f"control_total::{ct.metric}"
        if not any(r.name == name and r.passed for r in results):
            unreconciled.append(ct.metric)
    return unreconciled


def _failure_detail(state: RunState, metric: str) -> str:
    name = f"control_total::{metric}"
    for result in reversed(state.get("invariants") or []):
        if result.name == name:
            return result.detail
    return "no script ever reported this total"


def _surviving_findings(state: RunState, findings: list[Finding]) -> list[Finding]:
    """Findings the reviewer kept, in the order it asked for.

    Both fields are optional and absent means "no review happened" — a run
    where `eda_judge` was skipped for having nothing to review, or an older run
    replayed from a checkpoint written before the stage existed. Absent must
    therefore mean *keep everything*: defaulting the other way would let a
    missing field silently suppress a run's entire output.
    """
    discarded = state.get("discarded_findings") or {}
    order = state.get("finding_order") or []

    kept = [(i, f) for i, f in enumerate(findings) if i not in discarded]
    if not order:
        return [f for _, f in kept]

    rank = {index: position for position, index in enumerate(order)}
    # An unranked survivor sorts last rather than vanishing — see eda_judge.
    return [f for _, f in sorted(kept, key=lambda pair: rank.get(pair[0], len(order)))]


def brief(state: RunState, config: RunnableConfig) -> dict[str, Any]:
    """CODE. Applies the gate, renders the brief, writes it to the run dir."""
    deps = deps_from(config)
    watch = state["watch"]
    findings = state.get("findings") or []

    unreconciled = unreconciled_control_totals(state)
    if unreconciled and findings:
        return _blocked(state, deps, findings, unreconciled)

    # Two filters, in this order and never the other way round. The reviewer
    # removes what it judged unsound; the threshold gate then removes what is
    # too small. The gate runs second and is not consulted by the reviewer,
    # because a model that could argue a finding past a threshold would make
    # the threshold advisory.
    reviewed = _surviving_findings(state, findings)
    delivered = [f for f in reviewed if _clears_threshold(f, state)]
    withheld = [f for f in reviewed if f not in delivered]

    lines = [f"# {watch.id}", "", f"**Question.** {watch.question}", ""]

    if not delivered and state.get("budget_exhausted"):
        # An inconclusive run is not a quiet one, and must not read like one.
        lines.append(
            f"**Inconclusive — the analysis ran out of iterations before reaching a "
            f"conclusion.** {len(state.get('scripts') or [])} scripts ran and the data was "
            f"queried successfully, but no finding was emitted and no all-clear was given. "
            f"This is NOT the same as nothing notable: the question is unanswered. "
            f"Re-run, or raise the iteration budget for this watch."
        )
    elif not delivered:
        # Silence is indistinguishable from a broken pipeline. Say it explicitly.
        # Why nothing shipped is the whole content of a quiet brief. "None
        # cleared the threshold" and "the reviewer threw them all out" call for
        # different responses from whoever reads this, so they are not
        # collapsed into one sentence.
        discarded = state.get("discarded_findings") or {}
        threshold = f"{watch.threshold.min_percent_change:.0%}"
        if discarded:
            reason = (f"{len(discarded)} discarded on review, "
                      f"{len(reviewed)} below the threshold of {threshold}")
        else:
            reason = f"none cleared the threshold of {threshold}"
        lines.append(
            f"**Nothing notable.** {len(findings)} candidate finding(s) examined; {reason}."
        )
    for f in delivered:
        dims = ", ".join(f"{k}={v}" for k, v in f.dimension_values.items()) or "overall"
        lines += [
            f"## {f.claim}",
            "",
            f"- **Where.** {dims}",
            f"- **Size.** {f.magnitude:+.1%} ({f.absolute_value:,.0f})",
            f"- **What would change this.** {f.what_would_change_this}",
            f"- **Recommended action.** {f.recommended_action}",
            f"- **Evidence.** {', '.join(f.evidence_ids)}",
            "",
        ]

    figures = _figures(state, delivered)
    if figures:
        lines += ["## Figures", ""]
        for script_id, purpose, path in figures:
            lines += [
                f"![{purpose or script_id}]({path})",
                f"*{script_id} — {purpose}*" if purpose else f"*{script_id}*",
                "",
            ]
    note = _orphaned_artifact_note(state, len(figures))
    if note:
        lines += [f"*{note}*", ""]

    manifest = state.get("manifest")
    failed = [i for i in (state.get("invariants") or []) if not i.passed]
    lines += [
        "---",
        "",
        f"Run `{state['run_id']}` · {len(state.get('scripts') or [])} scripts · "
        f"{len(failed)} invariant failure(s) during analysis",
    ]
    # A stage that was skipped and a stage that ran and found nothing produce
    # the same silence in the body above. Only the footer can tell them apart,
    # and a reader deciding whether to trust a quiet brief needs to know which
    # analysis was never attempted.
    for skipped in state.get("skipped_stages") or []:
        lines.append(f"Stage not run — {skipped}")
    if manifest:
        lines.append(f"Extract `{manifest.sha256[:12]}` · {manifest.row_count:,} rows · {manifest.view_name}")
    lines.append(f"Scripts and manifest: `{deps.run_dir}`")

    text = "\n".join(lines)
    (deps.run_dir / "brief.md").write_text(text, encoding="utf-8")

    return {
        "brief": text,
        "observations": [
            f"brief: {len(delivered)} delivered, {len(withheld)} below threshold"
        ],
    }


def _blocked(state: RunState, deps: Any, findings: list[Finding],
             unreconciled: list[str]) -> dict[str, Any]:
    """Findings exist but nothing verified them. Report that, deliver none."""
    watch = state["watch"]
    lines = [
        f"# {watch.id} — findings withheld",
        "",
        f"**Question.** {watch.question}",
        "",
        f"**{len(findings)} finding(s) were produced but none are being delivered.** "
        f"The analysis never reconciled against {'this control total' if len(unreconciled) == 1 else 'these control totals'}, "
        f"so no figure in this run has been independently checked.",
        "",
        "| control total | why it did not reconcile |",
        "|---|---|",
    ]
    for metric in unreconciled:
        lines.append(f"| `{metric}` | {_failure_detail(state, metric).replace('|', '\\|')} |")

    lines += [
        "",
        "The findings are recorded in this run's directory for inspection but are "
        "deliberately not presented as results. A number that has not been reconciled "
        "is not a finding — it is a plausible-looking figure, which is exactly what "
        "this system exists to avoid shipping.",
        "",
        "**Withheld:**",
    ]
    for finding in findings:
        dims = ", ".join(f"{k}={v}" for k, v in finding.dimension_values.items()) or "overall"
        lines.append(f"- {dims}: {finding.magnitude:+.1%} — {finding.claim}")

    failed = [i for i in (state.get("invariants") or []) if not i.passed]
    manifest = state.get("manifest")
    lines += ["", "---", "",
              f"Run `{state['run_id']}` · {len(state.get('scripts') or [])} scripts · "
              f"{len(failed)} invariant failure(s)"]
    if manifest:
        lines.append(f"Extract `{manifest.sha256[:12]}` · {manifest.row_count:,} rows")
    lines.append(f"Scripts and manifest: `{deps.run_dir}`")

    text = "\n".join(lines)
    (deps.run_dir / "brief.md").write_text(text, encoding="utf-8")
    return {
        "brief": text,
        "aborted_reason": f"control total(s) never reconciled: {', '.join(unreconciled)}",
        "observations": [
            f"brief: WITHHELD {len(findings)} finding(s) — unreconciled: {', '.join(unreconciled)}"
        ],
    }


def abort(state: RunState, config: RunnableConfig) -> dict[str, Any]:
    """CODE. Terminal node for a run that exhausted a gate's retry budget.

    A run that ends here has produced no brief on purpose. Shipping a partial
    analysis whose grain was never verified is the failure mode the gates exist
    to prevent, so there is no 'best effort' path out of this node.
    """
    deps = deps_from(config)
    # The gate that actually stopped the run, and the full problem list from
    # that gate's last attempt — NOT a tail slice of `errors`. That list is
    # append-only for the whole run, so a run that died at `assert_semantics`
    # could record, as its official cause of death, a `validate_sql` problem
    # from a retry that was subsequently fixed. Unlike an observation this
    # string is persisted: it is `aborted_reason` in run.json and the one line
    # of brief.md a reader will actually act on.
    gate = last_failed_gate(state)
    reason = "; ".join(last_rejection(state)) or (state.get("errors") or ["unknown"])[-1]
    # Why the run has nothing to deliver depends on how far it got. A
    # `validate_sql` abort never reached an extract, so telling its reader the
    # run could not establish what one row represents sends them looking for a
    # problem in data that was never pulled.
    because = {
        "validate_sql": "the extract query never passed the read-only SQL gate, so no "
                        "data was pulled at all",
        "assert_semantics": "the run could not establish what one row of its own extract "
                            "represents, so any number it produced would be unverifiable",
    }.get(gate or "", "a deterministic gate refused to let the run continue")
    text = (
        f"# {state['watch'].id} — run aborted\n\n"
        f"Run `{state['run_id']}` stopped at `{gate or 'a gate'}` before producing "
        f"a brief.\n\n"
        f"**Reason.** {reason}\n\n"
        f"No finding was delivered. This is the intended behaviour: {because}.\n"
    )
    (deps.run_dir / "brief.md").write_text(text, encoding="utf-8")
    return {"brief": text, "aborted_reason": reason}
