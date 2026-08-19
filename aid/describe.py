"""Bootstrapping semantics for a table nobody documented.

A table without a declared grain cannot be queried by this system at all — the
planner is told not to touch it — so on any real warehouse the blocker is not
analysis, it is that nobody will hand-write a hundred YAML files.

A model can write them. What a model cannot do is be trusted about grain, since
getting grain wrong is precisely how every aggregate downstream becomes silently
wrong. So the split is:

    the model proposes          names, meanings, units, candidate grains
    SQL disposes                which candidate grain actually holds, which
                                columns are ratio-shaped, what each join's
                                real cardinality is

Every line in the generated file is labelled with which of those it came from.
PROVEN survived a query over every row. GUESSED is a model's opinion and is what
review is for. SUSPECT is a hint that something looks wrong where nothing can
prove it. A reviewer who reads only the GUESSED lines has read the right lines.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Literal

from psycopg import sql
from pydantic import BaseModel, Field

from aid.authoring.lifecycle import Promotion, draft_path, promoted_path
from aid.authoring.models import TODO_MARKER, Diagnostic, LintReport
from aid.authoring.render import scalar
from aid.catalog import Catalog, GrainProof, TableProfile, prove_grain
from aid.data import SEMANTICS_DIR
from aid.prompts import get_prompt
from aid.sqlguard import check_select

SAMPLE_ROWS = 20
MAX_GRAIN_CANDIDATES = 4

# Below this many distinct values a numeric column is an ordinal or a code, not
# a quantity — so additivity stays a question for a person rather than being
# derived. Set above the largest dimension cardinality seen in practice and
# well below any real measure's.
CONTINUOUS_MIN_DISTINCT = 500

# A probe is a question about shape — "does this key repeat", "how many rows
# have a null here". Those answer in a handful of rows. A probe that wants
# thousands is asking for the data itself, which is not what this step is for.
PROBE_MAX_ROWS = 50

# Guards the prompt, not the database: 50 wide rows pasted back into the next
# turn crowds out the column profile that is actually load-bearing.
PROBE_MAX_CHARS = 4_000


# --------------------------------------------------------------------------
# What the model returns
# --------------------------------------------------------------------------


class ColumnProposal(BaseModel):
    name: str
    meaning: str = ""
    unit: str | None = None
    additive: bool | None = None
    role: Literal["key", "dimension", "measure", "timestamp", "metadata"] = "metadata"


class JoinProposal(BaseModel):
    table: str = Field(description="The other table.")
    local_column: str
    remote_column: str


class SemanticsProposal(BaseModel):
    """A model's reading of one table. None of it is believed yet."""

    description: str = ""
    grain_statement: str = Field(default="", description="One row = what, in plain English.")
    grain_candidates: list[list[str]] = Field(
        default_factory=list,
        description="Candidate key sets, most likely correct first. Each is tested in SQL.",
    )
    time_column: str | None = None
    columns: list[ColumnProposal] = Field(default_factory=list)
    suspected_joins: list[JoinProposal] = Field(default_factory=list)

    def column(self, name: str) -> ColumnProposal | None:
        return next((c for c in self.columns if c.name == name), None)


# --------------------------------------------------------------------------
# What survives proving
# --------------------------------------------------------------------------


@dataclass
class ProvenColumn:
    """One column after the model's opinion has met the profiler's evidence.

    `basis` is the whole product: it is what a reviewer reads to decide whether
    to believe the line above it.
    """

    name: str
    type: str
    meaning: str
    role: str
    unit: str | None = None
    additive: bool | None = None
    basis: str = ""
    never_sum: bool = False


@dataclass
class DescribeResult:
    table: str
    profile: TableProfile
    proposal: SemanticsProposal
    grain: GrainProof | None
    rejected_grains: list[GrainProof] = field(default_factory=list)
    columns: list[ProvenColumn] = field(default_factory=list)
    joins: list[Any] = field(default_factory=list)          # JoinProof
    warnings: list[str] = field(default_factory=list)
    # Every query the model ran while working this table out. Kept because a
    # loop whose reasoning is not on the record cannot be reviewed — and review
    # is the entire point of writing a draft rather than a live file.
    probes: list[dict[str, Any]] = field(default_factory=list)

    @property
    def grain_known(self) -> bool:
        return self.grain is not None and self.grain.holds

    def rejection_messages(self) -> list[str]:
        """Feeds the model's correction block — query results, not opinions.

        Proposing nothing is itself a failure worth reporting back. Without
        this, an empty proposal produces an empty correction, the retry loop
        sees nothing to say and gives up after one attempt — the table is
        written off as ungrainable on the strength of a single silent answer.
        """
        if not self.proposal.grain_candidates:
            return ["you proposed no grain candidates at all. Every table has a grain, even "
                    "if it is every column together, or a key that repeats and needs a "
                    "sequence column added. Propose at least two candidate key sets."]
        return [f"candidate {g.keys} rejected: {g.explain()}" for g in self.rejected_grains]


