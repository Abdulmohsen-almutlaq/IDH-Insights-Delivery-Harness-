"""Wires the four real components into the graph and runs one watch.

    python -m aid run --watch <watch_id>

Nothing here is a stub: `PostgresConnector` talks to the real database,
`make_sandbox()` returns something that really executes code — local Docker, or
a remote executor when `AID_SANDBOX_URL` is set — and `make_llm()` calls a real
provider. The only substitutable piece is the model, and `--scripted` swaps it
for canned responses so the harness can be exercised without credentials.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import yaml

from aid.contracts import Watch
from aid.db import make_connector
from aid.graph import build_graph, new_run_state
from aid.observability import ContextLogger
from aid.ports import Deps
from aid.sandbox import make_sandbox, sandbox_preflight

from aid import workspace

REPO = Path(__file__).resolve().parent.parent
WATCH_DIR = workspace.watches_dir()
RUNS_DIR = workspace.runs_dir()


def watch_files() -> list[Path]:
    """Runnable watch files.

    A leading underscore marks a file as not-a-watch — `_template.yaml` is a
    blueprint full of placeholders, and listing it as runnable invites someone
    to run it and get a confusing failure.
    """
    return sorted(p for p in WATCH_DIR.glob("*.yaml") if not p.name.startswith("_"))


def load_watch(watch_id: str) -> Watch:
    path = WATCH_DIR / f"{watch_id}.yaml"
    if watch_id.startswith("_") or not path.exists():
        available = sorted(p.stem for p in watch_files())
        raise SystemExit(f"no watch '{watch_id}'. Available: {available}")
    return Watch(**yaml.safe_load(path.read_text(encoding="utf-8")))


def new_run_id(watch: Watch) -> str:
    return f"{watch.id}__{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}"


def build_deps(watch: Watch, run_id: str, llm: Any = None,
               logger: ContextLogger | None = None) -> tuple[Deps, ContextLogger]:
    run_dir = RUNS_DIR / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    logger = logger or ContextLogger(run_dir)

    if llm is None:
        from aid.llm import make_llm

        llm = make_llm(logger=logger)

    # One preflight for both sandboxes: with AID_SANDBOX_URL set this checks the
    # remote executor answers, and without it checks Docker and the image. Either
    # way it fails before the planning calls are paid for.
    problems = sandbox_preflight()
    if problems:
        raise SystemExit(problems[0])

    deps = Deps(
        # AID_DB_READONLY picks a connector that never issues DDL. Only the run
        # path needs the choice: the CLI's other call sites do list_tables and
        # describe_table, which are read-only on either connector.
        db=make_connector(),
        # The extract does not exist yet; materialize writes it to this exact
        # path before any sandbox call happens.
        sandbox=make_sandbox(
            extract_path=run_dir / "extract.parquet",
            scripts_dir=run_dir / "scripts",
            artifacts_dir=run_dir / "artifacts",
        ),
        llm=llm,
        run_dir=run_dir,
    )
    return deps, logger


def _purge_expired_extracts(echo: bool = True) -> None:
    """Expire old extracts. Never allowed to stop a run.

    Housekeeping failing — a locked file, a read-only mount — is not a reason
    to refuse the analysis someone asked for. It is reported and stepped over.
    """
    try:
        from aid.retention import purge_extracts

        report = purge_extracts(RUNS_DIR)
        if report.purged and echo:
            print(f"retention: {report.summary()}")
        for run, error in report.failed:
            if echo:
                print(f"retention: could not purge {run}: {error}")
    except Exception as exc:                      # noqa: BLE001
        if echo:
            print(f"retention: skipped ({type(exc).__name__}: {exc})")


def run_watch(watch_id: str, llm: Any = None, run_id: str | None = None,
              echo: bool = True,
              on_node: Callable[[str], None] | None = None) -> dict[str, Any]:
    """Run one watch end to end.

    `on_node` is called with each graph node's name as it starts making model
    calls. It exists so a caller that is not a terminal — the HTTP job registry
    — can report progress; it is optional, ignored by the CLI, and wrapped so it
    cannot fail the run.
    """
    watch = load_watch(watch_id)

    # Retention runs here rather than on a timer. A sweep that needs a daemon is
    # a sweep that is not running on most installs, and this is the one moment
    # the process is already awake, already touching runs/, and about to add
    # another extract to the pile. Expiring the old ones first keeps the policy
    # true without anything having to be scheduled.
    _purge_expired_extracts(echo=echo)

    run_id = run_id or new_run_id(watch)
    # `echo` covers the logger too. A caller that asked for no output meant all
    # of it — the HTTP job runner has nowhere useful to print, and its progress
    # comes through `on_node` instead.
    logger = ContextLogger(RUNS_DIR / run_id, echo=echo, on_node=on_node)
    if llm is not None and getattr(llm, "log", "missing") is None:
        llm.log = logger          # a caller-supplied client still gets logged
    deps, logger = build_deps(watch, run_id, llm=llm, logger=logger)

    if echo:
        print(f"run    : {run_id}")
        print(f"watch  : {watch.id}")
        print(f"question: {watch.question.strip()}")
        print(f"dir    : {deps.run_dir}\n")

    app = build_graph()
    try:
        final: dict[str, Any] = app.invoke(
            new_run_state(run_id, watch),
            config={"configurable": {"deps": deps, "logger": logger},
                    "recursion_limit": 60},
        )
    finally:
        # The scratch view has no purpose once the extract exists — everything
        # downstream reads the Parquet. Left in place they accumulate one per
        # run forever, so drop it whichever terminal node fired.
        try:
            deps.db.drop_view(f"{deps.db.scratch_schema}.v_{run_id}")
        except Exception as exc:                      # noqa: BLE001
            print(f"warning: could not drop scratch view for {run_id}: {exc}")
        # One container serves the whole run; stop it however the run ended.
        try:
            deps.sandbox.close()
        except Exception as exc:                      # noqa: BLE001
            print(f"warning: could not stop sandbox container: {exc}")

    logger.write_summary()
    write_run_summary(deps.run_dir, final, logger)
    if echo:
        print(logger.summary())
    try:
        deps.db.close()
    except Exception:
        pass
    return final


def run_status(state: dict[str, Any]) -> str:
    """The run's terminal state, as one of four distinct values.

    These are not interchangeable and must never be collapsed:
      delivered     — findings cleared the gate
      withheld      — findings exist but nothing verified them
      inconclusive  — the agent ran out of iterations; question UNANSWERED
      nothing_notable — a genuine all-clear

    Derived from state, never from reading brief.md. Two of these exist
    precisely because conflating them with `nothing_notable` was a real bug.
    """
    if state.get("aborted_reason"):
        return "withheld" if state.get("findings") else "aborted"
    if state.get("budget_exhausted"):
        return "inconclusive"
    return "delivered" if state.get("findings") else "nothing_notable"


def write_run_summary(run_dir: Path, state: dict[str, Any], logger: ContextLogger) -> Path:
    """Persist what the API and CLI need, so neither has to parse brief.md."""
    watch = state.get("watch")
    invariants = state.get("invariants") or []
    costs = [c.cost_usd for c in logger.calls]

    summary = {
        "run_id": state.get("run_id"),
        "watch_id": getattr(watch, "id", None),
        "question": " ".join((getattr(watch, "question", "") or "").split()),
        "status": run_status(state),
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "aborted_reason": state.get("aborted_reason"),
        "budget_exhausted": bool(state.get("budget_exhausted")),
        "script_count": len(state.get("scripts") or []),
        "findings": [f.model_dump(mode="json") for f in (state.get("findings") or [])],
        "invariants": [i.model_dump(mode="json") for i in invariants],
        "invariant_failures": sum(1 for i in invariants if not i.passed),
        # What a deterministic check noticed and let through anyway — grain
        # drift, today. A check that only "records" something into a list
        # nothing persists has recorded nothing, and the run that quietly
        # changed its own grain is the one you most want to find later.
        "warnings": list(state.get("warnings") or []),
        # The contract every figure in the brief was computed under. Without
        # it, a reader who wants to know whether summing that column was
        # legitimate has to re-derive the answer the run already had.
        "semantics": (
            state["semantics"].model_dump(mode="json") if state.get("semantics") else None
        ),
        "model": logger.calls[0].model if logger.calls else None,
        "llm_calls": len(logger.calls),
        "input_tokens": sum(c.effective_input for c in logger.calls),
        "output_tokens": sum(c.effective_output for c in logger.calls),
        "cost_usd": sum(x for x in costs if x is not None) if all(
            x is not None for x in costs) and costs else None,
        "extract": (
            {"rows": state["manifest"].row_count, "sha256": state["manifest"].sha256,
             "view": state["manifest"].view_name}
            if state.get("manifest") else None
        ),
    }
    path = run_dir / "run.json"
    path.write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="aid")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="run one watch end to end")
    run.add_argument("--watch", required=True)
    run.add_argument("--scripted", action="store_true",
                     help="replay canned model responses instead of calling a provider")
    run.add_argument("--run-id")

    sub.add_parser("watches", help="list available watches")

    args = parser.parse_args(argv)

    if args.command == "watches":
        for path in sorted(WATCH_DIR.glob("*.yaml")):
            watch = Watch(**yaml.safe_load(path.read_text(encoding="utf-8")))
            print(f"{watch.id:<28} {watch.question.strip()[:70]}")
        return 0

    llm = None
    if args.scripted:
        from aid.scripted_run import scripted_llm_for

        llm = scripted_llm_for(args.watch)
        if llm is None:
            raise SystemExit(f"--scripted has no canned responses for '{args.watch}'")

    final = run_watch(args.watch, llm=llm, run_id=args.run_id)

    print("\n" + "=" * 66)
    print(" BRIEF")
    print("=" * 66)
    print(final.get("brief") or "(no brief produced)")

    failed = [i for i in (final.get("invariants") or []) if not i.passed]
    return 1 if final.get("aborted_reason") or failed else 0


if __name__ == "__main__":
    sys.exit(main())
