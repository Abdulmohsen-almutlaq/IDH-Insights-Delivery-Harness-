"""AI Data Investigation Platform CLI.

    aid check          is everything wired up?
    aid watches        what questions are being monitored
    aid run <watch>    run one
    aid show           the latest brief

Nothing here names a dataset. Examples in help text come from the watches that
actually exist, so this tool reads correctly on any project.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Optional

import typer
import yaml
from psycopg import sql
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.syntax import Syntax
from rich.table import Table

from aid import workspace

REPO = Path(__file__).resolve().parent.parent
WATCH_DIR = workspace.watches_dir()
RUNS_DIR = workspace.runs_dir()
SEMANTICS_DIR = workspace.semantics_dir()

app = typer.Typer(add_completion=False, no_args_is_help=True,
                  help="Autonomous data-analyst harness. The model never computes the numbers.")
db_app = typer.Typer(no_args_is_help=True, help="Database: seed, inspect, shell.")
app.add_typer(db_app, name="db")

catalog_app = typer.Typer(no_args_is_help=True,
                          help="Schema profiling: what can be PROVEN about the data.")
app.add_typer(catalog_app, name="catalog")

watch_app = typer.Typer(no_args_is_help=True,
                        help="Authoring: lint, draft and promote watches.")
app.add_typer(watch_app, name="watch")

semantics_app = typer.Typer(no_args_is_help=True,
                            help="Table semantics: review and promote drafts.")
app.add_typer(semantics_app, name="semantics")

secrets_app = typer.Typer(no_args_is_help=True,
                          help="Connection profiles, credentials encrypted at rest.")
app.add_typer(secrets_app, name="secrets")

console = Console()
err = Console(stderr=True, style="bold red")


@app.callback()
def _main(
    profile: Optional[str] = typer.Option(
        None, "--profile", "-p", envvar="AID_PROFILE",
        help="Scope every path to this connection profile's workspace."),
) -> None:
    """Runs before any command, which is the only place this can work.

    The path constants above are bound at import, and every `aid.*` module that
    holds one is imported lazily inside the command bodies below — so setting
    the environment here reaches all of them, and rebinding the three local ones
    covers this module. A profile scopes a whole process; `AID_PROFILE=acme aid
    run ...` is the same thing without the flag.
    """
    global WATCH_DIR, RUNS_DIR, SEMANTICS_DIR

    if profile:
        try:
            workspace.validate_profile_id(profile)
        except workspace.WorkspaceError as exc:
            err.print(f"[red]{exc}[/]"); raise typer.Exit(2)
        os.environ["AID_PROFILE"] = profile
        workspace.ensure(profile)

    WATCH_DIR = workspace.watches_dir()
    RUNS_DIR = workspace.runs_dir()
    SEMANTICS_DIR = workspace.semantics_dir()

OK, BAD, WARN = "[green]OK[/]", "[red]FAIL[/]", "[yellow]WARN[/]"


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def _watch_ids() -> list[str]:
    """Runnable watches. Underscore-prefixed files are blueprints, not watches."""
    return sorted(p.stem for p in WATCH_DIR.glob("*.yaml") if not p.name.startswith("_"))


def _example_watch() -> str:
    """A real watch id for help text, so examples are never stale or foreign."""
    ids = _watch_ids()
    return ids[0] if ids else "<watch>"


def _latest_run() -> Optional[Path]:
    runs = sorted((p for p in RUNS_DIR.glob("*") if p.is_dir() and not p.name.startswith("_")),
                  key=lambda p: p.name)
    return runs[-1] if runs else None


def _resolve_run(run_id: Optional[str]) -> Path:
    if run_id:
        path = RUNS_DIR / run_id
        if not path.is_dir():
            err.print(f"no run '{run_id}'. Try: aid runs")
            raise typer.Exit(1)
        return path
    path = _latest_run()
    if path is None:
        err.print(f"no runs yet. Try: aid run {_example_watch()}")
        raise typer.Exit(1)
    return path


def _compose(*args: str) -> int:
    return subprocess.run(["docker", "compose", *args], cwd=REPO).returncode


# --------------------------------------------------------------------------
# check
# --------------------------------------------------------------------------


@app.command()
def check(
    llm: bool = typer.Option(True, help="Also call the model (costs ~$0.0001)."),
) -> None:
    """Verify every dependency before spending a run on a broken one."""
    table = Table(show_header=True, header_style="bold")
    table.add_column("component"); table.add_column("status", width=6)
    table.add_column("detail", overflow="fold")
    failures = 0

    # where model-written code will execute
    from aid.sandbox import (
        DEFAULT_IMAGE,
        SandboxUnreachable,
        docker_available,
        image_exists,
        remote_health,
        remote_url,
    )

    executor = remote_url()
    if executor:
        # A configured executor replaces Docker entirely — reporting a missing
        # local daemon here would be a failure for a dependency this run does
        # not have.
        table.add_row("sandbox", OK, f"remote: {executor}")
        try:
            reply = remote_health()
        except (SandboxUnreachable, ValueError) as exc:
            table.add_row("executor", BAD, str(exc)[:90]); failures += 1
        else:
            if reply.get("ok", True):
                detail = reply.get("image") or "ready"
                table.add_row("executor", OK, f"reachable ({detail})")
            else:
                table.add_row("executor", BAD,
                              str(reply.get("detail") or "not ready")[:90]); failures += 1
    elif docker_available():
        table.add_row("sandbox", OK, "local docker")
        if image_exists(DEFAULT_IMAGE):
            table.add_row("sandbox image", OK, DEFAULT_IMAGE)
        else:
            table.add_row("sandbox image", BAD, "missing — run: aid build"); failures += 1
    else:
        table.add_row("sandbox", BAD, "docker not running — start Docker Desktop, or set "
                                      "AID_SANDBOX_URL"); failures += 1
        table.add_row("sandbox image", WARN, "skipped")

    # watches — checked before the data, because the watches DEFINE which
    # tables matter. Nothing here may name a dataset: this tool ships to any
    # project, and hardcoding one means every other project is told its data
    # is missing forever.
    ids = _watch_ids()
    table.add_row("watches", OK if ids else BAD, ", ".join(ids) or "none in watches/")
    failures += 0 if ids else 1

    declared: set[str] = set()
    for name in ids:
        spec = yaml.safe_load((WATCH_DIR / f"{name}.yaml").read_text(encoding="utf-8")) or {}
        declared.update(spec.get("datasets") or [])

    # postgres + the tables the watches actually declare
    try:
        from aid.db import PostgresConnector

        with PostgresConnector() as conn:
            present = set(conn.list_tables())
            where = f"in schema '{conn.source_schema}'"
            if present:
                table.add_row("postgres", OK, f"{len(present)} tables {where}")
            else:
                # A schema that holds nothing is indistinguishable from a schema
                # that does not exist, and both look like "the database is fine"
                # until a catalog build returns nothing. Name it here instead.
                table.add_row("postgres", BAD,
                              f"connected, but 0 tables {where} — set AID_DB_SCHEMA "
                              f"to the schema your tables are in"); failures += 1

            missing = sorted(declared - present)
            if missing:
                table.add_row("watch tables", BAD,
                              f"declared but absent: {', '.join(missing)}"); failures += 1
            elif not declared:
                table.add_row("watch tables", WARN, "no watch declares any dataset")
            else:
                empty = []
                for name in sorted(declared):
                    with conn.conn.cursor() as cur:
                        cur.execute(
                            sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(name)))
                        if cur.fetchone()[0] == 0:
                            empty.append(name)
                if empty:
                    table.add_row("watch tables", BAD,
                                  f"empty: {', '.join(empty)}"); failures += 1
                else:
                    table.add_row("watch tables", OK,
                                  f"{len(declared)} table(s) present and populated")
    except Exception as exc:
        table.add_row("postgres", BAD, f"{type(exc).__name__}: {str(exc)[:70]}"); failures += 1
        table.add_row("watch tables", WARN, "skipped")

    # semantics — a declared table with no grain must never be queried
    undeclared = sorted(t for t in declared if not (SEMANTICS_DIR / f"{t}.yaml").exists())
    if declared:
        if undeclared:
            table.add_row("semantics", BAD,
                          f"no grain declared for: {', '.join(undeclared)}"); failures += 1
        else:
            table.add_row("semantics", OK, f"{len(declared)} table(s) declared")

    # llm config
    from aid import llm as llm_mod
    from aid.llm import LlmConfig

    try:
        cfg = LlmConfig.from_env()
        env_path = llm_mod.DOTENV_PATH
        table.add_row(".env", OK if env_path else BAD,
                      str(env_path) if env_path else
                      "not found — expected at the repo root, or set AID_ENV_FILE")
        failures += 0 if env_path else 1

        keyed = bool(cfg.api_key) or cfg.provider == "local"
        table.add_row("llm config", OK if keyed else BAD,
                      f"{cfg.provider}/{cfg.model} "
                      f"({'key set, ' + str(len(cfg.api_key)) + ' chars' if cfg.api_key else 'NO KEY'}"
                      f", max_tokens={cfg.max_tokens:,}, {cfg.structured_mode})")
        failures += 0 if keyed else 1
    except Exception as exc:
        table.add_row("llm config", BAD, str(exc)[:70]); failures += 1
        keyed = False

    console.print(table)

    if llm and keyed and failures == 0:
        console.print("\n[dim]calling the model...[/]")
        rc = subprocess.run([sys.executable, str(REPO / "scripts" / "check_llm.py")], cwd=REPO)
        if rc.returncode != 0:
            raise typer.Exit(rc.returncode)
    elif llm and not keyed:
        console.print("\n[yellow]Skipping the model call — no API key.[/]")

    if failures:
        err.print(f"\n{failures} check(s) failed.")
        raise typer.Exit(1)
    console.print(f"\n[green]Ready.[/] Run: [bold]aid run {_example_watch()}[/]")


# --------------------------------------------------------------------------
# run
# --------------------------------------------------------------------------


@app.command()
def run(
    watch: str = typer.Argument(..., help="Watch id — see `aid watches`."),
    scripted: bool = typer.Option(False, "--scripted",
                                  help="Replay canned responses — no provider, no cost."),
    run_id: Optional[str] = typer.Option(None, help="Override the generated run id."),
) -> None:
    """Run one watch end to end."""
    if watch not in _watch_ids():
        err.print(f"no watch '{watch}'. Available: {', '.join(_watch_ids())}")
        raise typer.Exit(1)

    from aid.runner import run_watch

    llm = None
    if scripted:
        from aid.scripted_run import SCRIPTED_FOR_WATCH, scripted_llm_for

        llm = scripted_llm_for(watch)
        if llm is None:
            err.print(
                f"--scripted has no canned responses for '{watch}'.\n"
                f"Canned fixtures exist only for: {', '.join(sorted(SCRIPTED_FOR_WATCH))}.\n"
                f"They replay one specific dataset's SQL, so running them against another "
                f"watch would prove nothing. Drop --scripted to use the real model.")
            raise typer.Exit(2)
        console.print("[yellow]scripted mode — canned responses, no model is called[/]\n")

    final = run_watch(watch, llm=llm, run_id=run_id)

    console.print(Panel(final.get("brief") or "(no brief produced)",
                        title="brief", border_style="cyan"))

    failed = [i for i in (final.get("invariants") or []) if not i.passed]
    if final.get("aborted_reason"):
        err.print(f"run aborted: {final['aborted_reason']}")
        raise typer.Exit(1)
    if failed:
        err.print(f"{len(failed)} invariant failure(s):")
        for i in failed:
            err.print(f"  {i.name}: {i.detail}")
        raise typer.Exit(1)


# --------------------------------------------------------------------------
# watches / runs / show / log
# --------------------------------------------------------------------------


@app.command()
def watches() -> None:
    """List declared watches."""
    table = Table(show_header=True, header_style="bold")
    table.add_column("id"); table.add_column("schedule"); table.add_column("threshold")
    table.add_column("question", overflow="fold")
    for name in _watch_ids():
        w = yaml.safe_load((WATCH_DIR / f"{name}.yaml").read_text(encoding="utf-8"))
        table.add_row(name, w.get("schedule", ""),
                      f"{w['threshold']['min_percent_change']:.0%}",
                      " ".join(w["question"].split()))
    console.print(table)
    if (WATCH_DIR / "_template.yaml").exists():
        console.print(
            "\n[dim]New watch: copy watches/_template.yaml to watches/<id>.yaml[/]")


@app.command()
def runs(limit: int = typer.Option(10, "-n", help="How many to show.")) -> None:
    """List past runs, newest last."""
    if not RUNS_DIR.exists():
        console.print("no runs yet."); return
    table = Table(show_header=True, header_style="bold")
    table.add_column("run id"); table.add_column("scripts", justify="right")
    table.add_column("cost", justify="right"); table.add_column("outcome", overflow="fold")

    from aid.notebook import NOTEBOOK_FILENAME

    dirs = sorted((p for p in RUNS_DIR.glob("*") if p.is_dir() and not p.name.startswith("_")),
                  key=lambda p: p.name)[-limit:]
    for d in dirs:
        # notebook.py replays the run; it is not one of its scripts.
        scripts = len([p for p in (d / "scripts").glob("*.py")
                       if p.name != NOTEBOOK_FILENAME]) if (d / "scripts").exists() else 0
        brief = (d / "brief.md")
        if not brief.exists():
            outcome = "[red]incomplete[/]"
        elif "aborted" in brief.read_text(encoding="utf-8")[:200].lower():
            outcome = "[red]aborted[/]"
        elif "Nothing notable" in brief.read_text(encoding="utf-8"):
            outcome = "[dim]nothing notable[/]"
        else:
            outcome = "[green]finding delivered[/]"
        cost = "-"
        summary = d / "context_summary.txt"
        if summary.exists():
            for line in summary.read_text(encoding="utf-8").splitlines():
                if "cost this run" in line:
                    cost = line.split("$")[-1].strip()
        table.add_row(d.name, str(scripts), cost, outcome)
    console.print(table)


@app.command()
def purge(
    days: Optional[int] = typer.Option(None, "--days",
                                       help="Override AID_EXTRACT_TTL_DAYS for this sweep."),
    apply: bool = typer.Option(False, "--apply",
                               help="Actually delete. Without this it only reports."),
) -> None:
    """Delete extracts past the retention window. Keeps the audit trail.

    `extract.parquet` is the only company data a run leaves on disk. The
    manifest, the scripts and the brief stay, so every figure a brief cites is
    still checkable — what is given up is byte-identical replay.

    Reports by default and deletes only with `--apply`, because the cost of
    running it by accident is unrecoverable and the cost of running it twice by
    hand is nothing.
    """
    from aid.retention import purge_extracts, ttl_days

    keep = ttl_days() if days is None else days
    if keep == 0:
        console.print("[yellow]retention disabled[/] (AID_EXTRACT_TTL_DAYS=0) — "
                      "extracts are kept forever.")
        return

    report = purge_extracts(RUNS_DIR, days=keep, dry_run=not apply)
    if not report.purged and not report.failed:
        console.print(f"nothing older than {keep} day(s). "
                      f"{report.kept} extract(s) within the window.")
        return

    table = Table(show_header=True, header_style="bold")
    table.add_column("run id"); table.add_column("age", justify="right")
    table.add_column("size", justify="right"); table.add_column("dated by")
    for item in report.purged:
        table.add_row(item.run_id, f"{item.age_days:.0f}d",
                      f"{item.bytes_held / (1024 * 1024):,.1f} MB", item.dated_by)
    console.print(table)
    console.print(report.summary())

    for run_id, error in report.failed:
        err.print(f"[red]failed[/] {run_id}: {error}")
    if not apply:
        console.print("\n[dim]nothing was deleted — re-run with[/] --apply")


@app.command()
def show(run_id: Optional[str] = typer.Argument(None, help="Defaults to the latest run.")) -> None:
    """Print a run's brief."""
    d = _resolve_run(run_id)
    brief = d / "brief.md"
    if not brief.exists():
        err.print(f"{d.name} has no brief."); raise typer.Exit(1)
    console.print(Panel(brief.read_text(encoding="utf-8"), title=d.name, border_style="cyan"))