# --------------------------------------------------------------------------
# Assembling the model's input
# --------------------------------------------------------------------------


def _columns_block(profile: TableProfile) -> str:
    lines = []
    for col in profile.columns:
        bits = [f"{col.name:<32} {col.type:<14}"]
        bits.append(f"distinct={col.n_distinct:,}")
        bits.append(f"null={col.null_rate:.1%}")
        if col.is_unique:
            bits.append("UNIQUE")
        if col.min is not None:
            bits.append(f"range={col.min}..{col.max}")
        if col.top_k:
            top = ", ".join(f"{k}({v:,})" for k, v in list(col.top_k.items())[:5])
            bits.append(f"top={top}")
        lines.append("  " + "  ".join(bits))
    return "\n".join(lines)


def _neighbours_block(profile: TableProfile, catalog: Catalog) -> str:
    """Tables sharing a column name. Cardinality is deliberately withheld — it
    is proven afterwards, and telling the model the answer invites it to
    restate ours as its own finding."""
    mine = {c.name for c in profile.columns}
    lines = []
    for other in catalog.tables:
        if other.name == profile.name:
            continue
        shared = sorted(mine & {c.name for c in other.columns})
        if shared:
            lines.append(f"  {other.name:<38} shares {shared}")
    return "\n".join(lines) or "  (none)"


def _sample_block(conn: Any, table: str, columns: Iterable[str]) -> str:
    cols = list(columns)[:12]           # wide tables are unreadable in a prompt
    with conn.cursor() as cur:
        cur.execute(sql.SQL("SELECT {} FROM {} LIMIT %s").format(
            sql.SQL(", ").join(sql.Identifier(c) for c in cols),
            sql.Identifier(table)), (SAMPLE_ROWS,))
        rows = cur.fetchall()

    header = " | ".join(c[:18] for c in cols)
    body = "\n".join(" | ".join(_truncate(v) for v in row) for row in rows)
    return f"  {header}\n  " + body.replace("\n", "\n  ")


def _truncate(value: Any, width: int = 18) -> str:
    text = "" if value is None else str(value)
    return text[:width]


# --------------------------------------------------------------------------
# Proving
# --------------------------------------------------------------------------


def prove_proposal(conn: Any, profile: TableProfile, proposal: SemanticsProposal,
                   catalog: Catalog) -> DescribeResult:
    """Test everything testable. The model's opinion loses every disagreement."""
    result = DescribeResult(table=profile.name, profile=profile, proposal=proposal, grain=None)

    valid = {c.name for c in profile.columns}
    for candidate in proposal.grain_candidates[:MAX_GRAIN_CANDIDATES]:
        keys = [k for k in candidate if k in valid]
        if not keys or len(keys) != len(candidate):
            result.rejected_grains.append(GrainProof(
                keys=list(candidate), holds=False, total_rows=profile.row_count,
                duplicate_groups=0, null_key_rows=0))
            continue
        proof = prove_grain(conn, profile.name, keys, total_rows=profile.row_count)
        if proof.holds:
            result.grain = proof
            break
        result.rejected_grains.append(proof)

    result.columns = [_prove_column(col, proposal, result.grain) for col in profile.columns]
    result.joins = [j for j in catalog.joins
                    if profile.name in (j.left, j.right)]
    result.warnings = _warnings_for(profile, catalog, result)
    return result


