"""HTTP API for the review UI.

    uvicorn aid.api:app --host 127.0.0.1 --reload

**Read-only by default.** Every write is behind `AID_ENABLE_AUTHORING=1`, which
is off unless someone sets it, plus an `X-AID-Authoring` header that a form post
or an `<img>` cannot send and a cross-origin fetch cannot preflight.

With it on, four things are writable: draft review decisions, draft promotion,
a promoted watch's materiality floors, and **starting a run**. What bounds each:

* **drafts are inert.** `_`-prefixed files are invisible to
  `runner.watch_files()` by construction, so authoring and editing alone can
  never produce something that runs;
* **paths are closed.** Every endpoint accepts a *name* matched against
  `^[a-z][a-z0-9_]*$` and rebuilds the path itself. No caller-supplied path
  reaches the filesystem, so there is nothing to traverse out of;
* **promotion runs the same gate as the CLI** — the rule chain for watches, a
  live re-proof of the grain for semantics — against the file's current text;
* **floor edits rewrite only the `materiality:` block**, and the result goes
  back through `Watch` and the whole rule chain before it is saved. A question,
  a dataset or a control total cannot be changed through this API at all;
* **runs are preflighted, capped and read-only.** A run is refused before it
  starts if the watch fails lint or Docker is down, so nothing is charged to
  learn what lint would have said for free; the job registry allows one at a
  time, so a double-click cannot double-charge; and the runner connects as
  `aid_reader`, which holds SELECT plus CREATE inside one scratch schema, with
  every generated query passing `validate_sql` first.

There is still no scheduler. A promoted watch does nothing until a human asks
for it — from a shell or from this API — which keeps "who decided to spend this"
a question with an answer.

Deleting anything is still absent, and stays that way until there is an auth
story. Bind to 127.0.0.1: the guards above limit blast radius, they do not
identify anyone.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Literal

import yaml
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from aid import workspace

REPO = Path(__file__).resolve().parent.parent
RUNS_DIR = workspace.runs_dir()
WATCH_DIR = workspace.watches_dir()
SEMANTICS_DIR = workspace.semantics_dir()

app = FastAPI(
    title="AI Data Investigation Platform", version="0.1.0",
    description="Review API. Reads are open; every write is behind AID_ENABLE_AUTHORING.")

def authoring_enabled() -> bool:
    """Off unless explicitly switched on. Read per-call rather than captured at
    import so a running server can be flipped without a restart, and so tests
    do not depend on import order."""
    return os.environ.get("AID_ENABLE_AUTHORING", "").strip().lower() in {"1", "true", "yes"}


# The Vite dev server. Tighten before this is ever exposed beyond localhost.
#
# POST is listed so the dev origin works, but that alone is not what protects
# the write endpoint: `allow_headers` is deliberately explicit rather than "*",
# so a cross-origin caller cannot send `x-aid-authoring` — the preflight for it
# is refused. A page on another origin therefore cannot reach the authoring
# route even from this browser, and the route requires that header.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_methods=["GET", "POST", "PUT"],
    allow_headers=["content-type", "x-aid-authoring"],
)


# --------------------------------------------------------------------------
# path safety
# --------------------------------------------------------------------------


def _safe_run_dir(run_id: str) -> Path:
    """Resolve a run directory, refusing anything that escapes RUNS_DIR.

    run_id arrives from the URL. Without this, `..%2f..%2f.env` reads a file
    holding a live API key.
    """
    candidate = (RUNS_DIR / run_id).resolve()
    if not candidate.is_relative_to(RUNS_DIR.resolve()) or not candidate.is_dir():
        raise HTTPException(404, f"no run '{run_id}'")
    return candidate


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


# --------------------------------------------------------------------------
# runs
# --------------------------------------------------------------------------


def _summarise(run_dir: Path) -> dict[str, Any]:
    """Prefer run.json. Older runs predate it and are marked as such rather
    than having a status guessed from brief text."""
    summary = _read_json(run_dir / "run.json")
    if summary:
        summary["run_id"] = summary.get("run_id") or run_dir.name
        summary["legacy"] = False
        return summary

    from aid.notebook import NOTEBOOK_FILENAME

    manifest = _read_json(run_dir / "manifest.json") or {}
    return {
        "run_id": run_dir.name,
        "watch_id": None,
        "question": None,
        "status": "unknown",
        "legacy": True,
        # notebook.py is the program that replays, not a script of its own —
        # counting it would report one more script than the run ever ran.
        "script_count": len([p for p in (run_dir / "scripts").glob("*.py")
                             if p.name != NOTEBOOK_FILENAME])
        if (run_dir / "scripts").is_dir() else 0,
        "findings": [],
        "invariants": [],
        "invariant_failures": None,
        "extract": {"rows": manifest.get("row_count"), "sha256": manifest.get("sha256")}
        if manifest else None,
    }


@app.get("/api/runs")
def list_runs(limit: int = 50) -> list[dict[str, Any]]:
    if not RUNS_DIR.is_dir():
        return []
    dirs = sorted((p for p in RUNS_DIR.iterdir() if p.is_dir() and not p.name.startswith("_")),
                  key=lambda p: p.name, reverse=True)[:limit]
    return [_summarise(d) for d in dirs]


@app.get("/api/runs/{run_id}")
def get_run(run_id: str) -> dict[str, Any]:
    run_dir = _safe_run_dir(run_id)
    detail = _summarise(run_dir)
    brief = run_dir / "brief.md"
    detail["brief"] = brief.read_text(encoding="utf-8") if brief.is_file() else None
    detail["scripts"] = _script_index(run_dir)
    detail["context"] = _context_summary(run_dir)
    return detail


def _script_index(run_dir: Path) -> list[dict[str, Any]]:
    scripts_dir = run_dir / "scripts"
    if not scripts_dir.is_dir():
        return []
    out = []
    for meta_path in sorted(scripts_dir.glob("*.meta.json")):
        meta = _read_json(meta_path) or {}
        stem = meta_path.name.split(".")[0]
        stdout = scripts_dir / f"{stem}.stdout.txt"
        out.append({
            "n": stem,
            "script_id": meta.get("script_id", f"script:{stem}"),
            "purpose": meta.get("purpose", ""),
            "exit_code": meta.get("exit_code"),
            "duration_s": meta.get("duration_s"),
            "artifacts": meta.get("artifacts", []),
            "has_result_line": "AID_RESULT:" in stdout.read_text(encoding="utf-8", errors="replace")
            if stdout.is_file() else False,
        })
    return out


@app.get("/api/runs/{run_id}/scripts/{n}")
def get_script(run_id: str, n: str) -> dict[str, Any]:
    """The evidence drill-down: a finding cites `script:003`, this returns it."""
    run_dir = _safe_run_dir(run_id)
    stem = "".join(ch for ch in n if ch.isdigit()).zfill(3)
    if not stem or len(stem) > 6:
        raise HTTPException(400, "bad script number")

    scripts_dir = run_dir / "scripts"
    code = scripts_dir / f"{stem}.py"
    if not code.is_file():
        raise HTTPException(404, f"no script {stem} in {run_id}")

    def _text(suffix: str) -> str:
        path = scripts_dir / f"{stem}{suffix}"
        return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""

    return {
        "n": stem,
        "script_id": f"script:{stem}",
        "code": code.read_text(encoding="utf-8", errors="replace"),
        "stdout": _text(".stdout.txt"),
        "stderr": _text(".stderr.txt"),
        "meta": _read_json(scripts_dir / f"{stem}.meta.json") or {},
    }


def _context_summary(run_dir: Path) -> dict[str, Any] | None:
    log = run_dir / "context_log.jsonl"
    if not log.is_file():
        return None
    calls = []
    for line in log.read_text(encoding="utf-8").splitlines():
        try:
            calls.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    if not calls:
        return None
    by_node: dict[str, dict[str, Any]] = {}
    for call in calls:
        entry = by_node.setdefault(call.get("node", "?"),
                                   {"node": call.get("node", "?"), "calls": 0,
                                    "input_tokens": 0, "output_tokens": 0})
        entry["calls"] += 1
        entry["input_tokens"] += call.get("effective_input", 0)
        entry["output_tokens"] += call.get("effective_output", 0)
    return {
        "calls": calls,
        "by_node": list(by_node.values()),
        "total_input": sum(c.get("effective_input", 0) for c in calls),
        "total_output": sum(c.get("effective_output", 0) for c in calls),
        "peak_context": max(c.get("effective_input", 0) for c in calls),
        "estimated": any(c.get("estimated", True) for c in calls),
    }


@app.get("/api/runs/{run_id}/context")
def get_context(run_id: str) -> dict[str, Any]:
    context = _context_summary(_safe_run_dir(run_id))
    if context is None:
        raise HTTPException(404, "no context log for this run")
    return context


# --------------------------------------------------------------------------
# watches + semantics
# --------------------------------------------------------------------------


@app.get("/api/watches")
def list_watches() -> list[dict[str, Any]]:
    out = []
    # Underscore-prefixed files are blueprints (watches/_template.yaml), not
    # runnable watches, and must not appear as if they were.
    for path in sorted(p for p in WATCH_DIR.glob("*.yaml") if not p.name.startswith("_")):
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError as exc:
            out.append({"file": path.stem, "error": str(exc)})
            continue
        data["file"] = path.stem
        data["question"] = " ".join((data.get("question") or "").split())
        data["measures"] = _measure_units(data)
        out.append(data)
    return out


def _measure_units(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Each measure's floor with the unit it is denominated in.

    The absolute floor is a bare number in the file, and a bare number is what
    the UI was rendering — "Absolute floor: 1" beside a watch measured in days
    is not readable. The unit lives two hops away, in the SOURCE table's
    semantics, so only the server can resolve it: the browser cannot read
    `aid/data/semantics/*.yaml`.
    """
    from aid.contracts import Watch
    from aid.materiality import resolve_unit

    try:
        watch = Watch(**data)
    except Exception:
        return []

    out = []
    for total in watch.control_totals:
        relative, absolute = watch.materiality.floor_for(total.metric)
        out.append({
            "metric": total.metric,
            "column": total.column,
            "unit": resolve_unit(watch, total.metric),
            "min_relative_change": relative,
            "min_absolute_value": absolute,
            # Whether this measure has a floor of its own, or is riding on the
            # watch-level default that may be denominated in another unit.
            "overridden": total.metric in (watch.materiality.per_measure or {}),
        })
    return out