@app.command()
def log(run_id: Optional[str] = typer.Argument(None, help="Defaults to the latest run.")) -> None:
    """Print a run's context-window summary."""
    d = _resolve_run(run_id)
    summary = d / "context_summary.txt"
    if not summary.exists():
        err.print(f"{d.name} has no context log."); raise typer.Exit(1)
    console.print(summary.read_text(encoding="utf-8"))


@app.command()
def script(
    run_id: Optional[str] = typer.Argument(None, help="Defaults to the latest run."),
    n: int = typer.Option(2, "-n", help="Which script (1, 2, ...)."),
    output: bool = typer.Option(False, "--output", help="Show stdout instead of the code."),
) -> None:
    """Show the analysis code the model actually wrote — the audit trail."""
    d = _resolve_run(run_id)
    suffix = ".stdout.txt" if output else ".py"
    path = d / "scripts" / f"{n:03d}{suffix}"
    if not path.exists():
        err.print(f"no {path.name} in {d.name}"); raise typer.Exit(1)
    lexer = "text" if output else "python"
    console.print(Panel(Syntax(path.read_text(encoding="utf-8"), lexer, line_numbers=not output),
                        title=f"{d.name}/{path.name}", border_style="magenta"))


# --------------------------------------------------------------------------
# infra
# --------------------------------------------------------------------------


