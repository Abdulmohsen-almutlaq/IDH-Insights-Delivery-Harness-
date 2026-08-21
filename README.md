# IDH — Insight Delivery Harness

An AI data analyst that runs on a schedule, writes its own analysis code against
your database, and sends back a short brief a human can act on.

**The one rule that makes it trustworthy: the model never computes a number.**
It writes Python. A locked-down sandbox runs that Python against a frozen copy
of your data. The numbers come back to the model as results it has to accept.
So every figure in a brief points to a script that actually ran, and you can
open that script.

- [idea.md](idea.md) — the full design and why each decision was made
- [CONNECTING.md](CONNECTING.md) — point it at your own database
- [CLAUDE.md](CLAUDE.md) — rules for anyone (human or AI) changing this repo
- [docs/audit-semantic-loop.md](docs/audit-semantic-loop.md) — a worked audit of one loop

---

## Idea

Companies don't lack data. They lack somebody who looks at it every week and
says "this changed, and it matters."

Analysts are busy. Dashboards go unopened. So the question sits unanswered until
someone remembers to ask it.

IDH turns a question into a **watch** — a small file that says what to look at,
how often, and how big a change has to be before it's worth telling anyone. Then
it looks, on that schedule, forever.

What it does **not** do: act on your business. It writes a brief. A human
decides.

The hard part isn't asking a model to analyse data — that works, and is often
wrong. A model that joins two tables at the wrong grain will double your revenue
number, exit successfully, and report it with confidence. Nothing errors. The
whole system is built to make that specific failure impossible.

---

## Features

| Feature | What it means |
|---|---|
| **Scheduled watches** | One small YAML file per question. Cron-style schedule. It runs itself. |
| **The model writes code, never answers** | Analysis happens in a sandbox with no network. The model sees only what the code printed. |
| **Every number is traceable** | Each figure carries an id: `script:007` (a script this run ran) or `manifest:orders:row_count` (a statistic the harness measured). There is no third kind. Anything else is rejected. |
| **Read-only by the database, not by the prompt** | The agent logs in as a role that physically cannot write. Asking it nicely is not the protection. |
| **A semantics layer** | Per table: what one row means, what the units are, which joins are safe, which columns must never be summed. This is what stops silent double-counting. |
| **Checks the model can't skip** | Six steps in the pipeline are plain code wired into the graph. The model has no way to route around its own checks. |
| **Noise control** | Each watch declares how big a change must be to report, and how long the same finding stays quiet. Without this, a daily scan gets muted in two weeks. |
| **Reproducible runs** | The data is frozen to a Parquet file and hashed. Scripts, output, and the brief are all kept on disk. |
| **Watch authoring** | Type a question in plain English; it drafts the watch for you, measures the real data, and picks sensible thresholds. |
| **Web UI** | React app for browsing runs, reviewing drafts, and checking setup. |

---

## Technology

| Layer | Choice |
|---|---|
| Language | Python 3.11+ |
| Pipeline | LangGraph — a fixed graph of 13 steps plus an abort step |
| Models | Claude, OpenAI, DeepSeek, or any local OpenAI-compatible server (ollama, vllm, lmstudio) |
| Database | PostgreSQL 16 (other warehouses are a new adapter, not a redesign) |
| Frozen data | Parquet, sha256-hashed |
| Sandbox | Docker — no network, read-only filesystem, non-root, memory/CPU/time caps |
| Typing | Pydantic contracts at every step boundary |
| API | FastAPI |
| Web | React 19, Vite, Tailwind 4 |
| CLI | Typer — the `aid` command |
| Tests | pytest — 371 passing, 50 skipped |

### The pipeline

Thirteen steps run in order. Seven use the model; six are plain code. The code
steps are edges in the graph, so they always run.