@app.get("/api/tables")
def list_tables() -> list[dict[str, Any]]:
    """Semantics the runner will actually load.

    Underscore-prefixed drafts are excluded, for the same reason `load_semantics`
    cannot find them: they are inert. Listing them here showed
    `olist_order_reviews` twice — once as a draft, once promoted — with nothing
    to say which one is live, which is exactly the confusion the underscore
    convention exists to prevent. Drafts belong in the review queue.

    A file describing a table that no longer exists is still listed, but flagged.
    Dropping it would hide a real inconsistency; presenting it as documentation
    would be a claim about a table nobody can query.
    """
    live = _live_table_names()

    out = []
    for path in sorted(p for p in SEMANTICS_DIR.glob("*.yaml") if not p.name.startswith("_")):
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError as exc:
            out.append({"table": path.stem, "error": str(exc), "declared": False})
            continue
        name = data.get("table", path.stem)
        out.append({
            "table": name,
            "declared": bool(data.get("grain_keys")),
            # None when the database is unreachable — unknown, not "missing".
            "orphaned": None if live is None else name not in live,
            "grain": data.get("grain"),
            "grain_keys": data.get("grain_keys", []),
            "never_sum": data.get("never_sum", []),
            "time_column": data.get("time_column"),
            "warnings": data.get("warnings", []),
            "columns": data.get("columns", {}),
        })
    return out


# --------------------------------------------------------------------------
# admin overview
# --------------------------------------------------------------------------
#
# Still read-only, and the constraint shapes what this can be. The admin view
# reports what needs attention and names the command that resolves it; it does
# not promote drafts or edit watches. Those cross the model-cannot-act boundary
# this whole service is built around, and they need authentication that does not
# exist yet. A button here would be a remote write path into the file the runner
# executes from.


def _diagnostics(report: Any) -> dict[str, Any]:
    return {
        "id": report.watch_id,
        "ok": report.ok,
        "errors": [{"rule": d.rule, "message": d.message} for d in report.errors],
        "warnings": [{"rule": d.rule, "message": d.message} for d in report.warnings],
    }


def _grain_for(table: str, catalog: Any) -> tuple[list[str], str | None]:
    """The table's grain and where it came from.

    Two sources, and conflating them would undo the point of the labels.
    `catalog.grains` holds only grains a single unique column proved for free;
    a composite like `[order_id, order_item_id]` is never in there, so reading
    that dict alone reports "unknown" for exactly the tables whose grain matters
    most. The semantics file carries the composite — declared by a human or a
    model, and re-proven at promotion, but not proven right now.
    """
    proof = catalog.grains.get(table)
    if proof is not None and proof.holds:
        return list(proof.keys), "proven"

    path = SEMANTICS_DIR / f"{table}.yaml"
    if path.is_file():
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError:
            return [], None
        keys = data.get("grain_keys") or []
        if keys:
            return list(keys), "declared"
    return [], None


