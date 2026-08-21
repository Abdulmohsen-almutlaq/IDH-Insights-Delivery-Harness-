# CLAUDE.md

Guidance for AI assistants working in this repository.

## What this is

An autonomous data-analyst harness. It runs on a schedule, writes analysis code
against a company database, and produces decision-ready briefs.

**The load-bearing constraint: the model never computes the numbers.** It writes
Python; a sandbox executes that Python against a pinned, sha256-hashed Parquet
extract; results come back as observations. Every figure in a brief traces to a
script that ran. Read `idea.md` for the full design rationale, `README.md` for
setup, `CONNECTING.md` for pointing at a non-demo database.

## Invariants — do not break these

1. **The model does not produce figures.** Anything numeric in a brief must be
   citable as `script:NNN` (a script this run executed) or
   `manifest:<view>:<stat>` (a statistic the harness attested). `contracts.py`
   validates evidence ids; there is no third form.
2. **Read-only is a database-role property**, enforced by the `aid_reader` grant
   in `docker/init/01_roles.sql` — not by the prompt, and not only by the SQL
   gate. The gate and prompt are defence in depth on top of it.
3. **Deterministic nodes are edges, not instructions.** Six of the fourteen graph
   nodes are plain code. A model cannot route around them because they are wired
   in `aid/graph/build.py`. Never add a path that lets an agent decide whether
   its own check runs.
4. **Gates have exactly three exits — ok / retry / abort.** There is no fourth
   exit that continues past a failure. Retry budgets are per-gate
   (`MAX_RETRIES` in `aid/graph/state.py`).
5. **A skip is not a gate.** `after_eda_univariate` / `after_eda_behavioral` decide
   whether a stage is *worth running*. The safe defaults are opposite: a gate
   that cannot decide **aborts**; a skip that cannot decide **runs the stage**.
   `eda_temporal` and `eda_behavioral` evaluate their own precondition *inside*
   the node instead, so a stage deep in the pipeline is never gated on an
   earlier, unrelated stage's precondition.
6. **Nothing this tool sends may name one dataset.** See below.

## Dataset-agnostic rule (enforced by test)

This ships to any database. Olist is the demo dataset, not the product.

| Where | Rule |
|---|---|
| `aid/prompts/prompts/*.json` | No table names or one-dataset dimensions. Ever. |
| `aid/skills/**/SKILL.md` | Same — the model reads these as context about *its* database. |
| Per-database artifact paths | Must route through `aid/workspace.py`. No fixed path inside `aid/`. |
| Python comments in `aid/` | Real cases *are* allowed — they explain why a rule exists and are not sent anywhere. |

`tests/test_dataset_agnostic.py` enforces this over the `aid/` package.
Root-level files (`README.md`, this file) are outside its scope and may name
Olist.

Corollary: `catalog/`, `aid/data/semantics/*.yaml` and `aid/data/overview.yaml`
are **gitignored generated output** describing one customer's schema. Do not
commit them.

## Layout

```
aid/
  contracts.py        typed shapes crossing node boundaries (pydantic)
  ports.py            DbConnector / Sandbox / LlmClient seams + Deps
  workspace.py        THE definition of where this install's data lives
  llm.py              provider-agnostic client factory
  prompts/prompts/*.json  every agent prompt, one file each, versioned as data
  prompts/_shared.json     fragments shared across prompts (sandbox contract, result marker)
  skills/eda/*/SKILL.md progressive-EDA stage instructions + frontmatter
  graph/
    build.py          the wiring, and the pipeline diagram in its docstring
    routing.py        conditional edges: gates and skips
    state.py          RunState, retry budgets
    nodes/            extract / semantics / analysis / report
  db/postgres.py      the only module that touches the warehouse
  sandbox/            docker.py (local) | remote.py (HTTP) | server.py (executor)
  api.py              FastAPI app behind the web UI
  cli.py              typer CLI, entrypoint `aid`
  authoring/          watch drafting, probes, thresholds, review loop
watches/              one YAML per monitored question
runs/<id>/            extract.parquet, scripts/NNN.py, artifacts/, run.json, brief.md
web/                  React 19 + Vite + Tailwind 4 SPA
docker/init/          role and schema bootstrap
tests/                pytest, mirrors module names
```

## Architecture

Pipeline (`aid/graph/build.py` — its docstring is the authoritative diagram):

```
plan_extract AGENT -> validate_sql GATE -> materialize CODE  [airgap boundary]
-> introspect CODE -> derive_semantics AGENT -> assert_semantics GATE
-> profile CODE -> eda_univariate -> eda_relational [skippable] -> eda_temporal
-> eda_behavioral [skippable] -> eda_judge [skippable] -> brief CODE
```

After `materialize`, nothing downstream touches the database. The sandbox sees
only `extract.parquet`.

**Seams.** `aid/ports.py` defines three Protocols — `DbConnector`, `Sandbox`,
`LlmClient` — bundled into `Deps` and injected at
`config["configurable"]["deps"]`. Nodes take dependencies; they never import a
concrete client. This is why gates are testable without a database, Docker, or
an API key.