| # | Step | Kind | Does |
|---|---|---|---|
| 1 | `plan_extract` | model | Writes the SELECT that pulls the data |
| 2 | `validate_sql` | **code gate** | Rejects anything that isn't a safe read |
| 3 | `materialize` | **code** | Runs it, saves Parquet, hashes it. **After this, nothing touches the database.** |
| 4 | `introspect` | **code** | Reads the real columns and types |
| 5 | `derive_semantics` | model | States the grain, measures, units, never-sum columns |
| 6 | `assert_semantics` | **code gate** | Proves that claim against the real rows |
| 7 | `profile` | **code** | Measures row counts, null rates, uniqueness |
| 8 | `eda_univariate` | model | Each variable on its own |
| 9 | `eda_relational` | model | How variables move together *(skipped if fewer than two numeric columns)* |
| 10 | `eda_temporal` | model | Trend and segments — the step that answers the question |
| 11 | `eda_behavioral` | model | How one entity behaves across its own repeated rows — a second, independent answer |
| 12 | `eda_judge` | model | Reviews the findings and throws out the weak ones |
| 13 | `brief` | **code** | Applies the threshold, writes the brief |

Step 3 is the important boundary. Once the data is frozen, the model is working
against a file, not your warehouse.

---

## Loops, explained

There are four. They are easy to confuse, so here they are side by side.

| Loop | What repeats | What stops it |
|---|---|---|
| **1. Schedule** | The whole pipeline, once per watch | The cron line in the watch file |
| **2. Gate retry** | One step, when its check fails | A retry budget |
| **3. EDA** | Write code → read the result → write more code | A per-stage iteration cap |
| **4. Authoring** | Drafting a new watch | A human renaming the file |

### 1. The schedule loop

Each watch file carries a cron line:

```yaml
id: seller_state_revenue_weekly
schedule: 0 8 * * MON
question: Is revenue by seller state trending, week over week?
```

Every Monday at 08:00 that watch runs the full pipeline. Most runs should find
nothing, and saying "nothing notable" is a valid result.

### 2. The gate-retry loop

A gate has exactly three exits — **ok**, **retry**, **abort**. There is no
fourth exit that carries on past a failure.

On `retry` it sends the step back to the model with the specific reason it
failed. On `abort` the run stops and says why.

| Gate | Retries | Then |
|---|---|---|
| `validate_sql` | 2 | abort |
| `assert_semantics` | 2 | abort |

### 3. The EDA loop

This is the loop that does the analysis. Inside each EDA step:

1. The model writes a small Python script.
2. The sandbox runs it against the frozen extract.
3. The printed output comes back as an observation.
4. The model reads it and decides what to write next.

Each stage has its own cap, set in its own `SKILL.md` file:

| Stage | Max iterations |
|---|---|
| univariate | 5 |
| relational | 6 |
| temporal | 15 |
| behavioral | 8 |
| adjudication | no code — review only |

Temporal gets the most, because it is the stage that has to actually answer the
question.

A note on skipping: a **gate** that can't decide **aborts**. A **skip** that
can't decide **runs the stage anyway**. They point in opposite directions on
purpose — the safe answer to "should I check this?" is yes, and the safe answer
to "is this stage worth running?" is also yes.

### 4. The authoring loop

Turning a plain-English question into a working watch:

1. **propose** — the model drafts a watch from your question plus the semantics
2. **lint** — rules check it; failures go back to step 1
3. **probe** — real SQL measures the real distribution *(no model involved)*
4. **ground thresholds** — the model picks thresholds against that measurement, not against a guess
5. **verify** — a gate checks the thresholds sit inside what was actually measured
6. **render** — writes `watches/_draft_<id>.yaml`

The draft file starts with an underscore. The runner and the CLI both ignore
underscore-prefixed files, so a draft **cannot run**. Making it real means a
human renames it. Review is a rename, not a convention someone can forget.

This loop never runs the watch it wrote.

---

## Results

**Honest status: this checkout has no recorded run yet.** `runs/` holds only a
preflight directory, and there are no briefs on disk, so there are no example
findings to show here. Run one watch and this section fills itself in.

What exists and is verifiable today:

| | |
|---|---|
| Authored watches | 8, in `watches/` |
| Pipeline steps | 13 plus abort — 6 of them deterministic code |
| EDA stages | 5 |
| Tests | 371 passed, 50 skipped (~4m20s, excluding the two Docker sandbox files) |
| Demo dataset | Olist Brazilian e-commerce, ~100k orders |

### What one run leaves behind

```
runs/<run-id>/
  extract.parquet     the frozen data, hashed (deleted after the retention window)
  scripts/001.py      every script the model wrote, with its output and exit code
  scripts/002.py
  artifacts/          charts and files those scripts produced
  run.json            the manifest — hashes, timings, gate decisions
  brief.md            the thing a human reads
```