def _floor_overview() -> list[dict[str, Any]]:
    """Which promoted watches have a materiality floor the data disagrees with.

    Belongs on the admin dashboard rather than only on the watches page: this
    view answers "what needs a human", and a watch gating state revenue at a
    threshold 80x too low needs one — it will report every state every week
    until somebody notices.

    Reads a parquet per watch, which is why it is summarised here and detailed
    on demand. A watch with no run yields nothing rather than a guess.
    """
    from aid.contracts import Watch
    from aid.materiality import recommend_floors

    out: list[dict[str, Any]] = []
    for path in sorted(p for p in WATCH_DIR.glob("*.yaml") if not p.name.startswith("_")):
        try:
            watch = Watch(**(yaml.safe_load(path.read_text(encoding="utf-8")) or {}))
            recommendations = recommend_floors(watch)
        except Exception:
            # A watch that will not load is already reported by the lint pass;
            # it must not also take the dashboard down.
            continue
        out.append({
            "watch_id": watch.id,
            "actionable": sum(1 for r in recommendations if r.changed),
            "unmeasurable": sum(1 for r in recommendations if r.basis == "unmeasurable"),
            "measures": len(recommendations),
        })
    return out


def _live_table_names() -> list[str] | None:
    """Tables in the database right now. `None` when it cannot be reached."""
    try:
        from aid.db import PostgresConnector

        with PostgresConnector() as db:
            return sorted(db.list_tables())
    except Exception:
        return None


def _declared_fk_count() -> int | None:
    """Foreign keys the database actually declares. `None` if unreachable.

    Cheap — one query against `information_schema`, no user tables touched. It
    exists to make the provenance of the join graph legible: on a warehouse
    with no constraints, "9 relationships" invites the assumption that they were
    read from the schema, and that assumption is what makes an unproven join
    feel safe.
    """
    try:
        from aid.db import PostgresConnector

        with PostgresConnector() as db, db.conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM information_schema.table_constraints "
                "WHERE constraint_type = 'FOREIGN KEY' AND table_schema = 'public'"
            )
            row = cur.fetchone()
            return int(row[0]) if row else 0
    except Exception:
        # The dashboard must render without a database. An unknown count is
        # shown as unknown rather than as zero, which would be a claim.
        return None


def _promoted_semantics() -> set[str]:
    """Tables with live (non-draft) semantics, read from disk right now."""
    return {p.stem for p in SEMANTICS_DIR.glob("*.yaml") if not p.name.startswith("_")}


def _fresh_catalog():
    """`load_catalog()` with `has_semantics` re-resolved against the filesystem.

    The flag is a snapshot taken when the catalog was built, and promoting a
    draft does not rebuild the catalog — so a table stays "blocked" for minutes
    after it was unblocked. Anything that gates on semantics must consult the
    directory, which is what `load_semantics` itself will do at run time.
    """
    from aid.catalog import load_catalog

    catalog = load_catalog()
    if catalog is None:
        return None
    promoted = _promoted_semantics()
    for table in catalog.tables:
        table.has_semantics = table.name in promoted
    return catalog


def _catalog_overview() -> dict[str, Any] | None:
    from aid.catalog import load_catalog

    catalog = load_catalog()
    if catalog is None:
        return None

    from aid.authoring import unresolved_todos

    grains = {t.name: _grain_for(t.name, catalog) for t in catalog.tables}

    # `TableProfile.has_semantics` is a snapshot taken when the catalog was
    # built, and promoting a draft does not rebuild the catalog — so reading it
    # here reports a table as blocked minutes after it was unblocked. The
    # planner never had this problem (`AuthoringContext.load` reads the
    # directory live); only this display did. Resolve it against the filesystem,
    # which is the same thing `load_semantics` will consult at run time.
    promoted = {p.stem for p in SEMANTICS_DIR.glob("*.yaml") if not p.name.startswith("_")}

    # A blocked table with a draft waiting is a completely different situation
    # from one nobody has looked at, and the dashboard reported both as simply
    # "blocked". That reads as a wall when three of them are one command away.
    drafts: dict[str, int] = {}
    for path in SEMANTICS_DIR.glob("_draft_*.yaml"):
        table = path.stem[len("_draft_"):]
        drafts[table] = len(unresolved_todos(path.read_text(encoding="utf-8")))

    return {
        "generated_at": catalog.generated_at,
        "fingerprint": catalog.fingerprint(),
        "table_count": len(catalog.tables),
        "row_total": sum(t.row_count for t in catalog.tables),
        "documented": sorted(t.name for t in catalog.tables if t.name in promoted),
        "blocked": sorted(t.name for t in catalog.tables if t.name not in promoted),
        "orphan_semantics": sorted(promoted - {t.name for t in catalog.tables}),
        "fanout_pairs": [
            {"left": j.left, "right": j.right, "key": j.key, "explain": j.explain()}
            for j in catalog.fanout_pairs()
        ],
        # The whole relationship graph, not only the dangerous edges. Which
        # tables join to which, and at what cardinality, is the first thing
        # anyone needs in order to read the rest of this screen — and it was
        # being computed, written to disk, and then filtered down to the
        # fan-out pairs before it reached the UI.
        "joins": [
            {"left": j.left, "right": j.right, "key": j.key, "kind": j.kind,
             "left_unique": j.left_unique, "right_unique": j.right_unique,
             "fans_out": j.fans_out, "explain": j.explain()}
            for j in sorted(catalog.joins, key=lambda j: (j.left, j.right, j.key))
        ],
        # How many of those edges the database itself declares. Zero is the
        # normal answer on a warehouse built by bulk load, and it is worth
        # saying out loud: it means every relationship on this screen was
        # measured rather than read off a constraint. A FOREIGN KEY would only
        # have promised the reference is valid anyway — never that the join
        # keeps the grain, which is the part that silently doubles revenue.
        "declared_fk_count": _declared_fk_count(),
        # Whether the profile still describes the database. A stale catalog
        # weakens every gate that reads it — dataset existence, fan-out — and
        # weakens them silently, because a missing table reads as "not checked"
        # rather than as an error. `aid check` compares these; the dashboard was
        # printing the fingerprint and never saying whether it still matched.
        "live_tables": _live_table_names(),
        "tables": [
            {"name": t.name, "rows": t.row_count, "columns": len(t.columns),
             "documented": t.name in promoted, "sampled": t.sampled,
             "grain_keys": grains[t.name][0], "grain_source": grains[t.name][1],
             "has_draft": t.name in drafts,
             "draft_unresolved": drafts.get(t.name),
             "never_sum": sorted(c.name for c in t.columns if c.never_sum_reason()),
             "suspect": sorted(c.name for c in t.columns if c.measure_suspicion())}
            for t in sorted(catalog.tables, key=lambda t: t.name)
        ],
    }


def _draft_overview() -> dict[str, Any]:
    from aid.authoring import (
        draft_name,
        list_drafts,
        revalidate_watch_text,
        unresolved_todos,
    )

    watches = []
    for path in list_drafts(WATCH_DIR):
        text = path.read_text(encoding="utf-8")
        entry = _diagnostics(revalidate_watch_text(text))
        entry["id"] = draft_name(path)
        entry["file"] = path.name
        entry["unresolved"] = [t.lstrip("# ") for t in unresolved_todos(text)]
        watches.append(entry)

    semantics = []
    for path in list_drafts(SEMANTICS_DIR):
        text = path.read_text(encoding="utf-8")
        semantics.append({
            "id": draft_name(path),
            "file": path.name,
            "unresolved": [t.lstrip("# ") for t in unresolved_todos(text)],
        })

    return {"watches": watches, "semantics": semantics}


