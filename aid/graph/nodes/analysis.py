"""Steps 7-10: attested profile, two EDA agents, and the invariants between them.

The profile is deliberately NOT an agent. It is identical every run, so letting
a model write it costs tokens for a worse version and — more importantly —
produces numbers with no provenance. Computing it ourselves makes every figure
in it citable as `manifest:<view>:<col>.<stat>` without a script behind it.

Everything the model derives beyond that must come back through
`run_cell`, and every `run_cell` is followed by the invariants.

The agents share ONE notebook per run. A cell is appended to it and the whole
file is executed, so cell 7 can call what cell 3 defined — not because a
process stayed open, but because cell 3 ran again. Two consequences live in
this module:

* the file on disk is the handoff between `eda_shape` and `eda_hypothesis`, so
  the session reconstructs its notebook by reading `scripts/notebook.py`
  rather than carrying one through `RunState`;
* the invariants must see only the cell's own output. The sandbox slices it;
  see `run_cell`.
"""

from __future__ import annotations

import json
import re
from typing import Any, Callable

from langchain_core.runnables import RunnableConfig

from aid.contracts import ColumnStat, Finding, InvariantResult, ScriptRecord
from aid.graph.state import RunState
from aid.notebook import NOTEBOOK_FILENAME, Notebook, marker_prefix, new_nonce
from aid.ports import Deps, deps_from, set_log_node
from aid.prompts import get_prompt, result_marker

# Scripts communicate machine-checkable results by printing this marker. The
# invariants read it; prose in stdout is for the agent, this line is for us.
# Single-sourced from prompts.json so the marker the prompts demand and the
# marker the parser reads can never drift apart.
RESULT_MARKER = result_marker()
RESULT_RE = re.compile(rf"^{re.escape(RESULT_MARKER)}\s*(\{{.*\}})\s*$", re.MULTILINE)

TOPK_MAX_CARDINALITY = 50


# --------------------------------------------------------------------------
# Step 7 — profile (deterministic)
# --------------------------------------------------------------------------


def profile(state: RunState, config: RunnableConfig) -> dict[str, Any]:
    """CODE. Fixed profiling pass. Its outputs become attested statistics."""
    import polars as pl

    deps = deps_from(config)
    df = pl.read_parquet(deps.extract_path())
    stats: list[ColumnStat] = []

    for name in df.columns:
        col = df.get_column(name)
        null_count = int(col.null_count())
        n_unique = int(col.n_unique())
        stat = ColumnStat(
            name=name,
            dtype=str(col.dtype),
            null_count=null_count,
            null_rate=(null_count / df.height) if df.height else 0.0,
            n_unique=n_unique,
        )
        if col.dtype.is_numeric() or col.dtype.is_temporal():
            non_null = col.drop_nulls()
            if len(non_null):
                stat.min = str(non_null.min())
                stat.max = str(non_null.max())
        elif n_unique <= TOPK_MAX_CARDINALITY:
            counts = df.get_column(name).value_counts(sort=True).head(10)
            stat.top_k = {str(r[name]): int(r["count"]) for r in counts.to_dicts()}
        stats.append(stat)

    manifest = state["manifest"]
    manifest.columns = stats
    (deps.run_dir / "manifest.json").write_text(manifest.model_dump_json(indent=2))

    expected = _compute_control_totals(df, state["watch"])

    summary = {
        "row_count": df.height,
        "columns": {s.name: {"dtype": s.dtype, "null_rate": round(s.null_rate, 4),
                             "n_unique": s.n_unique, "min": s.min, "max": s.max}
                    for s in stats},
    }
    return {
        "schema": stats,
        "manifest": manifest,
        "profile": summary,
        "control_totals_expected": expected,
        "observations": [
            f"profile: {df.height} rows, {len(stats)} columns attested",
            f"control totals computed: {expected or '(none declared)'}",
        ],
    }


def _compute_control_totals(df: Any, watch: Any) -> dict[str, float]:
    """Evaluate each declared control total against the extract.

    Deterministic, outside the model's control. The agent is never told these
    values — it reports its own figure and `check_invariants` compares.
    """
    import polars as pl

    out: dict[str, float] = {}
    for ct in watch.control_totals:
        if ct.column not in df.columns:
            continue  # surfaced as a failed invariant rather than a crash here
        col = df.get_column(ct.column)
        try:
            value = {
                "sum": lambda: col.sum(),
                "count": lambda: col.len(),
                "mean": lambda: col.mean(),
                "min": lambda: col.min(),
                "max": lambda: col.max(),
            }[ct.agg]()
        except (pl.exceptions.PolarsError, TypeError):
            continue
        if value is not None:
            out[ct.metric] = float(value)
    return out