`extract.parquet` expires (7 days by default). Everything else stays, so an old
run is still auditable — you can open the script behind any figure. What you
lose is the ability to re-run it byte-for-byte.

### Why the demo dataset was chosen

Olist has two independent fan-outs: one order has many items, and separately,
many payments. Join items to payments on `order_id` and both money columns
silently inflate. No error. Exit code 0. That is exactly the failure this
system exists to catch — the semantics step declares the grain, and the gate
proves it against the real rows before any analysis is built on top of it.

---

## Business use cases

The pattern is always the same: **a recurring question nobody has time to keep
asking.**

| Team | Watch | Why a scheduled check beats a dashboard |
|---|---|---|
| **Revenue / Finance** | Weekly revenue by region or product line | Catches a segment falling off before it shows up in the monthly close |
| **Operations** | Late delivery rate by area | A dashboard shows the number; the watch tells you it moved, and by how much |
| **Marketing** | Cost per acquisition by channel | Channel decay is gradual and easy to miss until the quarter is gone |
| **Product** | Feature usage after a release | Answers "did it land?" without an analyst pulling numbers every week |
| **Support** | Ticket volume by cause | Separates a real spike from normal weekly noise |
| **Supplier / Vendor** | Freight or unit cost by supplier | Small increases hide inside averages |

Where it fits:

| Good fit | Bad fit |
|---|---|
| A question you would ask on a repeat schedule | A one-off ad-hoc exploration |
| You want the reasoning, not just a number | You need a live dashboard |
| Someone must be able to check the maths later | Speed matters more than being auditable |
| The answer is a brief a human acts on | You want the system to act by itself |

---

## Environment

Copy the template and edit it:

```bash
cp .env.example .env
```

`.env.example` is fully commented — every variable explains what it does and
what happens if you leave it blank. Below is the map.

### Model

| Variable | Meaning |
|---|---|
| `AID_LLM_PROVIDER` | `anthropic`, `openai`, `deepseek`, or `local` |
| `AID_LLM_MODEL` | Blank takes the provider's default |
| `AID_LLM_API_KEY` | Not needed for `local` |
| `AID_LLM_BASE_URL` | Blank uses the provider default. For `local`, your ollama or vllm URL |
| `AID_LLM_MAX_TOKENS` | Output cap per request. A cap, not a reservation — you pay for what is generated |
| `AID_LLM_THINKING` | Reasoning mode on or off, where the provider supports it |

One provider at a time.

### Database

| Variable | Meaning |
|---|---|
| `AID_DB_DSN` | Where the agent connects. Should be a read-only role |
| `AID_ADMIN_DSN` | Used only by the seed script, which needs write access |
| `AID_DB_SCHEMA` | Which schema to analyse. Defaults to `public` — right for the demo, wrong for most warehouses |
| `AID_DB_SSLMODE` | Automatically required for any non-local host |
| `AID_DB_STATEMENT_TIMEOUT` | Caps how long a profiling query can run on someone else's server |
| `AID_DB_READONLY` | Set this if your role cannot create views. The run inlines its SELECT instead |
| `POSTGRES_*` | Only for the bundled Docker Postgres |

The local Postgres listens on **55432**, not 5432 — Windows and Hyper-V reserve
the 5355–5454 range.

### Credentials and workspaces

`AID_DB_DSN` holds a password in plain text — in the file, and in the shell
history of whoever exported it. For anything past the local demo, store
connections as encrypted profiles instead:

```bash
aid secrets init              # make a key (goes to the OS keyring)
aid secrets add acme-prod     # prompts for the DSN, input hidden
aid secrets check acme-prod   # decrypt and connect, without running anything
```

| Variable | Meaning |
|---|---|
| `AID_SECRET_KEY` | The encryption key. Never store it next to `profiles.json` |
| `AID_PROFILE` | Which connection a run uses |
| `AID_WORKSPACE_ROOT` | Put per-customer data on a mounted volume |

Setting a profile also moves that customer's runs, watches, semantics and
catalog into `workspaces/<profile>/`. This **separates** data — it does not
isolate it. Anything that can read one workspace can read the next. Real
isolation needs authentication, which does not exist yet.

### Where code runs