@app.get("/api/admin/overview")
def admin_overview() -> dict[str, Any]:
    """Everything the admin dashboard needs, in one call.

    One endpoint rather than four because this is one screen: four round trips
    would render four independent loading states that can disagree with each
    other, and a dashboard whose halves describe different moments is worse
    than one that takes marginally longer.
    """
    from aid.authoring import lint_all

    lint = [_diagnostics(report) for report in lint_all()]
    catalog = _catalog_overview()
    drafts = _draft_overview()
    floors = _floor_overview()

    return {
        "catalog": catalog,
        "watches": lint,
        "drafts": drafts,
        "floors": floors,
        "counts": {
            "floors_off": sum(f["actionable"] for f in floors),
            "watches": len(lint),
            "watches_failing": sum(1 for w in lint if not w["ok"]),
            "watches_warning": sum(1 for w in lint if w["ok"] and w["warnings"]),
            "blocked_tables": len(catalog["blocked"]) if catalog else 0,
            # Blocked tables one command away from being usable. Reported
            # separately because "blocked" alone hides how much of it is done.
            "blocked_with_ready_draft": sum(
                1 for t in (catalog["tables"] if catalog else [])
                if not t["documented"] and t["has_draft"] and not t["draft_unresolved"]
            ),
            "fanout_pairs": len(catalog["fanout_pairs"]) if catalog else 0,
            "draft_watches": len(drafts["watches"]),
            "draft_semantics": len(drafts["semantics"]),
            "unresolved": sum(len(d["unresolved"])
                              for group in drafts.values() for d in group),
        },
    }


# --------------------------------------------------------------------------
# watch authoring — the one write path, and only when switched on
# --------------------------------------------------------------------------

MAX_QUESTION_CHARS = 500
WATCH_ID_RE = re.compile(r"^[a-z][a-z0-9_]*$")


class AuthorWatchRequest(BaseModel):
    question: str = Field(min_length=10, max_length=MAX_QUESTION_CHARS)
    id: str | None = Field(default=None, max_length=64)


class AuthorFromSuggestionRequest(BaseModel):
    """A click. The suggestion id is the whole payload.

    Deliberately not the question text: the suggestion carries the tables, the
    measure, the time column and the horizon, all chosen by rule from proven
    catalog facts. Accepting a free-text question here would throw that away and
    make the button indistinguishable from typing.
    """

    suggestion_id: str = Field(min_length=1, max_length=256)
    id: str | None = Field(default=None, max_length=64)


def require_authoring(x_aid_authoring: str | None = Header(default=None)) -> None:
    """Two gates, for two different threats.

    The env var answers "should this deployment allow writes at all" — it is off
    by default, so a server started without thinking about it has no write path.

    The header answers "did this request come from our own UI". A simple form
    POST or an <img> cannot set a custom header, and a cross-origin fetch that
    tries triggers a preflight this app's CORS config refuses. Without it, any
    page the operator visits could spend their API credits.
    """
    if not authoring_enabled():
        raise HTTPException(
            status_code=403,
            detail="Authoring is disabled. Start the API with AID_ENABLE_AUTHORING=1 "
                   "to allow it to write watch drafts.",
        )
    if x_aid_authoring is None:
        raise HTTPException(status_code=400, detail="missing X-AID-Authoring header")


def _author_watch_job(question: str, watch_id: str | None):
    """The work itself, as a closure the job registry can run on a thread."""
    from aid.authoring import (
        AuthoringContext,
        author_watch,
        render_watch_yaml,
        validate_rendered,
        watch_ids,
        write_watch_draft,
    )
    from aid.llm import make_llm

    def work(job) -> dict[str, Any]:
        job.stage = "loading catalog"
        ctx = AuthoringContext.load(existing_watch_ids=watch_ids())
        if ctx.catalog is None:
            raise RuntimeError("no catalog on disk — run `aid catalog build` first")
        if not any(ctx.semantics_for(t.name) for t in ctx.catalog.tables):
            raise RuntimeError("no table has promoted semantics — run `aid catalog describe`")

        job.stage = "choosing tables"
        outcome = author_watch(
            question, ctx, make_llm(), watch_id=watch_id,
            # Fires between the two model calls, so the UI stops saying
            # "choosing tables" while the drafting call is already in flight.
            on_selection=lambda _selection: (setattr(job, "stage", "drafting"), True)[1],
        )

        if outcome.refused:
            return {"ok": False, "refused": True, "reason": outcome.refusal_reason,
                    "tables": outcome.selection.names() if outcome.selection else []}

        if outcome.draft is None or outcome.report is None:
            raise RuntimeError("authoring produced no draft")

        if not outcome.report.ok:
            return {"ok": False, "refused": False, "attempts": outcome.attempts,
                    "errors": [{"rule": d.rule, "message": d.message}
                               for d in outcome.report.errors],
                    "tables": outcome.selection.names() if outcome.selection else []}

        job.stage = "rendering"
        text = render_watch_yaml(outcome.draft, source_question=question)

        round_trip = validate_rendered(text, ctx)
        if not round_trip.ok:
            # Never write a file that does not parse back to what was validated.
            raise RuntimeError(
                "rendered YAML failed its round-trip check: "
                + "; ".join(round_trip.messages()))

        target = WATCH_DIR / f"_draft_{outcome.draft.id}.yaml"
        if target.exists() or (WATCH_DIR / f"{outcome.draft.id}.yaml").exists():
            raise RuntimeError(
                f"a watch or draft named {outcome.draft.id!r} already exists; "
                f"authoring never overwrites — rename or delete it first")

        path = write_watch_draft(outcome.draft.id, text)
        return {
            "ok": True,
            "draft_id": outcome.draft.id,
            "file": path.name,
            "attempts": outcome.attempts,
            "tables": outcome.selection.names() if outcome.selection else [],
            "warnings": [{"rule": d.rule, "message": d.message}
                         for d in outcome.report.warnings],
        }

    return work