def _prove_column(col: Any, proposal: SemanticsProposal,
                  grain: GrainProof | None) -> ProvenColumn:
    """Merge one column's profile with the model's proposal.

    Order of authority, highest first: a SQL proof, then the profiler's
    suspicion, then the model. A proof that contradicts the model does not
    negotiate — it overrides and says so, because the point of proving is that
    the answer stops depending on who is asked.
    """
    proposed = proposal.column(col.name)
    meaning = (proposed.meaning if proposed else "") or "GUESSED: no description proposed"
    role = proposed.role if proposed else "metadata"
    unit = proposed.unit if proposed else None
    additive = proposed.additive if proposed else None

    proven_never_sum = col.never_sum_reason()
    if proven_never_sum:
        return ProvenColumn(name=col.name, type=col.type, meaning=meaning, role=role,
                            unit=unit, additive=False, never_sum=True,
                            basis=proven_never_sum + " — overrides the proposal")

    # A numeric code — a postcode, a prefix. DERIVED rather than PROVEN, and
    # deliberately settled here instead of being sent to a reviewer: the answer
    # is never in doubt, and a question whose answer is never in doubt trains
    # reviewers to approve without reading. That habit is what makes the four
    # questions further down, which are genuinely hard, get approved too.
    code = col.code_reason()
    if code:
        return ProvenColumn(name=col.name, type=col.type, meaning=meaning, role=role,
                            unit=unit, additive=False, never_sum=True, basis=code)

    if grain and col.name in grain.keys:
        return ProvenColumn(name=col.name, type=col.type, meaning=meaning, role="key",
                            unit=None, additive=False, never_sum=False,
                            basis=f"PROVEN part of the grain ({grain.explain()})")

    if col.is_unique:
        return ProvenColumn(name=col.name, type=col.type, meaning=meaning, role=role,
                            unit=unit, additive=False, never_sum=False,
                            basis=f"PROVEN unique over {col.n_distinct:,} rows — an "
                                  f"identifier, not a measure")

    if not col.is_numeric:
        return ProvenColumn(name=col.name, type=col.type, meaning=meaning, role=role,
                            unit=unit, additive=False, never_sum=False,
                            basis=f"PROVEN non-numeric ({col.type}) — cannot be summed")

    suspicion = col.measure_suspicion()
    if suspicion and additive:
        return ProvenColumn(name=col.name, type=col.type, meaning=meaning, role=role,
                            unit=unit, additive=None, never_sum=False,
                            basis=f"{suspicion} The model proposed additive: true; that "
                                  f"conflict is why this needs a human.")
    if suspicion:
        return ProvenColumn(name=col.name, type=col.type, meaning=meaning, role=role,
                            unit=unit, additive=False, never_sum=False, basis=suspicion)

    # An unbounded, high-cardinality numeric with a real zero point, which the
    # model also read as additive. Two independent lines of evidence agreeing
    # is not proof, but it is more than a guess, and asking a human to confirm
    # that revenue can be summed spends the one thing review has least of.
    if additive and _looks_continuous(col):
        return ProvenColumn(
            name=col.name, type=col.type, meaning=meaning, role=role, unit=unit,
            additive=True, never_sum=False,
            basis=(f"DERIVED additive: {col.n_distinct:,} distinct values from "
                   f"{col.min}, continuous and unbounded above — an extensive "
                   f"quantity. The model read it the same way."))

    basis = ("GUESSED additive from the column's meaning — CONFIRM"
             if additive else "GUESSED from name and type — CONFIRM")
    return ProvenColumn(name=col.name, type=col.type, meaning=meaning, role=role,
                        unit=unit, additive=additive, never_sum=False, basis=basis)


def _looks_continuous(col: Any) -> bool:
    """Enough distinct values, and a real zero, to be a quantity rather than a
    label. The cardinality floor is what keeps a dimension code out: a column
    with 20 distinct integers is an ordinal whatever it is called.
    """
    if col.min is None:
        return False
    try:
        low = float(col.min)
    except (TypeError, ValueError):
        return False
    return col.n_distinct >= CONTINUOUS_MIN_DISTINCT and low >= 0


def _warnings_for(profile: TableProfile, catalog: Catalog,
                  result: DescribeResult) -> list[str]:
    """Warnings derived from proofs, not from prose someone had to think of.

    The fan-out warning is the one that matters. In the hand-written files it
    exists because a person happened to know; here it exists because column
    uniqueness was measured.
    """
    warnings = []
    for proof in catalog.fanout_pairs():
        if profile.name in (proof.left, proof.right):
            other = proof.right if proof.left == profile.name else proof.left
            warnings.append(
                f"NEVER join this table to {other} on {proof.key} alone. {proof.explain()}")

    if not result.grain_known:
        warnings.append(
            "GRAIN UNKNOWN: no proposed key set survived testing. Until a grain is "
            "declared and proven, any aggregate over this table is unverifiable and the "
            "planner must not use it.")

    high_null = [c.name for c in profile.columns if c.null_rate > 0.5]
    if high_null:
        warnings.append(
            f"PROVEN over half NULL: {high_null}. Filters and joins on these silently "
            f"drop most rows.")
    return warnings