@app.command()
def up() -> None:
    """Start Postgres."""
    raise typer.Exit(_compose("up", "-d"))


@app.command()
def down(volumes: bool = typer.Option(False, "--volumes", help="Also delete the data volume.")) -> None:
    """Stop Postgres."""
    raise typer.Exit(_compose("down", *(["-v"] if volumes else [])))


@app.command()
def build() -> None:
    """Build the pinned sandbox image, wherever this deployment runs code."""
    from aid.sandbox import provision_image, remote_url

    # Follows AID_SANDBOX_URL rather than always building here. Building the
    # image on this host while runs execute on an executor is the failure this
    # avoids: the build succeeds, and the setup screen still says missing.
    target = remote_url()
    console.print(f"building in {'the executor at ' + target if target else 'local Docker'}…")
    try:
        result = provision_image(on_stage=lambda stage: console.print(f"  {stage}"))
    except Exception as exc:                                  # noqa: BLE001
        err.print(str(exc)); raise typer.Exit(1)
    console.print(f"[green]{result['image']} ready[/] on {result['where']}")


# --------------------------------------------------------------------------
# catalog
# --------------------------------------------------------------------------


@catalog_app.command("build")
def catalog_build() -> None:
    """Profile every table and prove every join. No model, no cost."""
    from aid.catalog import build_catalog, save_catalog
    from aid.db import PostgresConnector

    with console.status("[dim]profiling…[/]") as status:
        with PostgresConnector() as conn:
            searched = conn.source_schema
            cat = build_catalog(
                conn, on_progress=lambda t: status.update(f"[dim]profiling {t}…[/]"))

    if not cat.tables:
        err.print(f"no tables in schema '{searched}' — nothing was written.")
        err.print("The connection worked; the schema is where it found nothing. Set "
                  "AID_DB_SCHEMA to the schema holding your tables, or grant the "
                  "connecting role SELECT on them.")
        raise typer.Exit(1)

    path = save_catalog(cat)

    console.print(f"[green]{len(cat.tables)} tables profiled[/] "
                  f"[dim]from schema '{searched}'[/] -> {path}")

    table = Table(show_header=True, header_style="bold")
    table.add_column("table"); table.add_column("rows", justify="right")
    table.add_column("proven key"); table.add_column("semantics")
    for t in cat.tables:
        grain = cat.grains.get(t.name)
        table.add_row(
            t.name, f"{t.row_count:,}",
            "+".join(grain.keys) if grain else "[yellow]none single-column[/]",
            "[green]yes[/]" if t.has_semantics else "[red]MISSING[/]")
    console.print(table)

    fanouts = cat.fanout_pairs()
    if fanouts:
        console.print("\n[bold red]Proven fan-out pairs[/] — joining these on the shared "
                      "key alone multiplies every measure on both sides:")
        for j in fanouts:
            console.print(f"  [red]{j.left} <-> {j.right}[/] on [bold]{j.key}[/]")

    undocumented = cat.undocumented()
    if undocumented:
        console.print(f"\n[yellow]{len(undocumented)} table(s) have no semantics and cannot "
                      f"be queried:[/] {', '.join(undocumented)}")
        console.print("[dim]  a table without a declared grain must not reach the planner[/]")
    if cat.orphan_semantics:
        console.print(f"[yellow]stale semantics files (no such table):[/] "
                      f"{', '.join(cat.orphan_semantics)}")


@catalog_app.command("overview")
def catalog_overview(
    force: bool = typer.Option(False, "--force",
                              help="Overwrite an existing overview."),
) -> None:
    """Write the database's orientation note, from the built catalog.

    One model call per table, each refining the last; the result is reused by
    every table description afterwards. The note is
    ORIENTATION — unproven, never citable, and it loses every disagreement with
    a semantics file or a proven join. It exists because a small-range integer
    column looks the same in every schema, and only knowing what the business
    does says whether it is a quantity to sum or a code to group by.

    Refuses to overwrite by default. A hand-written overview is the better one:
    the traps are the valuable part, and a model can only infer traps the
    schema makes visible.
    """
    from aid.catalog import load_catalog
    from aid.data import OVERVIEW_PATH
    from aid.llm import make_llm
    from aid.overview import generate_overview, write_overview

    cat = load_catalog()
    if cat is None:
        err.print("no catalog. Run: aid catalog build")
        raise typer.Exit(1)

    if OVERVIEW_PATH.exists() and not force:
        err.print(f"{OVERVIEW_PATH.name} already exists. Edit it in the admin UI, or "
                  f"pass --force to regenerate and lose what is there.")
        raise typer.Exit(1)

    with console.status("[dim]writing the overview…[/]"):
        overview = generate_overview(cat, make_llm())
    path = write_overview(overview)

    console.print(f"{OK}  overview -> [bold]{path.relative_to(REPO)}[/]")
    console.print(f"[dim]{len(overview.known_traps)} trap(s) recorded · "
                  f"{len(overview.table_roles)} table role(s)[/]")
    console.print("[dim]review it — it is orientation, and nothing in it was proven[/]")