def _author_from_suggestion_job(suggestion_id: str, watch_id: str | None):
    """The click, as a closure the job registry can run on a thread."""
    from aid.authoring import (
        AuthoringContext,
        author_from_suggestion,
        provenance_for,
        render_watch_yaml,
        suggest,
        validate_rendered,
        watch_ids,
        write_watch_draft,
    )
    from aid.llm import make_llm

    def work(job) -> dict[str, Any]:
        job.stage = "loading catalog"
        catalog = _fresh_catalog()
        if catalog is None:
            raise RuntimeError("no catalog on disk — run `aid catalog build` first")

        chosen = next((s for s in suggest(catalog, include_blocked=True)
                       if s.id == suggestion_id), None)
        if chosen is None:
            # A stale browser tab holding an id from a previous schema is the
            # normal cause, so say that rather than reporting a bare 404.
            raise RuntimeError(
                f"no suggestion {suggestion_id!r} for the current catalog "
                f"(fingerprint {catalog.fingerprint()}); reload the suggestions")
        if not chosen.available:
            raise RuntimeError(chosen.blocked_reason or "suggestion unavailable")

        ctx = AuthoringContext.load(existing_watch_ids=watch_ids())
        ctx.catalog = catalog

        job.stage = "drafting"
        connector = conn = None
        try:
            # The probe runs outside the sandbox against the real table, as the
            # connector always does. It reads one aggregate and writes nothing.
            from aid.db import make_connector

            connector = make_connector()
            conn = connector.conn          # a property, not a method
        except Exception as exc:                     # noqa: BLE001
            # Not fatal. Authoring continues; the floors stay a review item and
            # the response says so, which is better than refusing the click.
            job.stage = f"drafting (no database: {exc.__class__.__name__})"

        try:
            outcome = author_from_suggestion(
                chosen, ctx, make_llm(), conn=conn, watch_id=watch_id)
        finally:
            if connector is not None:
                connector.close()

        if outcome.draft is None:
            raise RuntimeError("authoring produced no draft")
        if outcome.draft.refused:
            return {"ok": False, "refused": True,
                    "reason": outcome.draft.unsupported or "",
                    "suggestion_id": suggestion_id}
        if outcome.report is None or not outcome.report.ok:
            return {"ok": False, "refused": False,
                    "stopped_at": outcome.stopped_at,
                    "attempts": outcome.draft_attempts,
                    "errors": [{"rule": d.rule, "message": d.message}
                               for d in (outcome.report.errors if outcome.report else [])]}

        job.stage = "rendering"
        text = render_watch_yaml(
            outcome.draft, source_question=chosen.question,
            provenance=provenance_for(outcome), grounded_floors=outcome.grounded)

        round_trip = validate_rendered(text, ctx)
        if not round_trip.ok:
            raise RuntimeError("rendered YAML failed its round-trip check: "
                               + "; ".join(round_trip.messages()))

        if ((WATCH_DIR / f"_draft_{outcome.draft.id}.yaml").exists()
                or (WATCH_DIR / f"{outcome.draft.id}.yaml").exists()):
            raise RuntimeError(
                f"a watch or draft named {outcome.draft.id!r} already exists; "
                f"authoring never overwrites — rename or delete it first")

        path = write_watch_draft(outcome.draft.id, text)
        return {
            "ok": True,
            "draft_id": outcome.draft.id,
            "file": path.name,
            "suggestion_id": suggestion_id,
            "grounded": outcome.grounded,
            "draft_attempts": outcome.draft_attempts,
            "floor_attempts": outcome.floor_attempts,
            "probe": outcome.probe.to_dict() if outcome.probe else None,
            # Says why the floors are still a review item when they are. An
            # ungrounded draft is a complete, lint-clean draft — not a failure.
            "floor_problems": outcome.floor_problems,
            "warnings": [{"rule": d.rule, "message": d.message}
                         for d in outcome.report.warnings],
        }

    return work


@app.post("/api/admin/suggestions/author", status_code=202,
          dependencies=[Depends(require_authoring)])
def author_from_suggestion_endpoint(body: AuthorFromSuggestionRequest) -> dict[str, Any]:
    """Turn a clicked suggestion into a draft. Nothing is run.

    202, not 201: the loop is model calls and a probe query, so it takes
    minutes. The response is a job id to poll, and what eventually lands is a
    `_draft_` file the loaders cannot see.
    """
    from aid.jobs import JobBusy, registry

    if body.id is not None and not WATCH_ID_RE.match(body.id):
        raise HTTPException(
            status_code=422,
            detail=f"id must match {WATCH_ID_RE.pattern} — it becomes a filename")

    try:
        job = registry.submit("author_from_suggestion",
                              _author_from_suggestion_job(body.suggestion_id, body.id))
    except JobBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"job_id": job.id, "poll": f"/api/admin/jobs/{job.id}"}


@app.get("/api/admin/suggestions")
def list_suggestions(include_blocked: bool = True) -> dict[str, Any]:
    """The buttons. Derived from the catalog by rule — no model, no database.

    A GET with no side effects and no token cost, deliberately: this screen is
    the entry point, so it has to render before anyone has decided to spend
    anything. The model is paid for on click, not on load.

    Blocked suggestions are returned by default rather than filtered out. "Why
    is there nothing here?" is the question this screen most needs to answer,
    and the reasons are actionable — almost all of them are a table waiting in
    the semantics review queue.
    """
    from aid.authoring import HORIZONS, suggest

    horizons = [
        {"id": h.id, "label": h.label, "schedule": h.schedule,
         "window_days": h.window_days, "comparison": h.comparison}
        for h in HORIZONS
    ]

    catalog = _fresh_catalog()
    if catalog is None:
        # No catalog is not an empty catalog. Saying "no suggestions" would
        # blame the data for a profiling step nobody has run yet.
        #
        # Same keys as the success path, deliberately. A fresh install hits this
        # branch first, so a caller reading `authoring_enabled` or `horizons`
        # would break on exactly the response it sees before any other.
        return {
            "catalog": None,
            "horizons": horizons,
            "suggestions": [],
            "counts": {"available": 0, "blocked": 0},
            "authoring_enabled": authoring_enabled(),
            "next_action": "run `aid catalog build` — the schema has not been profiled",
        }

    items = suggest(catalog, include_blocked=include_blocked)
    available = [s for s in items if s.available]
    existing = _existing_watch_questions()

    out = []
    for s in items:
        payload = s.to_dict()
        # A button that silently re-creates a watch you already have is noise.
        payload["already_watched"] = s.question.strip().lower() in existing
        out.append(payload)

    return {
        "catalog": {
            "generated_at": catalog.generated_at,
            "fingerprint": catalog.fingerprint(),
            "tables": len(catalog.tables),
        },
        "horizons": horizons,
        "suggestions": out,
        "counts": {
            "available": len(available),
            "blocked": len(items) - len(available),
        },
        "authoring_enabled": authoring_enabled(),
    }


def _existing_watch_questions() -> set[str]:
    """Questions already covered, promoted or drafted, to mark buttons as taken."""
    questions: set[str] = set()
    for path in WATCH_DIR.glob("*.yaml"):
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError:
            continue
        question = (data.get("question") or "").strip().lower()
        if question:
            questions.add(question)
    return questions


@app.post("/api/admin/watches", status_code=202,
          dependencies=[Depends(require_authoring)])