# --------------------------------------------------------------------------
# Step 10 — invariants (deterministic, runs after every execution)
# --------------------------------------------------------------------------


def parse_result_block(stdout: str) -> dict[str, Any] | None:
    """Pull the last AID_RESULT line out of a script's stdout."""
    matches = RESULT_RE.findall(stdout or "")
    if not matches:
        return None
    try:
        return json.loads(matches[-1])
    except json.JSONDecodeError:
        return None


def check_invariants(state: RunState, script: ScriptRecord) -> list[InvariantResult]:
    """Execution success is not analysis correctness. A wrong join grain
    double-counts revenue and exits 0, so exit code proves nothing here.

    Attribution is stamped here rather than at each construction site: the
    checks return from a dozen places and one that forgot would produce a
    result nobody could trace back to the script that failed it.
    """
    results = _check_invariants(state, script)
    for result in results:
        result.script_id = script.script_id
    return results


def _check_invariants(state: RunState, script: ScriptRecord) -> list[InvariantResult]:
    results: list[InvariantResult] = []

    if not script.ok:
        return [InvariantResult(name="execution", passed=False,
                                detail=f"exit {script.exit_code}: {script.stderr[-500:]}")]

    payload = parse_result_block(script.stdout)
    if payload is None:
        return [InvariantResult(
            name="result_block", passed=False,
            detail=f"script printed no '{RESULT_MARKER} {{...}}' line, so its output cannot be "
                   f"checked. Print one with keys: rows, totals, date_min, date_max.")]

    manifest = state.get("manifest")
    semantics = state.get("semantics")
    watch = state["watch"]

    # 1. Row-count sanity — a result larger than its input is a fan-out.
    rows = payload.get("rows")
    if isinstance(rows, int) and manifest is not None:
        passed = rows <= manifest.row_count
        results.append(InvariantResult(
            name="row_count_sanity", passed=passed,
            detail=f"result {rows} rows vs extract {manifest.row_count}"
                   + ("" if passed else " — output exceeds input, join fan-out")))

    # 2. Control-total reconciliation. `expected` was computed by the profile
    #    node from the extract; the script only supplies `actual`. The model
    #    never gets to state both sides of its own check.
    totals = payload.get("totals") or {}
    expected_totals = state.get("control_totals_expected") or {}
    for ct in watch.control_totals:
        if ct.metric not in totals:
            results.append(InvariantResult(
                name=f"control_total::{ct.metric}", passed=False,
                detail=f"declared control total '{ct.metric}' absent from totals "
                       f"{sorted(totals)}. Report it as a plain number."))
            continue
        expected = expected_totals.get(ct.metric)
        if expected is None:
            results.append(InvariantResult(
                name=f"control_total::{ct.metric}", passed=False,
                detail=f"harness could not compute '{ct.metric}' ({ct.agg} of '{ct.column}') "
                       f"from the extract — the watch declares a column the extract lacks"))
            continue
        raw = totals[ct.metric]
        actual = raw.get("actual") if isinstance(raw, dict) else raw
        try:
            actual = float(actual)
        except (TypeError, ValueError):
            results.append(InvariantResult(
                name=f"control_total::{ct.metric}", passed=False,
                detail=f"'{ct.metric}' must be a number, got {raw!r}"))
            continue
        drift = abs(actual - expected) / abs(expected) if expected else (0.0 if actual == 0 else 1.0)
        passed = drift <= ct.tolerance
        results.append(InvariantResult(
            name=f"control_total::{ct.metric}", passed=passed,
            detail=f"expected {expected:,.4f}, got {actual:,.4f}, "
                   f"drift {drift:.5f} (tolerance {ct.tolerance})"))

    # 3. Date coverage — no silently dropped periods.
    if semantics and semantics.time_column and manifest:
        attested = {c.name: c for c in manifest.columns}
        col = attested.get(semantics.time_column)
        if col and col.min and col.max:
            got_min, got_max = payload.get("date_min"), payload.get("date_max")
            if got_min is None or got_max is None:
                results.append(InvariantResult(
                    name="date_coverage", passed=False,
                    detail="time column declared but result reported no date_min/date_max"))
            else:
                passed = str(got_min) <= col.min or str(got_max) >= col.max
                results.append(InvariantResult(
                    name="date_coverage", passed=passed,
                    detail=f"result spans {got_min}..{got_max}, extract spans {col.min}..{col.max}"))

    # 4. Duplicate keys on any declared output grain.
    dup = payload.get("duplicate_keys")
    if dup is not None:
        results.append(InvariantResult(
            name="duplicate_keys", passed=(int(dup) == 0),
            detail=f"{dup} duplicated keys in the result"))

    return results