@catalog_app.command("show")
def catalog_show(table_name: str = typer.Argument(..., help="Table to inspect.")) -> None:
    """Everything proven about one table."""
    from aid.catalog import load_catalog

    cat = load_catalog()
    if cat is None:
        err.print("no catalog. Run: aid catalog build"); raise typer.Exit(1)
    profile = cat.table(table_name)
    if profile is None:
        err.print(f"no table '{table_name}' in the catalog"); raise typer.Exit(1)

    grain = cat.grains.get(table_name)
    console.print(f"[bold]{profile.name}[/]  {profile.row_count:,} rows"
                  f"{'  [yellow](SAMPLED)[/]' if profile.sampled else ''}")
    console.print(f"proven key : {'+'.join(grain.keys) if grain else '[yellow]none[/]'}")
    console.print(f"semantics  : {'yes' if profile.has_semantics else '[red]MISSING[/]'}\n")

    t = Table(show_header=True, header_style="bold")
    for col in ("column", "type", "null %", "distinct", "range / values", "note"):
        t.add_column(col, overflow="fold")
    for c in profile.columns:
        rng = f"{c.min} … {c.max}" if c.min is not None else (
            ", ".join(list(c.top_k)[:4]) if c.top_k else "")
        note = []
        if c.is_unique:
            note.append("[green]unique[/]")
        reason = c.never_sum_reason()
        if reason:
            note.append(f"[red]never sum[/] — {reason}")
        suspicion = c.measure_suspicion()
        if suspicion:
            note.append(f"[yellow]suspect[/] — {suspicion}")
        t.add_row(c.name, c.type, f"{c.null_rate * 100:.1f}", f"{c.n_distinct:,}",
                  rng, " ".join(note))
    console.print(t)

    related = [j for j in cat.joins if table_name in (j.left, j.right)]
    if related:
        console.print("\n[bold]Joins[/]")
        for j in related:
            other = j.right if j.left == table_name else j.left
            tone = "red" if j.fans_out else "dim"
            console.print(f"  [{tone}]{j.kind:<13}[/] {other} on {j.key}")


@catalog_app.command("grep")
def catalog_grep(
    pattern: str = typer.Argument(..., help="Regex over table and column names/values."),
) -> None:
    """Regex over the catalog — a HUMAN debugging tool.

    Deliberately not the retrieval mechanism: keyword matching finds letters,
    not meaning, and fails on schemas like FCT_SLS_TXN.AMT_NET. Table selection
    for watch authoring is a model call over descriptions instead.
    """
    import re

    from aid.catalog import load_catalog

    cat = load_catalog()
    if cat is None:
        err.print("no catalog. Run: aid catalog build"); raise typer.Exit(1)

    rx = re.compile(pattern, re.IGNORECASE)
    hits = 0
    for t in cat.tables:
        matched = [c for c in t.columns
                   if rx.search(c.name) or (c.top_k and any(rx.search(v) for v in c.top_k))]
        if rx.search(t.name) or matched:
            hits += 1
            console.print(f"[bold]{t.name}[/] [dim]{t.row_count:,} rows[/]")
            for c in matched:
                console.print(f"    {c.name:<32} [dim]{c.type}[/]")
    console.print(f"\n[dim]{hits} table(s) matched[/]")


@catalog_app.command("describe")
def catalog_describe(
    tables: list[str] = typer.Argument(None, help="Tables to describe. Default: every "
                                                  "table with no promoted semantics."),
    force: bool = typer.Option(False, "--force", help="Re-describe tables that already "
                                                     "have promoted semantics."),
    workers: int = typer.Option(4, "--workers", "-j", min=1, max=16,
                                help="Tables described concurrently. Each uses its own "
                                     "database connection."),
) -> None:
    """Propose semantics for undocumented tables, then prove what is provable.

    Each table is explored with read-only probe queries, then described. That is
    a bounded loop plus one call, so budget up to `max_iterations + 1` calls per
    table rather than one. Grain candidates are tested in SQL against every
    row; a table whose proposals all fail is written with grain UNKNOWN and
    stays unqueryable, which is the correct outcome rather than a failure.

    Output is a `_draft_<table>.yaml` that `load_semantics` cannot find. It
    becomes live only via `aid semantics promote`.
    """
    from aid.catalog import load_catalog
    from aid.describe import describe_many, write_semantics_draft
    from aid.llm import make_llm
    from aid.prompts import get_prompt

    cat = load_catalog()
    if cat is None:
        err.print("no catalog. Run: aid catalog build")
        raise typer.Exit(1)

    targets = list(tables or [])
    if not targets:
        targets = cat.undocumented() if not force else [t.name for t in cat.tables]
    if not targets:
        console.print("[green]every table already has promoted semantics[/]")
        return

    unknown = [t for t in targets if cat.table(t) is None]
    if unknown:
        err.print(f"not in the catalog: {unknown}")
        raise typer.Exit(1)

    llm = make_llm()
    lanes = min(workers, len(targets))
    # The ceiling, read from the prompt that enforces it, so this line cannot
    # drift from what the loop is actually allowed to spend.
    per_table = (get_prompt("describe_table_probe").max_iterations or 4) + 1
    console.print(f"[dim]describing {len(targets)} table(s), {lanes} at a time — each "
                  f"explored then described, up to {per_table} model calls per table "
                  f"({len(targets) * per_table} max)[/]\n")

    failures = 0
    with console.status("[dim]waiting on the model...[/]"):
        results = list(describe_many(targets, cat, llm, workers=workers))

    for table, result, error in sorted(results, key=lambda r: r[0]):
        if error is not None:
            failures += 1
            console.print(f"{BAD}  [bold]{table}[/]  {type(error).__name__}: {error}")
            continue

        path = write_semantics_draft(result)
        if result.grain_known:
            console.print(f"{OK}  [bold]{table}[/]  grain {result.grain.keys}")
            console.print(f"     [dim]{result.grain.explain()}[/]")
        else:
            why = (f"{len(result.rejected_grains)} candidate(s) tested and rejected"
                   if result.rejected_grains else "the model proposed no key set it believed")
            console.print(f"{WARN}  [bold]{table}[/]  grain UNKNOWN — {why}")
            for rejected in result.rejected_grains:
                console.print(f"     [dim]{rejected.keys} -> {rejected.explain()}[/]")
            console.print("     [dim]stays unqueryable until a human declares the grain — "
                          "correct, not a failure, when the table genuinely has none[/]")

        never_sum = [c.name for c in result.columns if c.never_sum]
        if never_sum:
            console.print(f"     [dim]proven never-sum: {never_sum}[/]")
        console.print(f"     [dim]-> {path.relative_to(REPO)}[/]")

    console.print("\n[dim]review, then:[/] aid semantics promote <table>")
    if failures:
        raise typer.Exit(1)


@semantics_app.command("drafts")
def semantics_drafts() -> None:
    """Semantics drafts awaiting review. These are inert until promoted."""
    from aid.authoring import draft_name, list_drafts

    drafts = list_drafts(SEMANTICS_DIR)
    if not drafts:
        console.print("[dim]no drafts. Create some: aid catalog describe[/]")
        return
    for path in drafts:
        text = path.read_text(encoding="utf-8")
        todos = [line for line in text.splitlines() if "TODO(review)" in line]
        marker = WARN if todos else OK
        console.print(f"{marker}  [bold]{draft_name(path)}[/]"
                      + (f"  [yellow]{len(todos)} unresolved[/]" if todos else ""))


@semantics_app.command("check")
def semantics_check(
    drafts: bool = typer.Option(False, "--drafts",
                                help="Include drafts. Noisier: a draft has not been agreed yet."),
) -> None:
    """Compare the semantics files against each other.

    Every other check in this tool asks about one table. This asks the question
    only the set can answer: does the same column mean the same thing in every
    file that mentions it?
    """
    from aid.consistency import check_consistency

    found = check_consistency(include_drafts=drafts)
    if not found:
        scope = "drafts and promoted files" if drafts else "promoted files"
        console.print(f"{OK}  the {scope} agree with each other")
        return

    for item in found:
        colour = "red" if item.severity == "error" else "yellow"
        console.print(f"[{colour}]{item.severity}[/]  [bold]{item.column}.{item.field}[/]")
        console.print(f"      {item.detail}")
    errors = [f for f in found if f.severity == "error"]
    console.print(f"\n{len(found)} disagreement(s), {len(errors)} blocking")
    if errors:
        raise typer.Exit(1)