# --------------------------------------------------------------------------
# The model call
# --------------------------------------------------------------------------



# --------------------------------------------------------------------------
# The probe tool — how the model asks, before it answers
# --------------------------------------------------------------------------


PROBE_SQL_TOOL = {
    "name": "probe_sql",
    "description": (
        "Run one read-only SELECT against the table you are documenting and read the "
        "result. Use it to TEST a candidate key before proposing it — "
        "`SELECT k, count(*) FROM t GROUP BY k HAVING count(*) > 1 LIMIT 5` returning "
        "no rows means k is unique. Results are capped, so aggregate rather than "
        "selecting raw rows."),
    "input_schema": {
        "type": "object",
        "properties": {
            "sql": {"type": "string", "description": "A single SELECT. No other statement."},
            "purpose": {"type": "string", "description": "What this establishes, one line."},
        },
        "required": ["sql", "purpose"],
    },
}


def probe_handler(conn: Any, table: str, record: list[dict[str, Any]]):
    """Build the `probe_sql` handler for one table.

    Closes over the connection and the table because the tool signature is
    fixed by the model's schema, and the allowlist must not be something the
    model can influence.
    """

    def probe_sql(sql: str = "", purpose: str = "", **extra: Any) -> dict[str, Any]:
        # `**extra` rather than a strict signature: the loop calls this as
        # `handler(**tool_input)`, so a model that invents one argument —
        # `{"sql":…, "purpose":…, "limit":5}` — would raise TypeError, and the
        # loop would report the whole table as failed. A rejected probe is
        # meant to come back as a correctable result; an unexpected argument is
        # the same kind of mistake and gets the same treatment.
        entry: dict[str, Any] = {"sql": sql, "purpose": purpose}
        record.append(entry)

        if not sql:
            entry["rejected"] = ["no sql provided"]
            return {"error": ["`sql` is required and was empty"]}
        if extra:
            return {"error": [f"unknown argument(s): {sorted(extra)}"],
                    "hint": "probe_sql takes exactly `sql` and `purpose`. "
                            "Put row limits in the SQL itself with LIMIT."}

        # Refused queries come back as a RESULT, not an exception. A rejected
        # probe is information the model should correct from — the same way a
        # crashed cell is in the analysis loop — and raising here would abandon
        # a table over one malformed query.
        problems = check_select(sql, allowed_tables={table})
        if problems:
            entry["rejected"] = problems
            return {"error": problems,
                    "hint": f"Only a single read-only SELECT against {table} is allowed."}

        try:
            with conn.cursor() as cur:
                cur.execute(sql)
                if cur.description is None:
                    entry["rejected"] = ["returned no result set"]
                    return {"error": ["that statement returned no result set"]}
                names = [d.name for d in cur.description]
                rows = cur.fetchmany(PROBE_MAX_ROWS)
        except Exception as exc:                              # noqa: BLE001
            # The database's own message is the useful part: "column x does not
            # exist" is a correctable mistake and should read as one.
            entry["rejected"] = [f"{type(exc).__name__}: {exc}"]
            # The connection is left unusable by a failed statement inside a
            # transaction; roll back so the next probe still works.
            try:
                conn.rollback()
            except Exception:            # noqa: BLE001, S110 — best effort; a
                pass                     # connection we cannot reset is already lost
            return {"error": [f"{type(exc).__name__}: {str(exc)[:300]}"]}

        rendered = [{name: _truncate(value, 40) for name, value in zip(names, row)}
                    for row in rows]
        out: dict[str, Any] = {
            "columns": names,
            "rows": rendered,
            "returned": len(rows),
            "truncated": len(rows) == PROBE_MAX_ROWS,
        }
        text = str(out)
        if len(text) > PROBE_MAX_CHARS:
            keep = max(1, len(rendered) // 2)
            out["rows"] = rendered[:keep]
            out["truncated"] = True
        entry["returned"] = len(rows)
        return out

    return probe_sql


def _probe_block(probes: list[dict[str, Any]]) -> str:
    """What the loop learned, as evidence for the proposal call.

    Only the queries that actually ran. A rejected probe taught the model
    something in the moment, but replaying it here would present a query that
    never executed as though it were a finding.
    """
    lines = []
    for probe in probes:
        if probe.get("rejected"):
            continue
        lines.append(f"  {probe.get('purpose') or 'probe'}")
        lines.append(f"    {probe['sql']}")
        lines.append(f"    -> {probe.get('returned', 0)} row(s)")
    return "\n".join(lines) or "  (no probes ran)"


def _table_context(conn: Any, profile: TableProfile, catalog: Catalog) -> dict[str, str]:
    """The blocks both the loop and the proposal call need, built once.

    `_sample_block` runs a query, so building this twice per table would double
    the sample read for no reason and — worse — could show the loop and the
    proposal two different samples of the same table.
    """
    from aid.overview import overview_for_prompt

    return {
        "table_name": profile.name,
        "row_count": f"{profile.row_count:,}",
        "columns": _columns_block(profile),
        "sample_rows": _sample_block(conn, profile.name, [c.name for c in profile.columns]),
        "neighbours": _neighbours_block(profile, catalog),
        # What the database is FOR. The columns say `payment_installments,
        # integer, 0..24`; only this says a customer chose that number. It is
        # the difference between the model guessing and the model knowing, on
        # exactly the fields that still need a human.
        "overview": overview_for_prompt(),
    }


def propose_semantics(conn: Any, profile: TableProfile, catalog: Catalog, llm: Any,
                      correction: list[str] | None = None,
                      probes: list[dict[str, Any]] | None = None,
                      context: dict[str, str] | None = None) -> SemanticsProposal:
    prompt = get_prompt("describe_table")
    user = prompt.render_user(
        **(context or _table_context(conn, profile, catalog)),
        findings=_probe_block(probes or []),
        errors=correction,
    )
    return llm.structured(system=prompt.system, user=user, schema=SemanticsProposal)


def run_probe_loop(conn: Any, profile: TableProfile, catalog: Catalog, llm: Any,
                   context: dict[str, str]) -> list[dict[str, Any]]:
    """Let the model interrogate the table before it commits to an answer.

    This is the only part of describing a table where the model gets new
    information rather than restating what it was handed. Everything it learns
    arrives as a query result, and none of it is believed — `prove_grain` still
    decides afterwards, over every row.

    The loop is bounded by the prompt's own `max_iterations`, which is baked
    into its system text, so the model is told the budget it is spending.

    A model client with no `loop` method — the scripted fixtures, a provider
    that cannot do tool calls — degrades to no probes rather than an error. The
    single-shot path is still a correct way to describe a table; it is just a
    blinder one.
    """
    if not hasattr(llm, "loop"):
        return []

    prompt = get_prompt("describe_table_probe")
    probes: list[dict[str, Any]] = []
    handler = probe_handler(conn, profile.name, probes)

    try:
        llm.loop(
            system=prompt.system,
            user=prompt.render_user(**context),
            tools=[PROBE_SQL_TOOL],
            handlers={"probe_sql": handler},
            max_iterations=prompt.max_iterations or 4,
        )
    except Exception as exc:                                  # noqa: BLE001
        # A failed exploration must not cost the table its description. What is
        # lost is the extra evidence, and the proposal call can still run
        # without it — so this is recorded and stepped over, not raised.
        probes.append({"sql": "", "purpose": "the probe loop failed",
                       "rejected": [f"{type(exc).__name__}: {str(exc)[:200]}"]})

    return probes


def describe_table(conn: Any, table: str, catalog: Catalog, llm: Any,
                   max_retries: int = 1, probe: bool = True) -> DescribeResult:
    """Explore, propose, prove, and retry once with the failures as evidence.

    Four stages, and only the third one decides anything:

    1. **Explore.** A bounded tool loop where the model runs its own read-only
       SELECTs against this table. This is where a grain needing three columns,
       or one that only holds under a filter, becomes findable — a sample of 20
       rows cannot show either.
    2. **Propose.** One structured call, with the probe results as evidence.
    3. **Prove.** `prove_grain`, over every row. The model's reasoning has no
       vote here; a candidate it argued itself into still fails if it fails.
    4. **Correct.** A rejected grain is genuinely informative — being told
       `[order_id]` has 9,803 duplicate groups is usually enough to reach
       `[order_id, order_item_id]`. Retrying without that evidence would just be
       rolling the dice, so a retry only happens when there is something
       concrete to feed back.

    `probe=False` skips stage 1 and gives back the original single-shot path,
    which is what the tests and any cost-sensitive caller want.
    """
    profile = catalog.table(table)
    if profile is None:
        raise KeyError(f"table {table!r} is not in the catalog; run `aid catalog build`")

    # An empty table cannot have a grain proven against it: `prove_grain`
    # returns holds=False at 0 rows, so every candidate fails and the loop would
    # spend its whole budget interrogating nothing. Say "empty" rather than
    # "unknown" — they are different problems with different fixes.
    if profile.row_count == 0:
        empty = DescribeResult(table=table, profile=profile,
                               proposal=SemanticsProposal(), grain=None)
        empty.columns = [_prove_column(col, empty.proposal, None) for col in profile.columns]
        empty.warnings = [
            (f"{table} has no rows, so no grain can be proven against it and no model "
             f"was called. Load the table, then describe it.")]
        return empty

    context = _table_context(conn, profile, catalog)
    probes = run_probe_loop(conn, profile, catalog, llm, context) if probe else []

    correction: list[str] | None = None
    result = None
    for _ in range(max_retries + 1):
        proposal = propose_semantics(conn, profile, catalog, llm, correction,
                                     probes=probes, context=context)
        result = prove_proposal(conn, profile, proposal, catalog)
        result.probes = probes
        if result.grain_known:
            return result
        correction = result.rejection_messages()
        if not correction:
            break
    return result                                            # type: ignore[return-value]


def describe_many(tables: list[str], catalog: Catalog, llm: Any, *,
                  workers: int = 4) -> Iterable[tuple[str, DescribeResult | None, Exception | None]]:
    """Describe several tables concurrently, yielding as each finishes.

    Almost the entire wall-clock cost is model calls waiting on the network, and
    the tables are independent — nothing about describing `olist_sellers`
    informs `olist_products`. Threads are the right tool for blocking I/O.

    Note what `workers` now means: each lane runs a probe LOOP, so `-j 8` is
    eight concurrent query sessions against the database rather than eight short
    batches of aggregates. Each holds its own connection with the 30s
    statement_timeout `harden_dsn` applies, so it is bounded — but it is a
    heavier load profile than this function had before probing existed.

    Each worker opens its OWN database connection. A psycopg connection is not
    safe to use concurrently from several threads, and sharing one here would
    produce interleaved protocol traffic that fails in ways nobody wants to
    debug at 4x concurrency.

    The model client IS shared, which is safe only because the underlying SDK
    client is thread-safe and the call itself mutates nothing on the instance.
    Attaching a ContextLogger breaks that: the logger tracks the current node
    ambiently, so concurrent calls would interleave their labels and produce a
    transcript that misattributes prompts. A logged client therefore runs
    serially rather than silently corrupting its own audit trail.

    Results are yielded in completion order rather than collected, so a slow
    table cannot hold up the report of a fast one; the caller prints from a
    single thread, which is also what keeps the output readable.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    from aid.db import PostgresConnector

    def work(table: str) -> DescribeResult:
        with PostgresConnector() as db:
            return describe_table(db.conn, table, catalog, llm)

    if getattr(llm, "log", None) is not None:
        workers = 1

    if len(tables) == 1 or workers == 1:      # no pool, no extra connection
        for table in tables:
            try:
                yield table, work(table), None
            except Exception as exc:          # noqa: BLE001 — reported, not swallowed
                yield table, None, exc
        return

    with ThreadPoolExecutor(max_workers=min(workers, len(tables))) as pool:
        pending = {pool.submit(work, table): table for table in tables}
        for future in as_completed(pending):
            table = pending[future]
            try:
                yield table, future.result(), None
            except Exception as exc:          # noqa: BLE001 — one bad table must not
                yield table, None, exc        # abandon the others' work


# --------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------


def render_semantics_yaml(result: DescribeResult) -> str:
    """Render the on-disk semantics format, annotated with how each line was
    arrived at. Matches what `load_semantics` expects, so a promoted draft is
    read by exactly the code that reads the hand-written files."""
    out: list[str] = []
    add = out.append

    add(f"# GENERATED DRAFT for {result.table} — not loadable until promoted.")
    add("#")
    add("#   PROVEN   a query ran against every row. Believe it.")
    add("#   SUSPECT  something looks wrong and nothing can prove it. Judge it.")
    add("#   GUESSED  a model read the column name. This is what review is for.")
    add("#")
    # Does not spell the marker out — `unresolved_todos` matches the literal
    # string, and a line describing the convention would flag itself forever.
    add(f"# Resolve every review marker before `aid semantics promote {result.table}`.")
    add("")

    add(f"table: {scalar(result.table)}")
    if result.proposal.description:
        add(f"description: {scalar(result.proposal.description)}   # GUESSED")

    if result.grain_known:
        add(f"grain: {scalar(result.proposal.grain_statement or 'one row = one record')}")
        add("# GUESSED[grain]: wording only — the keys below are proven")
        add(f"grain_keys: {scalar(result.grain.keys)}")
        add(f"# ^ {result.grain.explain()}")
    else:
        add(f"# {TODO_MARKER}[grain_keys]: NO PROPOSED GRAIN SURVIVED TESTING.")
        for rejected in result.rejected_grains:
            add(f"#   {rejected.keys} -> {rejected.explain()}")
        add("# Declare the real key set here. Until then this table stays unqueryable,")
        add("# which is correct: an unknown grain makes every aggregate unverifiable.")
        add("grain: UNKNOWN")
        add("grain_keys: []")
    add("")

    add("columns:")
    for col in result.columns:
        # Quoted via the YAML library, never interpolated bare. PyYAML is
        # YAML 1.1, where the bare keys `no`, `on`, `off`, `yes`, `y`, `n`
        # parse as booleans — so a column literally named `no` would become the
        # key False, and the semantics for it would be unfindable by name.
        # Olist has no such column; a warehouse with a `NO` (Norway) column does.
        add(f"  {scalar(col.name)}:")
        add(f"    type: {scalar(col.type)}")
        if col.unit:
            add(f"    unit: {scalar(col.unit)}")
            add(f"    # GUESSED[columns.{col.name}.unit]: unknowable from the data itself")
        if col.additive is not None:
            add(f"    additive: {scalar(col.additive)}")
            # Only an unproven additivity call needs a reviewer's eye; a proven
            # one is a fact and flagging it would bury the ones that matter.
            if col.basis.startswith("GUESSED"):
                add(f"    # GUESSED[columns.{col.name}.additive]: {col.basis[8:].strip()}")
        else:
            add(f"    # {TODO_MARKER}[columns.{col.name}.additive]: "
                f"cannot be proven either way — {col.basis}")
        add(f"    role: {scalar(col.role)}")
        add(f"    meaning: {scalar(col.meaning)}")
        # The basis is only worth its own line when no marker above already
        # carries it — otherwise the same sentence appears twice and a reviewer
        # reads the column as having two separate concerns.
        if not col.basis.startswith("GUESSED") and col.additive is not None:
            add(f"    # {col.basis}")
    add("")

    never_sum = [c.name for c in result.columns if c.never_sum]
    add(f"never_sum: {scalar(never_sum)}")
    if never_sum:
        add("# ^ ratio-shaped, rate-shaped, a coordinate, or a numeric code. Summing")
        add("#   these produces a number with no meaning. See each column's basis above.")
    add("")

    time_column = result.proposal.time_column
    temporal = [c.name for c in result.profile.columns if c.is_temporal]
    if time_column and time_column in {c.name for c in result.profile.columns}:
        add(f"time_column: {scalar(time_column)}   # GUESSED from {temporal or 'no temporal columns'}")
    else:
        add(f"time_column: null   # PROVEN temporal columns available: {temporal or 'none'}")
    add("")

    # Relationships are NOT a field here. A join is a fact about a pair of
    # tables, and giving every table its own copy is what produced two
    # descriptions of the same edge in opposite vocabularies. They belong in
    # aid/data/joins.yaml, one entry per pair. The proofs are still printed —
    # as a review instruction, not as loadable data, so this file cannot become
    # a second source of truth for them.
    add("# RELATIONSHIPS — record these in aid/data/joins.yaml, not here.")
    if result.joins:
        for proof in result.joins:
            other = proof.right if proof.left == result.table else proof.left
            add(f"#   {other}: {' '.join(proof.explain().split())}")
    else:
        add("#   (none proven against this table)")
    add("")

    add("warnings:")
    if result.warnings:
        for warning in result.warnings:
            add(f"  - {scalar(warning)}")
    else:
        add("  []")
    add("")

    # What the model asked the database before it answered.
    #
    # A reviewer's job is to judge the GUESSED lines, and that judgement is
    # different when a claim rests on a query they can re-run than when it rests
    # on a 20-row sample. Without this the loop's reasoning is invisible and the
    # draft reads as though it were still one confident guess.
    if result.probes:
        add("# --- what was asked before answering ------------------------------------")
        for probe in result.probes:
            add(f"#   {probe.get('purpose') or 'probe'}")
            for line in str(probe.get("sql", "")).splitlines():
                if line.strip():
                    add(f"#     {line.strip()}")
            if probe.get("rejected"):
                add(f"#     REFUSED: {'; '.join(str(r) for r in probe['rejected'])[:160]}")
            else:
                add(f"#     -> {probe.get('returned', 0)} row(s)")
        add("")

    return "\n".join(out)


# --------------------------------------------------------------------------
# Draft / promote
# --------------------------------------------------------------------------


def semantics_draft_path(table: str) -> Path:
    return draft_path(table, SEMANTICS_DIR)


class RenderError(RuntimeError):
    """Rendering produced YAML that does not round-trip. Never written."""


def write_semantics_draft(result: DescribeResult) -> Path:
    """Render, prove the render, then write.

    Rendering is template-based because `yaml.dump` cannot emit the comments
    that carry the PROVEN/GUESSED labels, and the labels are the entire review
    surface. The cost of that choice is that quoting becomes our problem, so the
    text is parsed back and checked against what it was built from before it
    touches the disk. A file that half-parses is worse than no file: the parts
    that survive look authoritative.
    """
    import yaml

    text = render_semantics_yaml(result)
    try:
        loaded = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise RenderError(f"rendered semantics for {result.table} do not parse: {exc}") from exc

    if not isinstance(loaded, dict):
        raise RenderError(f"rendered semantics for {result.table} is not a mapping")

    expected = {c.name for c in result.profile.columns}
    rendered = set(loaded.get("columns") or {})
    if rendered != expected:
        raise RenderError(
            f"rendered semantics for {result.table} lost or invented columns: "
            f"missing={sorted(expected - rendered)} extra={sorted(rendered - expected)}")

    if result.grain_known and list(loaded.get("grain_keys") or []) != list(result.grain.keys):
        raise RenderError(
            f"rendered grain_keys {loaded.get('grain_keys')} do not match the proven "
            f"{result.grain.keys}")

    SEMANTICS_DIR.mkdir(parents=True, exist_ok=True)
    path = semantics_draft_path(result.table)
    path.write_text(text, encoding="utf-8")
    return path


def semantics_promotion(table: str, conn: Any, catalog: Catalog) -> Promotion:
    """Promotion gated by re-proving the grain against live data.

    Re-proving rather than trusting the comment is the point. A reviewer edits
    the draft — that is what review is — and an edited grain that was never
    tested is exactly the failure this whole module exists to prevent.
    """

    def revalidate(text: str) -> LintReport:
        import yaml

        report = LintReport(watch_id=table)
        try:
            loaded = yaml.safe_load(text) or {}
        except yaml.YAMLError as exc:
            report.diagnostics.append(Diagnostic("parse", "error", f"invalid YAML: {exc}"))
            return report

        keys = loaded.get("grain_keys") or []
        if not keys:
            report.diagnostics.append(Diagnostic(
                "grain", "error",
                "grain_keys is empty; a table with no declared grain must not be queryable"))
            return report

        profile = catalog.table(table)
        proof = prove_grain(conn, table, keys,
                            total_rows=profile.row_count if profile else None)
        if not proof.holds:
            report.diagnostics.append(Diagnostic(
                "grain", "error",
                f"declared grain {keys} does not hold against live data: {proof.explain()}"))

        declared = loaded.get("columns") or {}
        if profile:
            actual = {c.name for c in profile.columns}
            unknown = sorted(set(declared) - actual)
            if unknown:
                report.diagnostics.append(Diagnostic(
                    "columns", "error",
                    f"semantics describe column(s) {unknown} that the table does not have"))
            missing = sorted(actual - set(declared))
            if missing:
                report.diagnostics.append(Diagnostic(
                    "columns", "warning",
                    f"column(s) {missing} are undocumented; the planner sees them with no meaning"))
        return report

    return Promotion(
        draft=semantics_draft_path(table),
        target=promoted_path(table, SEMANTICS_DIR),
        revalidate=revalidate,
    )