# --------------------------------------------------------------------------
# Steps 8-9 — the two EDA agents
# --------------------------------------------------------------------------

RUN_CELL_TOOL = {
    "name": "run_cell",
    "description": ("Append a cell to the run's notebook and execute the whole notebook in the "
                    "sandbox. The only path to a derived number. Names defined by earlier cells "
                    "are in scope — define a helper once and call it rather than restating "
                    "setup. A cell that raises is discarded, so fix and resubmit."),
    "input_schema": {
        "type": "object",
        "properties": {
            "code": {"type": "string", "description": "Python source. Print an AID_RESULT line."},
            "purpose": {"type": "string", "description": "What this cell establishes, one line."},
        },
        "required": ["code", "purpose"],
    },
}

EMIT_FINDING_TOOL = {
    "name": "emit_finding",
    "description": "Report one decision-ready finding. Rejected unless every evidence id resolves.",
    "input_schema": {
        "type": "object",
        "properties": {
            "claim": {"type": "string"},
            "magnitude": {"type": "number", "description": "Relative change, e.g. 0.234 for +23.4%."},
            "absolute_value": {"type": "number"},
            "direction": {"type": "string", "enum": ["up", "down", "flat"]},
            "dimension_values": {"type": "object", "additionalProperties": {"type": "string"}},
            "evidence_ids": {"type": "array", "items": {"type": "string"}, "minItems": 1},
            "what_would_change_this": {"type": "string"},
            "recommended_action": {"type": "string"},
        },
        "required": ["claim", "magnitude", "direction", "evidence_ids",
                     "what_would_change_this", "recommended_action"],
    },
}