def author_watch_endpoint(body: AuthorWatchRequest) -> dict[str, Any]:
    """Start authoring. Returns immediately with a job id to poll.

    202 rather than 201: nothing has been created yet, and claiming otherwise
    would have the UI look for a draft that does not exist for another few
    minutes.
    """
    from aid.jobs import JobBusy, registry

    if body.id is not None and not WATCH_ID_RE.match(body.id):
        raise HTTPException(
            status_code=422,
            detail=f"id must match {WATCH_ID_RE.pattern} — it becomes a filename")

    if body.id and ((WATCH_DIR / f"{body.id}.yaml").exists()
                    or (WATCH_DIR / f"_draft_{body.id}.yaml").exists()):
        raise HTTPException(status_code=409, detail=f"a watch named {body.id!r} already exists")

    try:
        job = registry.submit("author_watch", _author_watch_job(body.question.strip(), body.id))
    except JobBusy as exc:
        # 409, not 429: this is not a rate limit, it is a single-slot resource
        # that is currently occupied, and the caller should wait for it.
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    return job.public()


# --------------------------------------------------------------------------
# draft editing and promotion
# --------------------------------------------------------------------------

MAX_DRAFT_BYTES = 64_000

DRAFT_DIRS = {"watches": WATCH_DIR, "semantics": SEMANTICS_DIR}


class DraftText(BaseModel):
    text: str = Field(max_length=MAX_DRAFT_BYTES)


def _draft_path(kind: str, name: str) -> Path:
    """Resolve a draft file from a *name*, never from a caller-supplied path.

    The name is matched against the same pattern a watch id must satisfy and the
    path is then rebuilt here. Nothing the caller sends is ever joined onto a
    directory, so `../` and absolute paths have nowhere to land — which is a
    stronger guarantee than sanitising a path would be.
    """
    directory = DRAFT_DIRS.get(kind)
    if directory is None:
        raise HTTPException(status_code=404, detail=f"unknown draft kind {kind!r}")
    if not WATCH_ID_RE.match(name):
        raise HTTPException(status_code=422, detail=f"invalid draft name {name!r}")

    path = directory / f"_draft_{name}.yaml"
    if path.parent.resolve() != directory.resolve():
        raise HTTPException(status_code=400, detail="refusing to escape the draft directory")
    return path


def _watch_draft_report(text: str) -> dict[str, Any]:
    from aid.authoring import revalidate_watch_text, unresolved_todos

    report = revalidate_watch_text(text)
    return {
        **_diagnostics(report),
        "unresolved": [t.lstrip("# ") for t in unresolved_todos(text)],
    }


def _semantics_draft_report(name: str, text: str) -> dict[str, Any]:
    """Re-prove the grain against live data, exactly as promotion will.

    The editor shows the same verdict the promote button will produce, so a
    reviewer never fixes something, sees green, and is then refused.
    """
    from aid.authoring import unresolved_todos
    from aid.catalog import load_catalog
    from aid.db import PostgresConnector
    from aid.describe import semantics_promotion

    unresolved = [t.lstrip("# ") for t in unresolved_todos(text)]
    catalog = load_catalog()
    if catalog is None:
        return {"id": name, "ok": False, "unresolved": unresolved,
                "errors": [{"rule": "catalog", "message": "no catalog — run `aid catalog build`"}],
                "warnings": []}

    try:
        with PostgresConnector() as db:
            report = semantics_promotion(name, db.conn, catalog).revalidate(text)
    except Exception as exc:                     # noqa: BLE001 — the DB may be down
        return {"id": name, "ok": False, "unresolved": unresolved,
                "errors": [{"rule": "database", "message": f"{type(exc).__name__}: {exc}"}],
                "warnings": []}

    return {**_diagnostics(report), "id": name, "unresolved": unresolved}


def _report_for(kind: str, name: str, text: str) -> dict[str, Any]:
    return (_watch_draft_report(text) if kind == "watches"
            else _semantics_draft_report(name, text))


@app.get("/api/admin/drafts/{kind}/{name}")
def read_draft(kind: str, name: str) -> dict[str, Any]:
    """The draft's text plus the verdict promotion would reach right now."""
    path = _draft_path(kind, name)
    if not path.is_file():
        raise HTTPException(status_code=404, detail=f"no {kind} draft named {name!r}")

    text = path.read_text(encoding="utf-8")
    return {"kind": kind, "name": name, "file": path.name,
            "text": text, "report": _report_for(kind, name, text)}


@app.put("/api/admin/drafts/{kind}/{name}", dependencies=[Depends(require_authoring)])
def write_draft(kind: str, name: str, body: DraftText) -> dict[str, Any]:
    """Save an edited draft. Refuses anything that is not loadable YAML.

    Validation errors do NOT block the save — a reviewer mid-edit must be able
    to keep a file that does not pass the gate yet, or the editor fights them.
    Unparseable YAML is different: that is not a work-in-progress, it is a file
    nothing downstream can read, and writing it would strand the draft.
    """
    path = _draft_path(kind, name)
    if not path.is_file():
        raise HTTPException(status_code=404, detail=f"no {kind} draft named {name!r}")

    try:
        loaded = yaml.safe_load(body.text)
    except yaml.YAMLError as exc:
        raise HTTPException(status_code=422, detail=f"not valid YAML: {exc}") from exc
    if not isinstance(loaded, dict):
        raise HTTPException(
            status_code=422,
            detail=f"expected a mapping at the top level, got {type(loaded).__name__}")

    path.write_text(body.text, encoding="utf-8")
    return {"kind": kind, "name": name, "file": path.name,
            "text": body.text, "report": _report_for(kind, name, body.text)}


class Decision(BaseModel):
    path: str = Field(max_length=200)
    action: Literal["accept", "set"] = "accept"
    value: Any = None


class Decisions(BaseModel):
    decisions: list[Decision] = Field(max_length=200)


def _column_facts(kind: str, name: str) -> list[Any]:
    """The profiled columns of the table a semantics draft describes.

    Read from the committed catalog, so this costs a file read rather than a
    round trip to Postgres — the profile is exactly what `aid catalog build`
    already measured. Watch drafts get nothing: their decidable fields are
    thresholds and vocabularies, not columns of one table.
    """
    if kind != "semantics":
        return []
    from aid.catalog import load_catalog
    from aid.review import ColumnFact

    catalog = load_catalog()
    profile = catalog.table(name) if catalog else None
    if profile is None:
        return []

    return [
        ColumnFact(
            name=col.name,
            type=col.type,
            n_distinct=col.n_distinct,
            rows=profile.row_count,
            null_rate=col.null_rate,
            is_unique=col.is_unique,
            # The one-line reason this column is or is not a plausible key.
            # Cardinality alone is the answer nearly every time, and stating it
            # is cheaper than making someone divide two numbers in their head.
            note=(
                "unique on its own — a key by itself"
                if col.is_unique
                else f"{col.n_distinct:,} distinct over {profile.row_count:,} rows"
                     f"{f', {col.null_rate:.0%} null' if col.null_rate else ''}"
            ),
        )
        for col in profile.columns
    ]