| Variable | Meaning |
|---|---|
| *(unset)* | Model-written code runs in a local Docker container |
| `AID_SANDBOX_URL` | Run it on a remote executor over HTTP instead |
| `AID_SANDBOX_TOKEN` | Sent as a bearer token. Set it — the executor can start containers |
| `AID_SANDBOX_CA` | For a private certificate authority |

The isolation rules are identical either way: no network, read-only root,
non-root user, memory/CPU/process caps, wall clock. The audit trail is always
written on your host, so a run stays checkable even if the executor is later
torn down.

### Retention and the web UI

| Variable | Meaning |
|---|---|
| `AID_EXTRACT_TTL_DAYS` | Days before `extract.parquet` is deleted. Default 7. `0` keeps it forever |
| `AID_ENABLE_AUTHORING` | Lets the web UI draft watches. **Off by default** |

`AID_ENABLE_AUTHORING` is off on purpose: the API has no authentication, so
turning it on lets anything that can reach localhost spend your model credits.
Even when on, it can only write `watches/_draft_*.yaml` — files the runner
ignores.

Extracts are deliberately **not** encrypted by the application. The sandbox has
to mount the file to run code against it, so the key would have to travel into
the least-trusted part of the system. Use disk encryption (LUKS, EBS,
BitLocker) plus a short retention window instead.

Never commit `.env`, `profiles.json`, `llm.json`, `*.parquet`, or `data/raw/`.

---

## How to connect

### Try it on the demo data

**1. Install**

```bash
pip install -e ".[dev]"
```

**2. Start the database**

```bash
docker compose up -d
```

This creates two roles. The agent always uses the second one.

| Role | Can | Cannot |
|---|---|---|
| `aid_admin` | Everything, for seeding | — |
| `aid_reader` | `SELECT`, and `CREATE` in a scratch schema only | Insert, update, delete, drop, or create anything real |

**3. Load the demo data**

Kaggle has no anonymous download, so either save your token to
`~/.kaggle/kaggle.json`, or download
[the Olist dataset](https://www.kaggle.com/datasets/olistbr/brazilian-ecommerce)
manually to `data/raw/brazilian-ecommerce.zip`. Then:

```bash
python scripts/seed_olist.py --skip-geolocation
```

**4. Configure the model**

```bash
cp .env.example .env      # then edit
```

**5. Check and run**

```bash
aid check                 # is everything wired up
aid watches               # what questions exist
aid run seller_state_revenue_weekly
aid show                  # read the brief
```

### Connect your own database

Full walkthrough in **[CONNECTING.md](CONNECTING.md)**. The short version:

| Step | Command |
|---|---|
| 1. Make a read-only role | SQL in `CONNECTING.md` |
| 2. Store the connection | `aid secrets add mycompany` |
| 3. Learn your tables | `aid catalog build`, then `aid catalog overview` |
| 4. Review the semantics | `aid semantics drafts`, then `aid semantics promote <table>` |
| 5. Ask a question | `aid watch new "Is revenue by region trending?"` |
| 6. Promote the draft | `aid watch promote <id>` — a human rename |
| 7. Run it | `aid run <id>` |

Steps 4 and 6 are human review points, and are meant to be. The semantics file
is what stops confidently wrong numbers, and a draft watch cannot execute until
a person renames it.

### Command reference

| Command | Does |
|---|---|
| `aid check` | Is everything wired up |
| `aid watches` / `aid run <id>` | List / execute a monitored question |
| `aid runs` / `aid show` / `aid log` / `aid script` | Inspect what a run produced |
| `aid catalog build\|overview\|show\|grep` | Profile the schema |
| `aid semantics drafts\|check\|promote` | Review table meanings |
| `aid watch lint\|new\|promote\|drafts` | Author watches |
| `aid secrets init\|add\|list\|check\|rotate` | Encrypted connections |
| `aid db seed\|tables\|shell` | Demo data and inspection |
| `aid workspaces` | What exists per profile |
| `aid purge` | Delete expired extracts |
| `aid up` / `aid down` / `aid build` / `aid links` | Docker wrappers, printable URLs |

### Web UI

```bash
docker compose up -d      # includes the API
cd web && npm run dev
aid links                 # prints every URL, ready to paste
```

Note: FastAPI and uvicorn are **not** installed by `pip install -e ".[dev]"` —
only by the Docker image. Running the API outside Docker means installing them
yourself.