class _AnalysisSession:
    """Owns script numbering, invariant checking, and evidence resolution for
    one agent node. Kept as an object so `emit_finding` can validate against the
    scripts that actually ran in this session rather than a trusted string."""

    def __init__(self, state: RunState, deps: Deps, start_index: int,
                 max_iterations: int = 0, must_emit: bool = False,
                 section: str = ""):
        self.state = state
        self.deps = deps
        self.index = start_index
        self.max_iterations = max_iterations
        self.must_emit = must_emit
        self.section = section
        self.turns = 0
        self.scripts: list[ScriptRecord] = []
        self.invariants: list[InvariantResult] = []
        self.findings: list[Finding] = []
        self.rejections: list[str] = []
        self.nonce = new_nonce()
        self._notebook: Notebook | None = None

    # -- the notebook ------------------------------------------------------

    @property
    def notebook(self) -> Notebook:
        """Loaded on first use, not in __init__.

        Reading it touches the filesystem, and a session constructed only to
        exercise budget arithmetic has no run directory to read. Deferring
        keeps that test independent of this one.
        """
        if self._notebook is None:
            self._notebook = self._load_notebook()
        return self._notebook

    def _load_notebook(self) -> Notebook:
        """Rebuild this run's notebook from disk.

        The file is the handoff. `_run_agent` builds a fresh session per node
        and `RunState` carries no notebook field, so `eda_hypothesis` picks up
        what `eda_shape` left by reading the artifact itself — one source of
        truth, and it is the thing that reproduces the analysis.
        """
        scripts_dir = self.deps.scripts_dir()
        # A rejected cell never reached the notebook, so the source cannot show
        # which indices are already spent. The scripts directory can: the
        # sandbox writes NNN.py for every attempt, failed ones included.
        spent = max([self.index] + [int(p.stem) for p in scripts_dir.glob("*.py")
                                    if p.stem.isdigit()])
        path = scripts_dir / NOTEBOOK_FILENAME
        if path.exists():
            book = Notebook.restore(path.read_text(encoding="utf-8"),
                                    self.nonce, RESULT_MARKER, spent=spent)
        else:
            book = Notebook(nonce=self.nonce, result_marker=RESULT_MARKER, _spent=spent)
        if self.section:
            book.open_section(self.section)
        return book

    def _persist_notebook(self) -> None:
        """Put the ACCEPTED notebook back on disk.

        Not optional, and not merely tidy. The sandbox writes the candidate —
        accepted cells plus the one being tried — before it execs. If the run
        stops between that write and this one, the file left on disk contains a
        cell that failed, and the next agent restores it as though it had been
        accepted. Hence: called immediately after the sandbox returns, before
        anything else can raise.
        """
        (self.deps.scripts_dir() / NOTEBOOK_FILENAME).write_text(
            self.notebook.source(), encoding="utf-8")

    def _budget_note(self) -> list[str]:
        """Tell the model where it is in its budget.

        Without this it has no idea a limit exists, so it keeps adding
        'one more cross-check' and the loop ends by truncation rather than by
        reaching a conclusion. Convergence pressure has to be in the
        observation, because that is the only channel it reads between turns.
        """
        if not self.max_iterations:
            return []
        left = self.max_iterations - self.turns
        if left <= 0:
            return ["BUDGET EXHAUSTED. This was your last script."]
        if left <= 2:
            action = ("call emit_finding now, or state plainly that nothing clears the "
                      "materiality floor" if self.must_emit else "write your summary now")
            return [f"BUDGET: {left} iteration(s) left — {action}. "
                    f"Do not run another verification script."]
        if left <= 4:
            return [f"BUDGET: {left} iteration(s) left. Start concluding."]
        return []

    # -- tool: run_cell ----------------------------------------------------
    def run_cell(self, code: str, purpose: str) -> dict[str, Any]:
        """Run one cell against the whole notebook, and keep it if it ran.

        "Ran" means exit code zero, not "passed its invariants". A cell that
        computed a wrong total still executed, still defined whatever it
        defined, and still leaves the file runnable top to bottom — which is
        the property acceptance protects. Discarding it would also throw away
        the helpers the next cell is about to call. A failed *invariant* comes
        back as an observation to fix; a failed *cell* comes back as a
        traceback and never reaches the file.

        `record.stdout` is this cell's slice, not the replay log. That is the
        difference between the invariants checking this cell and the invariants
        rubber-stamping whatever the last cell to print a result line said.
        """
        self.turns += 1
        book = self.notebook
        index = book.next_index()
        self.index = index
        script_id = f"script:{index:03d}"

        try:
            record = self.deps.sandbox.run(
                code=code, purpose=purpose, script_id=script_id,
                program=book.candidate(index, code, purpose),
                tail_marker=marker_prefix(self.nonce),
            )
        except BaseException:
            # `run` must not raise on ANALYSIS failure, but infrastructure can
            # still fail — a dead docker daemon, a vanished scripts directory.
            # The candidate notebook is already on disk by then, so without
            # this the run leaves behind a file containing a cell that was
            # never accepted, and the next agent restores it.
            book.reject(index)
            self._persist_notebook()
            raise
        self.scripts.append(record)
        if record.ok:
            book.append(index, code, purpose)
        else:
            # The index is spent either way. script:NNN must name one attempt
            # for good, or a citation of it silently re-points at other code.
            book.reject(index)
        self._persist_notebook()

        checks = check_invariants(self.state, record)
        self.invariants.extend(checks)
        failed = [c for c in checks if not c.passed]

        return {
            "status": "ok" if record.ok and not failed else "error",
            "script_id": script_id,
            "summary": record.stdout[-4000:],
            "stderr": record.stderr[-2000:] if not record.ok else "",
            "invariants": [c.as_observation() for c in checks],
            "notebook": book.outline(),
            "next_actions": (
                ([f"fix and resubmit: {c.name} — {c.detail}" for c in failed] if failed else
                 ["cite this script_id in emit_finding when it supports a claim"])
                + ([] if record.ok else
                   ["this cell was NOT added to the notebook — fix it and submit it again"])
                + self._budget_note()
            ),
            "artifacts": record.artifacts,
        }

    # -- tool: emit_finding ------------------------------------------------
    def valid_evidence_ids(self) -> set[str]:
        ids = {s.script_id for s in self.scripts if s.ok}
        ids |= {s.script_id for s in (self.state.get("scripts") or []) if s.ok}
        manifest = self.state.get("manifest")
        if manifest is not None:
            ids |= manifest.attested_ids()
        return ids

    def emit_finding(self, **payload: Any) -> dict[str, Any]:
        # Server-side re-validation. A schema the model satisfies with a
        # plausible-looking fake id is not a guard — this is the guard.
        valid = self.valid_evidence_ids()
        claimed = payload.get("evidence_ids") or []
        unresolved = [e for e in claimed if e not in valid]
        if unresolved:
            reason = (f"unresolved evidence ids {unresolved}; "
                      f"citable ids are {sorted(valid)}")
            self.rejections.append(reason)
            return {"status": "error", "summary": reason,
                    "next_actions": ["run the analysis that produces this number, then cite its script_id"]}
        try:
            finding = Finding(**payload)
        except Exception as exc:
            self.rejections.append(str(exc))
            return {"status": "error", "summary": f"finding rejected: {exc}", "next_actions": []}

        self.findings.append(finding)
        return {"status": "ok", "summary": "finding recorded", "next_actions": []}