@app.get("/api/admin/drafts/{kind}/{name}/review")
def review_draft(kind: str, name: str) -> dict[str, Any]:
    """The decisions outstanding in a draft, as data rather than as a file.

    This is what a reviewer actually needs: the short list of places the file is
    not proven, each with its basis and its current value. Reading YAML to find
    them is work the machine should be doing.
    """
    from aid.review import extract_items

    path = _draft_path(kind, name)
    if not path.is_file():
        raise HTTPException(status_code=404, detail=f"no {kind} draft named {name!r}")

    text = path.read_text(encoding="utf-8")
    items = extract_items(text, facts=_column_facts(kind, name))
    return {
        "kind": kind,
        "name": name,
        "file": path.name,
        "items": [item.public() for item in items],
        "blocking": sum(1 for item in items if item.blocking),
        "report": _report_for(kind, name, text),
    }


@app.post("/api/admin/drafts/{kind}/{name}/review",
          dependencies=[Depends(require_authoring)])
def decide_draft(kind: str, name: str, body: Decisions) -> dict[str, Any]:
    """Resolve one or more markers, then save.

    Applied to the file's current text and written back atomically-ish — the
    whole set succeeds or nothing is written, so a bad decision in the middle
    cannot leave the draft half-reviewed.
    """
    from aid.review import ReviewError, apply_decisions, extract_items

    path = _draft_path(kind, name)
    if not path.is_file():
        raise HTTPException(status_code=404, detail=f"no {kind} draft named {name!r}")

    text = path.read_text(encoding="utf-8")
    try:
        updated = apply_decisions(text, [d.model_dump() for d in body.decisions])
    except ReviewError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    try:
        loaded = yaml.safe_load(updated)
    except yaml.YAMLError as exc:
        # The edit is ours, not the caller's, so a parse failure here is a bug
        # in the editing rules. Refuse rather than persist a broken draft.
        raise HTTPException(
            status_code=500,
            detail=f"applying those decisions produced invalid YAML: {exc}") from exc
    if not isinstance(loaded, dict):
        raise HTTPException(status_code=500, detail="applying those decisions lost the document")

    path.write_text(updated, encoding="utf-8")
    items = extract_items(updated, facts=_column_facts(kind, name))
    return {
        "kind": kind,
        "name": name,
        "file": path.name,
        "items": [item.public() for item in items],
        "blocking": sum(1 for item in items if item.blocking),
        "report": _report_for(kind, name, updated),
    }


@app.post("/api/admin/drafts/{kind}/{name}/promote",
          dependencies=[Depends(require_authoring)])
def promote_draft(kind: str, name: str) -> dict[str, Any]:
    """Run the real gate, then rename. Identical to the CLI path — same
    `Promotion` object, same checks, same atomic `os.replace`."""
    from aid.authoring import PromotionRefused, watch_promotion

    path = _draft_path(kind, name)
    if not path.is_file():
        raise HTTPException(status_code=404, detail=f"no {kind} draft named {name!r}")

    if kind == "watches":
        promotion = watch_promotion(name)
        try:
            promoted_path = promotion.apply()
        except PromotionRefused as refusal:
            raise HTTPException(status_code=409, detail={
                "message": "the gate refused this draft; nothing was renamed",
                "errors": [{"rule": d.rule, "message": d.message}
                           for d in refusal.report.errors],
            }) from refusal
        return {"promoted": name, "file": promoted_path.name}

    from aid.catalog import load_catalog
    from aid.db import PostgresConnector
    from aid.describe import semantics_promotion

    catalog = load_catalog()
    if catalog is None:
        raise HTTPException(status_code=409, detail="no catalog — run `aid catalog build`")

    with PostgresConnector() as db:
        try:
            promoted_path = semantics_promotion(name, db.conn, catalog).apply()
        except PromotionRefused as refusal:
            raise HTTPException(status_code=409, detail={
                "message": "the gate refused this draft; nothing was renamed",
                "errors": [{"rule": d.rule, "message": d.message}
                           for d in refusal.report.errors],
            }) from refusal
    return {"promoted": name, "file": promoted_path.name}


# --------------------------------------------------------------------------
# Materiality floors on PROMOTED watches
#
# This is the one place the API touches a runnable file. Everything else that
# writes touches only `_draft_*`, which is inert by construction, and that
# boundary was deliberate. It is crossed here on purpose and kept as narrow as
# it can be: only the `materiality:` block is rewritten, the result is parsed
# back through the real `Watch` model and the full rule chain before anything
# is saved, and a file that would stop loading is refused. There is still no
# way through this API to change a question, a dataset, a control total, or to
# trigger a run.
# --------------------------------------------------------------------------


def _watch_path(watch_id: str) -> Path:
    """Resolve a promoted watch from its id, never from a caller path."""
    if not re.fullmatch(r"[a-z][a-z0-9_]*", watch_id or ""):
        raise HTTPException(status_code=422, detail="watch id must be [a-z][a-z0-9_]*")
    path = WATCH_DIR / f"{watch_id}.yaml"
    if not path.is_file():
        raise HTTPException(status_code=404, detail=f"no promoted watch named {watch_id!r}")
    return path


def _load_watch(path: Path) -> Any:
    from aid.contracts import Watch

    try:
        return Watch(**(yaml.safe_load(path.read_text(encoding="utf-8")) or {}))
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"{path.name} does not load: {exc}") from exc


@app.get("/api/admin/watches/{watch_id}/floors")
def recommend_watch_floors(watch_id: str) -> dict[str, Any]:
    """A measured floor recommendation per measure, for approval.

    Measured, not guessed — read off a previous run's extract, which is the
    data at exactly the grain findings are made at. A watch that has never run
    gets `basis: "unmeasurable"` rather than a plausible number, because a
    guessed floor is what produced the problem this endpoint exists to fix.
    """
    from aid.materiality import recommend_floors

    path = _watch_path(watch_id)
    watch = _load_watch(path)
    recommendations = recommend_floors(watch)
    return {
        "watch_id": watch_id,
        "min_relative_change": watch.materiality.min_relative_change,
        "min_absolute_value": watch.materiality.min_absolute_value,
        "recommendations": [r.public() for r in recommendations],
        "actionable": sum(1 for r in recommendations if r.changed),
    }


class FloorDecision(BaseModel):
    """`metric` empty means the watch-level default rather than an override."""

    metric: str = Field(default="", max_length=120)
    min_absolute_value: float = Field(gt=0)


class FloorDecisions(BaseModel):
    floors: list[FloorDecision] = Field(max_length=50)
    min_relative_change: float | None = Field(default=None, gt=0, lt=1)


@app.put("/api/admin/watches/{watch_id}/floors",
         dependencies=[Depends(require_authoring)])