**Contracts.** Anything a model produces is parsed into a `contracts.py` model
at the node that produced it, so a malformed response fails there rather than
three steps downstream.

**Adding an EDA stage** = add `aid/skills/eda/<name>/SKILL.md` with frontmatter
(`name`, `stage`, `requires`, `max_iterations`). The skip condition is read from
that frontmatter, so you register the node once — you do not also encode the
precondition in `build.py`.

**Workspaces.** With no profile, paths are `runs/ watches/ catalog/
aid/data/semantics/`. With `AID_PROFILE=acme` they move to
`workspaces/acme/{runs,watches,catalog,semantics}/`. A profile **separates
data, not permissions** — anything that can read one workspace can read the
next. Do not describe it as isolation; auth does not exist yet.

## Commands

```bash
pip install -e ".[dev]"           # dev install
python -m pytest tests/ -q        # slow — see "Verifying a change" below
docker compose up -d              # postgres 16 on localhost:55432
python scripts/seed_olist.py --skip-geolocation   # or: aid db seed
```

CLI (`aid`, or `python -m aid`):

| Command | Does |
|---|---|
| `aid check` | is everything wired up |
| `aid watches` / `aid run <watch>` | list / execute a monitored question |
| `aid runs` / `aid show` / `aid log` / `aid script` | inspect run artifacts |
| `aid db seed\|tables\|shell\|scratch` | seed the demo data, inspect, psql shell |
| `aid catalog build\|overview\|show\|grep\|describe` | schema profiling |
| `aid semantics drafts\|check\|promote\|promote-ready` | table semantics review |
| `aid watch lint\|new\|promote\|drafts` | watch authoring |
| `aid secrets init\|add\|list\|check\|rotate\|remove` | encrypted connection profiles |
| `aid workspaces` | what exists per profile |
| `aid purge` | apply the extract retention sweep |
| `aid up` / `aid down` / `aid build` / `aid links` | compose wrappers, printable URLs |

Web UI (`web/`): `npm run dev`, `npm run build` (tsc -b + vite), `npm run lint`
(oxlint). API: `uvicorn aid.api:app --host 127.0.0.1`.

## Verifying a change

- **Tests are the gate.** Measured baseline: 371 passed / 50 skipped in ~4m20s
  **with `tests/test_sandbox.py` and `tests/test_local_sandbox.py` excluded**
  (they need Docker and dominate the runtime). The full suite is slower than
  that — raise your command timeout well past two minutes. Exclude the two
  sandbox files while iterating; run them before declaring done on anything
  under `aid/sandbox/`.
- Touching prompts or skills -> `tests/test_prompts.py`,
  `tests/test_dataset_agnostic.py`, `tests/test_eda_stages.py`.
- Touching gates or routing -> `tests/test_gates.py`,
  `tests/test_semantics_proofs.py`, `tests/test_contract_and_verification.py`.
- **Lint is informational, not a gate.** `pyproject.toml` sets only
  `line-length = 100`. `ruff check` currently reports ~150 pre-existing findings
  across `aid/` and `tests/`; do not assume new output was caused by your change
  without comparing against that baseline, and do not run a repo-wide `--fix`.

## Conventions

- **Comments carry the *why*, densely.** Module docstrings here explain the
  failure the module exists to prevent, often with the real incident that
  motivated it. Match that. Do not strip it, and do not replace it with
  restatements of what the code does.
- Prompts are **data**, not string literals — edit `aid/prompts/prompts/<name>.json`
  and the `SKILL.md` files, never inline prompt text in a node.
- Never define a path constant locally; use `aid/workspace.py`. Six modules once
  did, they drifted, and a feature silently stopped working.
- Underscore-prefixed files (`watches/_draft_*.yaml`,
  `aid/data/semantics/_draft_*.yaml`) are **invisible to the runner** — a draft
  cannot execute until a human renames it.
- Python 3.11+, `from __future__ import annotations` at the top of every module.

## Gotchas

- Postgres host port is **55432**, not 5432 — Windows/Hyper-V reserves
  5355–5454.
- **FastAPI and uvicorn are not declared in `pyproject.toml`.** They are
  installed only by `docker/api/Dockerfile`, and `tests/test_setup_api.py` uses
  `pytest.importorskip("fastapi")`. A plain `pip install -e ".[dev]"` cannot run
  the API, and the API tests silently skip.
- `AID_ENABLE_AUTHORING` is **off by default and deliberately so**: the API has
  no authentication, so an enabled server lets anything reaching localhost spend
  model credits.
- `runs/<id>/extract.parquet` is company data and expires after
  `AID_EXTRACT_TTL_DAYS` (default 7). The manifest, scripts and brief survive, so
  a purged run stays auditable but not byte-replayable. `Deps.extract_path()`
  distinguishes purged from broken — keep that tombstone behaviour.
- Extracts are deliberately **not** application-encrypted: the sandbox mounts
  them, so the key would have to travel into the least-trusted component. Use
  volume encryption instead.
- Never commit `.env`, `profiles.json`, `llm.json`, `*.parquet`, or `data/raw/`.