def _run_agent(state: RunState, config: RunnableConfig, *, system: str, user: str,
               tools: list[dict], max_iterations: int, with_findings: bool,
               section: str = "") -> tuple[_AnalysisSession, list[dict[str, Any]]]:
    deps = deps_from(config)
    session = _AnalysisSession(state, deps, start_index=len(state.get("scripts") or []),
                               max_iterations=max_iterations, must_emit=with_findings,
                               section=section)
    handlers: dict[str, Callable[..., Any]] = {"run_cell": session.run_cell}
    if with_findings:
        handlers["emit_finding"] = session.emit_finding
    trail = deps.llm.loop(system=system, user=user, tools=tools,
                          handlers=handlers, max_iterations=max_iterations)
    return session, trail


def _hit_budget(trail: list[dict[str, Any]]) -> bool:
    return any(t.get("budget_exhausted") for t in trail)


def eda_shape(state: RunState, config: RunnableConfig) -> dict[str, Any]:
    """AGENT. Bounded. Characterises the data; does not answer the question."""
    set_log_node(config, "eda_shape")
    prompt = get_prompt("eda_shape")
    user = prompt.render_user(
        semantics=state["semantics"].model_dump_json(indent=2),
        profile=json.dumps(state.get("profile", {}), indent=2, default=str),
    )
    session, trail = _run_agent(state, config, system=prompt.system, user=user,
                                tools=[RUN_CELL_TOOL],
                                max_iterations=prompt.max_iterations,
                                with_findings=False, section="eda_shape")
    summary = "\n".join(str(t.get("text", "")) for t in trail if t.get("text"))
    return {
        "scripts": session.scripts,
        "invariants": session.invariants,
        "shape_summary": summary,
        "observations": [f"eda_shape: {len(session.scripts)} scripts"],
    }


def _render_measure_floors(watch: Any) -> str:
    """The per-measure floors, as the exact vocabulary a finding must use.

    `Finding.metric` is how `_clears_gate` selects a floor, so a name the model
    invents selects nothing and silently falls back to the watch-level default.
    Telling the model to "name the measure" is not enough — it has to be told
    *which names exist*, and the only way to guarantee they agree is to render
    them from the same dict the lookup reads.

    Floors written for a measure the model is never told about are worse than
    no floor at all: the UI shows the measure as handled while the gate uses a
    threshold in some other measure's unit.
    """
    per_measure = watch.materiality.per_measure or {}
    if not per_measure:
        return "(none — every measure uses the watch-level floor above)"

    lines = []
    for metric in sorted(per_measure):
        relative, absolute = watch.materiality.floor_for(metric)
        lines.append(f"- metric={metric!r}: relative >= {relative}, absolute >= {absolute}")
    return "\n".join(lines)


def eda_hypothesis(state: RunState, config: RunnableConfig) -> dict[str, Any]:
    """AGENT. Answers the watch question, or reports nothing notable."""
    watch = state["watch"]
    set_log_node(config, "eda_hypothesis")
    prompt = get_prompt("eda_hypothesis")
    user = prompt.render_user(
        question=watch.question,
        dimensions=", ".join(watch.dimensions) or "(overall)",
        min_relative_change=watch.materiality.min_relative_change,
        min_absolute_value=watch.materiality.min_absolute_value,
        measure_floors=_render_measure_floors(watch),
        control_totals=json.dumps([c.model_dump() for c in watch.control_totals]),
        semantics=state["semantics"].model_dump_json(indent=2),
        profile=json.dumps(state.get("profile", {}), indent=2, default=str),
        shape_summary=state.get("shape_summary") or "(none)",
    )
    session, trail = _run_agent(state, config, system=prompt.system, user=user,
                                tools=[RUN_CELL_TOOL, EMIT_FINDING_TOOL],
                                max_iterations=prompt.max_iterations,
                                with_findings=True, section="eda_hypothesis")

    # A loop that ran out of turns without emitting is NOT a quiet run. Left
    # unrecorded it renders as "nothing notable", which is indistinguishable
    # from a genuine all-clear — the exact ambiguity idea.md §6 warns about.
    exhausted = _hit_budget(trail) and not session.findings
    return {
        "scripts": session.scripts,
        "invariants": session.invariants,
        "findings": session.findings,
        "errors": session.rejections,
        "budget_exhausted": exhausted,
        "observations": [
            f"eda_hypothesis: {len(session.scripts)} scripts, "
            f"{len(session.findings)} findings, {len(session.rejections)} rejected"
            + (" — BUDGET EXHAUSTED without a conclusion" if exhausted else "")
        ],
    }