def set_watch_floors(watch_id: str, body: FloorDecisions) -> dict[str, Any]:
    """Write approved floors into a promoted watch, or refuse.

    The rewrite is surgical — only the `materiality:` block — so the section
    comments and the control totals' provenance notes survive untouched. The
    result then goes through `Watch` and the whole rule chain before it is
    written, so this cannot leave a runnable watch that no longer loads.
    """
    from aid.authoring import revalidate_watch_text
    from aid.materiality import apply_floors, recommend_floors

    path = _watch_path(watch_id)
    _load_watch(path)                      # refuse to edit a file already broken

    original = path.read_text(encoding="utf-8")
    try:
        updated = apply_floors(
            original,
            {d.metric: d.min_absolute_value for d in body.floors},
            watch_level=body.min_relative_change,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    report = revalidate_watch_text(updated)
    if not report.ok:
        raise HTTPException(status_code=409, detail={
            "message": "those floors would leave the watch invalid; nothing was written",
            "errors": [{"rule": d.rule, "message": d.message} for d in report.errors],
        })

    path.write_text(updated, encoding="utf-8")
    watch = _load_watch(path)
    recommendations = recommend_floors(watch)
    # Same shape as the GET, so the UI can swap its state for the response
    # rather than refetching and briefly rendering a sheet that disagrees with
    # what it just wrote.
    return {
        "watch_id": watch_id,
        "min_relative_change": watch.materiality.min_relative_change,
        "min_absolute_value": watch.materiality.min_absolute_value,
        "recommendations": [r.public() for r in recommendations],
        "actionable": sum(1 for r in recommendations if r.changed),
        "warnings": [{"rule": d.rule, "message": d.message} for d in report.warnings],
    }


# --------------------------------------------------------------------------
# Running a watch
#
# The most consequential thing this API does. A run calls a paid model several
# times, executes model-written code in a sandbox, materialises a view in
# Postgres and writes a run directory — minutes of work with a real bill
# attached, started by an unauthenticated localhost service.
#
# So it is gated harder than anything else here, and the gates are checked
# BEFORE the job starts rather than surfaced as a failure four minutes in:
#
#   * `AID_ENABLE_AUTHORING` and the `X-AID-Authoring` header, as everywhere.
#   * The watch must pass its own lint. Spending money on a watch the gate
#     already rejects is spending money to be told what lint said instantly.
#   * Docker must be up and the sandbox image built, because the analysis nodes
#     cannot run without them and would burn the planning calls first.
#   * One run at a time, enforced by the registry, so a double-clicked button
#     cannot double-charge.
# --------------------------------------------------------------------------


READY = "ready"


def _run_preflight(watch_id: str) -> list[str]:
    """Everything that would make this run fail or waste money. Empty = go."""
    from aid.authoring import lint_watch_file
    from aid.sandbox import DEFAULT_IMAGE, docker_available, image_exists

    problems: list[str] = []

    report = lint_watch_file(WATCH_DIR / f"{watch_id}.yaml")
    problems += [f"{d.rule}: {d.message}" for d in report.errors]

    if not docker_available():
        problems.append("the Docker daemon is not reachable — the sandbox cannot start, and "
                        "the analysis would abort after the planning calls had been paid for")
    elif not image_exists(DEFAULT_IMAGE):
        problems.append(f"the sandbox image {DEFAULT_IMAGE} is missing — build it with `aid build`")

    return problems


@app.get("/api/admin/watches/{watch_id}/runnable")
def watch_runnable(watch_id: str) -> dict[str, Any]:
    """Whether a run would work, without starting one.

    Lets the button explain itself instead of being mysteriously disabled, and
    lets the reasons be read on a read-only instance too.
    """
    from aid.jobs import registry

    _watch_path(watch_id)
    problems = _run_preflight(watch_id)
    busy = [j.public() for j in registry.running()]
    return {
        "watch_id": watch_id,
        "runnable": not problems and not busy,
        "problems": problems,
        "busy_with": busy[0] if busy else None,
        "authoring_enabled": authoring_enabled(),
    }


# What each graph node is doing, in words a person reading a progress line can
# use. The node names are internal; "eda_hypothesis" tells an operator nothing.
RUN_STAGES = {
    "plan_extract": "planning the extract",
    "derive_semantics": "checking the extract's grain",
    "eda_shape": "exploring the data's shape",
    "eda_hypothesis": "answering the question",
}


class RunRequest(BaseModel):
    """`scripted` replays canned responses — no provider, no cost. It exists so
    the whole path can be exercised without a bill, and only works for watches
    that have fixtures."""

    scripted: bool = False


@app.post("/api/admin/watches/{watch_id}/run", status_code=202,
          dependencies=[Depends(require_authoring)])
def run_watch_endpoint(watch_id: str, body: RunRequest | None = None) -> dict[str, Any]:
    """Start a run. Returns immediately with a job to poll."""
    from aid.jobs import JobBusy, registry

    _watch_path(watch_id)
    scripted = bool(body and body.scripted)

    problems = _run_preflight(watch_id)
    if problems:
        raise HTTPException(status_code=409, detail={
            "message": f"{watch_id} is not runnable; nothing was started and nothing was charged",
            "errors": [{"rule": "preflight", "message": p} for p in problems],
        })

    def work(job: Any) -> dict[str, Any]:
        from aid.runner import run_watch

        job.stage = "starting the sandbox"
        llm = None
        if scripted:
            from aid.scripted_run import scripted_llm_for

            llm = scripted_llm_for(watch_id)
            if llm is None:
                raise ValueError(
                    f"no canned responses exist for {watch_id!r}; scripted mode replays one "
                    f"specific dataset's SQL and would prove nothing here")

        final = run_watch(
            watch_id, llm=llm, echo=False,
            on_node=lambda node: setattr(job, "stage", RUN_STAGES.get(node, node)),
        )

        invariants = final.get("invariants") or []
        failed = [i for i in invariants if not i.passed]
        run_id = final.get("run_id")
        # `status` is not a state key — it is derived by `run_status(state)` and
        # persisted to run.json. Reading it back from the file rather than
        # recomputing keeps one definition of the four terminal states, which
        # is the distinction the UI must not blur (inconclusive is not an
        # all-clear).
        summary = _read_json(RUNS_DIR / str(run_id) / "run.json") or {} if run_id else {}
        return {
            "run_id": run_id,
            "status": summary.get("status"),
            "aborted_reason": final.get("aborted_reason"),
            "findings": len(final.get("findings") or []),
            "invariant_failures": len(failed),
            "scripts": len(final.get("scripts") or []),
            "scripted": scripted,
        }

    try:
        job = registry.submit("run", work)
    except JobBusy as busy:
        raise HTTPException(
            status_code=409,
            detail=f"{busy} — one at a time, so a double-click cannot double-charge") from busy
    return job.public()


@app.get("/api/admin/jobs/{job_id}")
def get_job(job_id: str) -> dict[str, Any]:
    from aid.jobs import registry

    job = registry.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"no job {job_id!r}")
    return job.public()


@app.get("/api/admin/jobs")
def list_jobs(limit: int = 10) -> dict[str, Any]:
    from aid.jobs import registry

    return {
        "enabled": authoring_enabled(),
        "jobs": [job.public() for job in registry.recent(limit)],
    }


@app.get("/api/health")
def health() -> dict[str, Any]:
    return {"ok": True,
            "runs": len(list(RUNS_DIR.glob("*"))) if RUNS_DIR.is_dir() else 0,
            "authoring_enabled": authoring_enabled()}