@semantics_app.command("promote")
def semantics_promote(
    table: str = typer.Argument(..., help="Table whose draft should go live."),
) -> None:
    """Re-prove the declared grain against live data, then rename into place.

    The draft is judged as edited, not as generated. That is the point of a
    review step — a reviewer who corrects a grain must have that correction
    tested, and promoting on the pre-edit verdict would skip exactly the check
    their edit made necessary.
    """
    from aid.authoring import PromotionRefused
    from aid.catalog import load_catalog
    from aid.db import PostgresConnector
    from aid.describe import semantics_promotion

    cat = load_catalog()
    if cat is None:
        err.print("no catalog. Run: aid catalog build")
        raise typer.Exit(1)

    with PostgresConnector() as db:
        promotion = semantics_promotion(table, db.conn, cat)
        if not promotion.draft.is_file():
            err.print(f"no draft at {promotion.draft.relative_to(REPO)}. "
                      f"Run: aid catalog describe {table}")
            raise typer.Exit(1)
        try:
            path = promotion.apply()
        except PromotionRefused as refusal:
            _print_report(refusal.report)
            console.print(f"\n[red]not promoted[/] — fix {promotion.draft.name} and try again")
            raise typer.Exit(1)

    console.print(f"{OK}  promoted -> [bold]{path.relative_to(REPO)}[/]")
    console.print(f"[dim]{table} is now queryable by the planner[/]")


@semantics_app.command("promote-ready")
def semantics_promote_ready(
    apply: bool = typer.Option(False, "--apply",
                               help="Actually promote. Without this it only reports."),
) -> None:
    """Promote every draft that has nothing left for a human to decide.

    This does NOT relax anything. It runs the same `Promotion.apply()` as
    promoting one table by hand — the grain is re-proven against live data, the
    column set is diffed, and any unresolved review marker still refuses. What
    it removes is the typing, not the gate.

    That distinction is the whole design. Most drafts stall not because they are
    wrong but because promoting nine files by hand is nine commands, so the
    proven ones wait behind the two that need thought.
    """
    from aid.authoring import PromotionRefused
    from aid.catalog import load_catalog
    from aid.data import SEMANTICS_DIR
    from aid.db import PostgresConnector
    from aid.describe import semantics_promotion

    cat = load_catalog()
    if cat is None:
        err.print("no catalog. Run: aid catalog build")
        raise typer.Exit(1)

    drafts = sorted(p.stem.removeprefix("_draft_")
                    for p in SEMANTICS_DIR.glob("_draft_*.yaml"))
    if not drafts:
        console.print("[dim]no drafts. Create some: aid catalog describe[/]")
        return

    ready: list[str] = []
    blocked: list[tuple[str, list[str]]] = []
    with PostgresConnector() as db:
        for table in drafts:
            promotion = semantics_promotion(table, db.conn, cat)
            report = promotion.revalidate(promotion.draft.read_text(encoding="utf-8"))
            errors = [d.message for d in report.diagnostics if d.severity == "error"]
            # `revalidate` covers the grain and the column set; `apply` also
            # refuses on unresolved markers. Ask for both here so the report
            # matches what would actually happen.
            from aid.authoring.rules import unresolved_todos
            errors += [f"unresolved: {line}" for line in
                       unresolved_todos(promotion.draft.read_text(encoding="utf-8"))]
            if errors:
                blocked.append((table, errors))
                continue
            if not apply:
                ready.append(table)
                continue
            try:
                promotion.apply()
                ready.append(table)
            except PromotionRefused as refusal:
                blocked.append((table, [d.message for d in refusal.report.errors]))

    verb = "promoted" if apply else "ready to promote"
    for table in ready:
        console.print(f"{OK}  {table} [dim]{verb}[/]")
    for table, reasons in blocked:
        console.print(f"[yellow]needs review[/]  [bold]{table}[/]")
        for reason in reasons[:3]:
            console.print(f"      {reason[:160]}")

    console.print(f"\n{len(ready)} {verb}, {len(blocked)} still need a human")
    if ready and not apply:
        console.print("[dim]re-run with --apply to promote them[/]")


# --------------------------------------------------------------------------
# watch authoring
# --------------------------------------------------------------------------


def _print_report(report, *, verbose: bool = True) -> None:
    """One lint report. Errors first — a reviewer reads top-down and the
    blocking items are the ones that change what they do next."""
    from aid.authoring import LintReport   # noqa: F401  (typing only, at runtime)

    status = OK if report.ok else BAD
    counts = []
    if report.errors:
        counts.append(f"[red]{len(report.errors)} error(s)[/]")
    if report.warnings:
        counts.append(f"[yellow]{len(report.warnings)} warning(s)[/]")
    suffix = f"  {', '.join(counts)}" if counts else ""
    console.print(f"{status}  [bold]{report.watch_id}[/]{suffix}")

    if not verbose:
        return
    # Diagnostic text carries regexes and column lists — `[a-z0-9_]` is valid
    # Rich markup and gets swallowed, printing `^*$` for the pattern the reader
    # most needs to see.
    for diagnostic in report.errors:
        console.print(f"    [red]x[/] [dim]{diagnostic.rule}[/]  "
                      f"{escape(diagnostic.message)}")
    for diagnostic in report.warnings:
        console.print(f"    [yellow]![/] [dim]{diagnostic.rule}[/]  "
                      f"{escape(diagnostic.message)}")


@watch_app.command("lint")
def watch_lint(
    watch_id: Optional[str] = typer.Argument(None, help="Defaults to every promoted watch."),
    rules: bool = typer.Option(False, "--rules", help="List the rules instead of running them."),
) -> None:
    """Audit watches against the catalog and the promoted semantics.

    The same rule chain that gates a generated draft, applied to whatever is on
    disk. That ordering is deliberate: a gate first proven against hand-written
    watches is a gate worth trusting when it starts approving generated ones.
    """
    from aid.authoring import lint_all, registered_rules

    if rules:
        table = Table(box=None, pad_edge=False)
        table.add_column("rule", style="bold")
        table.add_column("checks")
        for entry in registered_rules():
            table.add_row(entry.name, entry.summary)
        console.print(table)
        return

    reports = lint_all(watch_id)
    if not reports:
        console.print(f"[yellow]no watches in {WATCH_DIR}[/]")
        return

    for report in reports:
        _print_report(report)

    failed = [r for r in reports if not r.ok]
    warned = sum(len(r.warnings) for r in reports)
    console.print()
    if failed:
        console.print(f"[red]{len(failed)} of {len(reports)} watch(es) have blocking errors[/]")
        raise typer.Exit(1)
    note = f", {warned} warning(s)" if warned else ""
    console.print(f"[green]{len(reports)} watch(es) clean{note}[/]")


