# AI Data Investigation Platform

An autonomous data-analyst harness. It runs on a schedule, writes analysis code
against a company database, and produces decision-ready briefs.

The load-bearing constraint: **the model never computes the numbers.** It writes
Python; a sandbox executes it against a pinned, hashed extract; results come
back as observations. Every figure in a brief traces to a script that ran.

See [idea.md](idea.md) for the full design and its rationale.

## Setup

### 1. Database

```bash
docker compose up -d          # postgres 16 on localhost:55432
```

Port 55432, not 5432 — Windows/Hyper-V reserves 5355–5454.

First start creates two principals:

| Role | Can | Cannot |
|---|---|---|
| `aid_admin` | everything (seeding) | — |
| `aid_reader` | `SELECT` on `public`, `CREATE` in `aid_scratch` | INSERT, UPDATE, DELETE, DROP, or create anything in `public` |

The agent connects as `aid_reader`. Read-only is enforced by the database role,
not by the prompt and not only by the SQL gate — those are defence in depth on
top of it.

### 2. Data — Olist Brazilian E-Commerce

Kaggle has no anonymous download, so pick one:

**Kaggle API** — kaggle.com → Settings → API → *Create New Token*, save
`kaggle.json` to `~/.kaggle/kaggle.json` (or set `KAGGLE_USERNAME` / `KAGGLE_KEY`).

**Manual** — download
[the dataset](https://www.kaggle.com/datasets/olistbr/brazilian-ecommerce)
and save the zip to `data/raw/brazilian-ecommerce.zip`.

Then:

```bash
python scripts/seed_olist.py --skip-geolocation
```

### 3. Model

```bash
cp .env.example .env          # then edit
```

Works with the Claude API, OpenAI, or any local OpenAI-compatible server
(ollama, vllm, lmstudio) — set `AID_LLM_PROVIDER`.

### 4. Verify

```bash
pip install -e ".[dev]"
python -m pytest tests/ -q
```

Postgres integration tests skip automatically if no database is reachable.

## Why Olist

It contains two independent join fan-outs, which is exactly the failure this
system exists to prevent:

- `olist_orders` — one row per order
- `olist_order_items` — one row per **item**, so joining from orders multiplies
- `olist_order_payments` — one row per **payment**, a second, independent multiplier

Joining items to payments on `order_id` alone is many-to-many: it silently
inflates both money columns and exits successfully. The semantics layer in
`aid/data/semantics/` declares this, and `assert_semantics` proves the declared
grain against the real rows before any analysis is built on it.

## Layout

```
aid/
  contracts.py          typed shapes crossing node boundaries
  ports.py              DbConnector / Sandbox / LlmClient seams
  llm.py                provider-agnostic client factory
  db/postgres.py        Postgres adapter (the only thing that touches the DB)
  prompts/prompts/*.json  all agent prompts, one file each, versioned as data
  graph/                LangGraph pipeline — nodes, gates, routing, state
  data/semantics/       per-table grain, units, safe joins, never-sum columns
watches/                one YAML per monitored question
docker/init/            role and schema bootstrap
scripts/seed_olist.py   dataset loader
```

Six of the eleven graph nodes are deterministic code. The model cannot route
around them because they are edges in the graph, not instructions in a prompt.