@watch_app.command("new")
def watch_new(
    question: str = typer.Argument(..., help="What you want monitored, in plain English."),
    watch_id: Optional[str] = typer.Option(None, "--id", help="Override the generated id."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the table-selection review."),
) -> None:
    """Draft a watch from a plain-English question.

    Two model calls: one to choose tables, one to draft. The first is shown to
    you before the second is spent, because bad retrieval is the likeliest
    failure and four table names is the cheapest thing a human can check.

    The draft is written `_draft_<id>.yaml`, which the runner cannot load. It
    goes live only via `aid watch promote`.
    """
    from aid.authoring import (
        AuthoringContext,
        author_watch,
        render_watch_yaml,
        validate_rendered,
        watch_ids,
        write_watch_draft,
    )
    from aid.llm import make_llm

    ctx = AuthoringContext.load(existing_watch_ids=watch_ids())
    if ctx.catalog is None:
        err.print("no catalog. Run: aid catalog build")
        raise typer.Exit(1)

    documented = [t.name for t in ctx.catalog.tables if ctx.semantics_for(t.name)]
    if not documented:
        err.print("no tables have promoted semantics. Run: aid catalog describe")
        raise typer.Exit(1)

    def review(selection) -> bool:
        console.print("\n[bold]tables selected[/]")
        for choice in selection.tables:
            console.print(f"  {choice.table:<38} [dim]{choice.why}[/]")
        if yes:
            return True
        return typer.confirm("\ndraft a watch from these?", default=True)

    console.print(f"[dim]searching {len(documented)} documented table(s)...[/]")
    with console.status("[dim]thinking...[/]"):
        outcome = author_watch(question, ctx, make_llm(), watch_id=watch_id,
                               on_selection=review)

    if outcome.refused:
        console.print(Panel(outcome.refusal_reason, title="cannot be answered",
                            border_style="yellow"))
        console.print("[dim]No watch written. A watch monitoring something adjacent to what "
                      "you asked would be worse than none.[/]")
        raise typer.Exit(1)

    if outcome.draft is None:
        console.print("[yellow]cancelled — no drafting call was made[/]")
        raise typer.Exit(1)

    if not outcome.ok:
        _print_report(outcome.report)
        console.print(f"\n[red]gate rejected the draft after {outcome.attempts} attempt(s)[/]")
        console.print("[dim]The draft was not written. Rephrase, or run "
                      "`aid watch lint --rules` to see what it had to satisfy.[/]")
        raise typer.Exit(1)

    text = render_watch_yaml(outcome.draft, source_question=question)
    round_trip = validate_rendered(text, ctx)
    if not round_trip.ok:
        _print_report(round_trip)
        err.print("rendered YAML failed its round-trip check; nothing was written")
        raise typer.Exit(1)

    path = write_watch_draft(outcome.draft.id, text)
    console.print(f"\n{OK}  [bold]{outcome.draft.id}[/] drafted in {outcome.attempts} attempt(s)")
    if outcome.report and outcome.report.warnings:
        for diagnostic in outcome.report.warnings:
            console.print(f"    [yellow]![/] [dim]{diagnostic.rule}[/]  {diagnostic.message}")
    console.print(f"     -> {path.relative_to(REPO)}")
    console.print(f"\n[dim]review it, resolve every TODO(review), then:[/] "
                  f"aid watch promote {outcome.draft.id}")


@watch_app.command("bootstrap")
def watch_bootstrap(
    count: int = typer.Option(3, "--count", min=1, help="How many watches to draft and promote."),
) -> None:
    """Draft and promote a starter set of watches from proven suggestions.

    For a fresh connection with no watches yet: `aid catalog build` and
    `aid catalog describe` have to have run first, same as `aid watch new`.
    From there this needs no question typed in — candidates come from
    `aid.authoring.suggest`, which proposes shapes from proven column
    cardinality and join safety, not from a model guessing at tables.

    The first candidate is a single-table question where possible; the rest
    are multi-table. That split matters for more than variety: a single-table
    measure and time axis can be probed directly, so its threshold gets
    GROUNDED against the real measured volatility. A multi-table shape would
    need the join reproduced outside the extract step to probe safely, so its
    threshold is generated and flagged for review instead — this command
    reports which happened for each watch, it does not paper over the
    difference.

    Every watch goes through the same loop `aid watch new` uses for suggestion
    buttons in the UI: propose, lint, probe, ground the threshold, verify,
    then render and promote — no separate code path invented for this command.
    Already-promoted table combinations are skipped so re-running this adds
    watches rather than repeating ones you have.
    """
    from aid.authoring import (
        AuthoringContext,
        PromotionRefused,
        author_from_suggestion,
        provenance_for,
        render_watch_yaml,
        suggest,
        unresolved_todos,
        watch_ids,
        watch_promotion,
        write_watch_draft,
    )
    from aid.authoring.suggest import Suggestion
    from aid.catalog import load_catalog
    from aid.db import PostgresConnector
    from aid.llm import make_llm

    cat = load_catalog()
    if cat is None:
        err.print("no catalog. Run: aid catalog build")
        raise typer.Exit(1)

    documented = [t.name for t in cat.tables if AuthoringContext.load().semantics_for(t.name)]
    if not documented:
        err.print("no tables have promoted semantics. Run: aid catalog describe")
        raise typer.Exit(1)

    # Tables an existing promoted watch already extracts from. Not a perfect
    # duplicate check — two different questions can share a table set — but it
    # is what stops a re-run from proposing the same shape suggest() already
    # covered, without hand-parsing what each watch's SELECT actually reads.
    used_tables: set[frozenset[str]] = set()
    for path in sorted(WATCH_DIR.glob("*.yaml")):
        if path.name.startswith("_"):
            continue
        try:
            loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError:
            continue
        if isinstance(loaded, dict) and loaded.get("datasets"):
            used_tables.add(frozenset(loaded["datasets"]))

    candidates = [s for s in suggest(cat) if s.available
                 and frozenset(s.tables) not in used_tables]
    general = [s for s in candidates if len(s.tables) == 1]
    advanced = [s for s in candidates if len(s.tables) > 1]

    picks: list[Suggestion] = []
    if general:
        picks.append(general.pop(0))
    picks.extend(advanced[: max(0, count - len(picks))])
    # A shortfall (too few candidates, or every table already watched) is
    # reported, not padded with a duplicate — a duplicate watch is worse than
    # one fewer.
    if len(picks) < count:
        console.print(f"[yellow]only {len(picks)} unused candidate(s) available "
                      f"(asked for {count})[/]")

    llm = make_llm()
    results: list[tuple[str, str, bool]] = []
    with PostgresConnector() as db:
        for suggestion in picks:
            ctx = AuthoringContext.load(existing_watch_ids=watch_ids())
            outcome = author_from_suggestion(suggestion, ctx, llm, conn=db.conn)

            if not outcome.ok:
                results.append((suggestion.question, f"stopped at {outcome.stopped_at}", False))
                continue

            # `grounded_thresholds` is what drops the min_amount TODO(review)
            # marker once the threshold gate has actually accepted a measured
            # value — a general (single-table, probeable) suggestion gets this;
            # an advanced (multi-table) one cannot be safely probed, so its
            # threshold is the model's own guess and keeps the marker.
            text = render_watch_yaml(outcome.draft, provenance=provenance_for(outcome),
                                     grounded_thresholds=outcome.grounded)
            write_watch_draft(outcome.draft.id, text)

            # `promote` refuses on principle while any TODO(review) remains —
            # that marker is the one thing standing between a guessed threshold
            # and a live watch. This command does not override that: an
            # ungrounded watch stays a draft, same as `aid watch new` leaves one,
            # and is reported as needing a human before it can run.
            if unresolved_todos(text):
                results.append((outcome.draft.id, "drafted — threshold needs review, "
                                                   f"then: aid watch promote {outcome.draft.id}",
                                False))
                continue

            try:
                watch_promotion(outcome.draft.id).apply()
            except PromotionRefused as refusal:
                results.append((outcome.draft.id, f"drafted but not promoted — "
                                                   f"{len(refusal.report.errors)} error(s) on review",
                                False))
                continue

            results.append((outcome.draft.id, "promoted, grounded threshold", True))

    console.print()
    for name, status, ok in results:
        marker = OK if ok else "[yellow]![/]"
        console.print(f"{marker}  [bold]{name}[/]  — {status}")
    console.print(f"\n[dim]{sum(1 for *_, ok in results if ok)} of "
                  f"{len(results)} attempted watch(es) promoted.[/]")


@watch_app.command("promote")
def watch_promote(
    watch_id: str = typer.Argument(..., help="Draft to promote (without the _draft_ prefix)."),
) -> None:
    """Re-validate a draft against live metadata, then rename it into place.

    Validation runs over the file's *current* text, not over what was generated.
    The review step exists so a human can edit the draft; promoting on the
    pre-edit verdict would wave through exactly what review is meant to catch.
    """
    from aid.authoring import PromotionRefused, watch_promotion

    promotion = watch_promotion(watch_id)
    if not promotion.draft.is_file():
        err.print(f"no draft at {promotion.draft.relative_to(REPO)}")
        raise typer.Exit(1)

    try:
        path = promotion.apply()
    except PromotionRefused as refusal:
        _print_report(refusal.report)
        console.print(f"\n[red]not promoted[/] — fix {promotion.draft.name} and try again")
        raise typer.Exit(1)

    console.print(f"{OK}  promoted -> [bold]{path.relative_to(REPO)}[/]")
    console.print(f"[dim]run it:[/] aid run {watch_id}")


@watch_app.command("drafts")
def watch_drafts() -> None:
    """Drafts awaiting review. These are inert until promoted."""
    from aid.authoring import draft_name, list_drafts, revalidate_watch_text, unresolved_todos

    drafts = list_drafts(WATCH_DIR)
    if not drafts:
        console.print("[dim]no drafts. Create one: aid watch new \"<question>\"[/]")
        return

    for path in drafts:
        text = path.read_text(encoding="utf-8")
        report = revalidate_watch_text(text)
        report.watch_id = draft_name(path)
        _print_report(report)
        # Outstanding review markers are what actually blocks promotion, so a
        # listing that omits them would show a clean draft that cannot be
        # promoted and give no hint why.
        for todo in unresolved_todos(text):
            console.print(f"    [yellow]?[/] [dim]review[/]  {todo.lstrip('# ')}")


@db_app.command("seed")
def db_seed(skip_geolocation: bool = typer.Option(True, help="Skip the 1M-row geolocation table.")) -> None:
    """Load the demo dataset (Olist) into Postgres.

    A convenience for the bundled example only. Real deployments point the
    connector at an existing warehouse and never run this.
    """
    args = [sys.executable, str(REPO / "scripts" / "seed_olist.py")]
    if skip_geolocation:
        args.append("--skip-geolocation")
    raise typer.Exit(subprocess.run(args, cwd=REPO).returncode)


@db_app.command("tables")
def db_tables() -> None:
    """List source tables, with row estimates and whether semantics are declared."""
    from aid.db import PostgresConnector

    table = Table(show_header=True, header_style="bold")
    table.add_column("table"); table.add_column("rows", justify="right")
    table.add_column("cols", justify="right"); table.add_column("grain", overflow="fold")

    with PostgresConnector() as conn:
        for name in conn.list_tables():
            d = conn.describe_table(name)
            sem = d["semantics"]
            grain = ("[red]no semantics declared[/]" if "_error" in sem
                     else f"[green]{', '.join(sem.get('grain_keys', []))}[/]")
            rows = f"{d['approx_rows']:,}" if d["approx_rows"] else "-"
            table.add_row(name, rows, str(len(d["columns"])), grain)
    console.print(table)


@db_app.command("shell")
def db_shell(admin: bool = typer.Option(False, "--admin", help="Connect as aid_admin.")) -> None:
    """Open psql inside the container."""
    user = "aid_admin" if admin else "aid_reader"
    env = [] if admin else ["-e", "PGPASSWORD=aid_reader_dev_only"]
    raise typer.Exit(subprocess.run(
        ["docker", "exec", "-it", *env, "aid-postgres", "psql", "-U", user, "-d", "aid"]).returncode)


@db_app.command("scratch")
def db_scratch(clean: bool = typer.Option(False, "--clean", help="Drop leftover views.")) -> None:
    """Inspect (or clear) the scratch schema the agent writes views into."""
    sql = ("SELECT table_name FROM information_schema.views WHERE table_schema='aid_scratch'")
    if clean:
        sql = "DROP SCHEMA aid_scratch CASCADE; CREATE SCHEMA aid_scratch AUTHORIZATION aid_reader;"
    raise typer.Exit(subprocess.run(
        ["docker", "exec", "aid-postgres", "psql", "-U", "aid_admin", "-d", "aid", "-c", sql]).returncode)


# --------------------------------------------------------------------------
# secrets — connection profiles
# --------------------------------------------------------------------------


@secrets_app.command("init")
def secrets_init(
    keyring_store: bool = typer.Option(True, "--keyring/--print",
                                       help="Store in the OS keyring, or print it."),
) -> None:
    """Generate an encryption key.

    The key must not live beside the profiles it protects: anyone who can read
    one could then read the other, which is the only thing this defends against.
    So it goes to the OS keyring, or to your secret manager via the printed
    value — never to a file in this repo.
    """
    from aid.secrets import KEY_ENV, KEYRING_SERVICE, KEYRING_USER, generate_key

    key = generate_key()
    if keyring_store:
        try:
            import keyring

            keyring.set_password(KEYRING_SERVICE, KEYRING_USER, key)
            console.print(f"[green]key stored[/] in the OS keyring "
                          f"({KEYRING_SERVICE}/{KEYRING_USER}).")
            console.print(f"[dim]On a server, export it instead:[/] {KEY_ENV}=...")
            return
        except Exception as exc:                   # noqa: BLE001
            err.print(f"[yellow]keyring unavailable[/] ({type(exc).__name__}); "
                      f"printing instead.")

    console.print(f"{KEY_ENV}={key}")
    console.print("\n[dim]Put this in your secret manager or environment. "
                  "It is not stored anywhere by this command.[/]")


@secrets_app.command("add")
def secrets_add(
    profile_id: str = typer.Argument(..., help="Short name, e.g. acme-prod."),
    dsn: str = typer.Option(..., prompt="DSN (input hidden)", hide_input=True,
                            help="postgresql://user:password@host:port/db"),
    label: str = typer.Option("", "--label", help="Human-readable description."),
    readonly: bool = typer.Option(False, "--readonly",
                                  help="The database will not grant CREATE."),
    overwrite: bool = typer.Option(False, "--overwrite"),
) -> None:
    """Store a connection, credential encrypted.

    The DSN is prompted with the input hidden rather than taken as a bare
    argument, so the password does not land in shell history or in the process
    list of a shared machine.
    """
    from aid.secrets import ProfileStore, SecretsError

    try:
        profile = ProfileStore().add(profile_id, dsn, label=label,
                                     readonly=readonly, overwrite=overwrite)
    except SecretsError as exc:
        err.print(f"[red]{exc}[/]"); raise typer.Exit(1)

    console.print(f"[green]stored[/] {profile.id} -> {profile.redacted()}")
    console.print(f"[dim]use it with[/] AID_PROFILE={profile.id} [dim]or[/] "
                  f"aid run <watch> --profile {profile.id}")


@secrets_app.command("list")
def secrets_list() -> None:
    """Stored profiles. Passwords are never shown."""
    from aid.secrets import ProfileStore, SecretsError, active_profile_id

    try:
        profiles = ProfileStore().load()
    except SecretsError as exc:
        err.print(f"[red]{exc}[/]"); raise typer.Exit(1)

    if not profiles:
        console.print("no profiles. Add one with `aid secrets add <id>`.")
        return

    active = active_profile_id()
    table = Table(show_header=True, header_style="bold")
    table.add_column("id"); table.add_column("connection", overflow="fold")
    table.add_column("mode"); table.add_column("at rest")
    for profile in profiles.values():
        marker = " [green]*[/]" if profile.id == active else ""
        table.add_row(
            profile.id + marker,
            profile.redacted(),
            "read-only" if profile.readonly else "scratch-write",
            "[green]encrypted[/]" if profile.encrypted else "[red]PLAINTEXT[/]",
        )
    console.print(table)
    if active:
        console.print(f"[dim]* AID_PROFILE={active}[/]")


@secrets_app.command("remove")
def secrets_remove(profile_id: str = typer.Argument(...)) -> None:
    """Forget a profile. The database is untouched."""
    from aid.secrets import ProfileStore

    if ProfileStore().remove(profile_id):
        console.print(f"[green]removed[/] {profile_id}")
    else:
        err.print(f"no profile {profile_id!r}"); raise typer.Exit(1)


@secrets_app.command("check")
def secrets_check(profile_id: Optional[str] = typer.Argument(None)) -> None:
    """Decrypt and connect, without running anything.

    Separates the two ways this fails — a key that cannot decrypt, and a
    database that will not answer — because they have nothing to do with each
    other and the fixes are unrelated.
    """
    from aid.secrets import ProfileStore, SecretsError, resolve_dsn

    try:
        dsn, readonly = resolve_dsn(profile_id)
    except SecretsError as exc:
        err.print(f"[red]decrypt failed:[/] {exc}"); raise typer.Exit(1)
    console.print("[green]ok[/] credential decrypted")

    try:
        import psycopg

        from aid.db.postgres import harden_dsn

        with psycopg.connect(harden_dsn(dsn)) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT current_user, current_database()")
                user, database = cur.fetchone()
                cur.execute("SHOW statement_timeout")
                timeout = cur.fetchone()[0]
    except Exception as exc:                       # noqa: BLE001
        err.print(f"[red]connect failed:[/] {type(exc).__name__}: {exc}")
        raise typer.Exit(1)

    console.print(f"[green]ok[/] connected as {user} to {database}")
    console.print(f"      statement_timeout={timeout}, "
                  f"mode={'read-only' if readonly else 'scratch-write'}")


@secrets_app.command("rotate")
def secrets_rotate(
    apply: bool = typer.Option(False, "--apply", help="Actually re-encrypt."),
) -> None:
    """Re-encrypt every credential under a new key.

    Prints the new key; nothing is written without `--apply`. Store the new key
    before applying — once rotated, the old one decrypts nothing.
    """
    from aid.secrets import KEY_ENV, ProfileStore, SecretsError, generate_key, load_key

    store = ProfileStore()
    try:
        old = load_key()
        profiles = store.load()
    except SecretsError as exc:
        err.print(f"[red]{exc}[/]"); raise typer.Exit(1)

    if not profiles:
        console.print("no profiles to rotate."); return

    new = generate_key()
    console.print(f"{KEY_ENV}={new}\n")
    if not apply:
        console.print(f"[dim]{len(profiles)} profile(s) would be re-encrypted. "
                      f"Save the key above, then re-run with[/] --apply")
        return

    try:
        count = store.rotate(old, new)
    except SecretsError as exc:
        err.print(f"[red]rotation failed, nothing changed:[/] {exc}")
        raise typer.Exit(1)
    console.print(f"[green]re-encrypted[/] {count} profile(s). "
                  f"Set {KEY_ENV} to the key above before the next run.")


if __name__ == "__main__":
    app()


@app.command()
def workspaces() -> None:
    """Data directories, one per profile.

    A workspace holds runs, watches, semantics and a catalog. It separates data
    so each customer's watches and extracts can be backed up, moved or deleted
    as one unit — it does not isolate them from each other. Anything that can
    read one can read the next; that needs auth, which does not exist yet.
    """
    from aid.secrets import ProfileStore, SecretsError

    try:
        profiles = set(ProfileStore().load())
    except SecretsError:
        profiles = set()

    on_disk = workspace.list_workspaces()
    active = workspace.active_profile()

    table = Table(show_header=True, header_style="bold")
    table.add_column("profile"); table.add_column("runs", justify="right")
    table.add_column("watches", justify="right"); table.add_column("catalog")
    table.add_column("credential")

    def row(name: str | None) -> None:
        paths = workspace.all_paths(name)
        runs = len([d for d in paths["runs"].glob("*") if d.is_dir()]) \
            if paths["runs"].is_dir() else 0
        watches = len([f for f in paths["watches"].glob("*.yaml")
                       if not f.name.startswith("_")]) if paths["watches"].is_dir() else 0
        label = name or "(default)"
        if name is not None and name == active:
            label += " [green]*[/]"
        table.add_row(
            label, str(runs), str(watches),
            "[green]built[/]" if paths["catalog"].is_file() else "[dim]none[/]",
            "[green]stored[/]" if name in profiles else
            ("[dim]env var[/]" if name is None else "[yellow]missing[/]"),
        )

    row(None)
    for name in sorted(profiles | set(on_disk)):
        row(name)
    console.print(table)

    orphans = sorted(profiles - set(on_disk))
    if orphans:
        console.print(f"[dim]no data yet: {', '.join(orphans)} "
                      f"— created on first use[/]")


@app.command()
def links() -> None:
    """The URLs this machine's containers are reachable at, ready to paste.

    Everything here is read off the running containers and the environment, not
    off the compose file's defaults — a port that was overridden or a container
    that is down would otherwise be reported as a working link.
    """
    from aid.db.postgres import DEFAULT_DSN
    from aid.sandbox import remote_url

    def running(name: str) -> str | None:
        try:
            result = subprocess.run(
                ["docker", "inspect", "-f", "{{.State.Status}}", name],
                capture_output=True, text=True, timeout=15)
        except (OSError, subprocess.SubprocessError):
            return None
        return result.stdout.strip() if result.returncode == 0 else None

    table = Table(show_header=True, header_style="bold")
    table.add_column("what"); table.add_column("paste this", overflow="fold")
    table.add_column("status", width=10)

    # --- database ---
    dsn = os.environ.get("AID_DB_DSN") or DEFAULT_DSN
    state = running("aid-postgres")
    table.add_row("database\n[dim]AID_DB_DSN[/]", _redact(dsn),
                  OK if state == "running" else (WARN if state else BAD))

    # --- sandbox executor ---
    port = os.environ.get("SANDBOX_PORT", "8091")
    url = remote_url() or f"http://localhost:{port}"
    state = running("aid-sandbox-executor")
    if state == "running":
        status = OK
    elif remote_url():
        # Configured but not this machine's container — it may well be someone
        # else's host, so an absent local container is not a failure.
        status = OK
    else:
        status = WARN
    table.add_row("sandbox\n[dim]AID_SANDBOX_URL[/]", url, status)

    # --- web ui ---
    web_port = os.environ.get("WEB_PORT", "8080")
    state = running("aid-web")
    table.add_row("web ui\n[dim]browser[/]", f"http://localhost:{web_port}/setup",
                  OK if state == "running" else WARN)

    console.print(table)

    if not running("aid-sandbox-executor") and not remote_url():
        console.print("\n[dim]The sandbox executor is optional — without it, analysis runs "
                      "in local Docker. To start it:[/]")
        console.print("  docker compose up -d sandbox")
        console.print("  [dim]then put its URL in .env:[/] AID_SANDBOX_URL=http://localhost:"
                      f"{port}")

    if not (os.environ.get("AID_SANDBOX_TOKEN") or "").strip():
        console.print("\n[yellow]No AID_SANDBOX_TOKEN set.[/] [dim]The executor mounts the "
                      "Docker socket, so anything that can reach its port can start "
                      "containers on this host. Set a token before exposing it.[/]")


def _redact(dsn: str) -> str:
    """Never print a password, even a local development one.

    A pasted terminal is the most common way a credential leaves a machine, and
    this command exists to be pasted from.
    """
    import re

    return re.sub(r"://([^:/@]+):[^@]*@", r"://\1:***@", dsn)
