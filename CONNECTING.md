# Connecting AID to Your Database

You give AID a **read-only connection**. It reads; it never writes. Nothing is copied out
of your warehouse except one result set per run, and that is deleted after 7 days.

Setup is four steps. Budget an afternoon for the first database, minutes for the next run.

**Requirements:** PostgreSQL (or anything speaking its protocol — Redshift, Aurora,
Timescale, CockroachDB), and somewhere to run code — Docker on the machine running AID, or
a remote executor at `AID_SANDBOX_URL`. Not on Postgres? See
[Other databases](#other-databases).

---

## 1. Make a read-only role

Run this on your database. Replace `public` if your tables live in another schema.

```sql
CREATE ROLE aid_reader LOGIN PASSWORD '<strong-password>';
CREATE SCHEMA IF NOT EXISTS aid_scratch AUTHORIZATION aid_reader;

GRANT USAGE  ON SCHEMA public TO aid_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO aid_reader;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO aid_reader;

ALTER ROLE aid_reader SET statement_timeout = '30s';
```

`aid_scratch` is where AID puts a temporary view per query and drops it again. **If you
cannot grant `CREATE` anywhere** — a read replica, a locked BI role — skip that line and
set `AID_DB_READONLY=1`. AID then needs `SELECT` and nothing else.

Read-only is enforced by your database, not by AID's prompt. That is the point.

## 2. Store the connection

```bash
aid secrets init                # generates an encryption key
aid secrets add acme-prod       # prompts for the DSN, input hidden
aid secrets check acme-prod     # decrypts and connects, runs nothing
```

The password is encrypted at rest and never printed. Don't put a production DSN in `.env`.

```bash
export AID_PROFILE=acme-prod
export AID_DB_SCHEMA=analytics  # only if your tables aren't in `public`
```

**Get `AID_DB_SCHEMA` right.** It is the one setting that breaks people. Warehouses rarely
use `public` — dbt and Fivetran land data in a named schema — and AID has to look in the
same place your tables actually are.

## 3. Teach it your tables

AID refuses to query a table until it knows what one row of it means. This is deliberate:
joining two tables at different grains silently multiplies every number and still succeeds.
Preventing that is the reason this system exists.

```bash
aid catalog build          # profile everything, prove every join — free
aid catalog describe -j 8  # explore + describe each table — SEVERAL MODEL CALLS EACH
aid semantics drafts       # read them
aid semantics promote <table>   # accept one, re-proving it against live data
```

**This is the real cost of onboarding.** Each table is explored with read-only probe
queries — the model tests candidate keys against your actual rows — and then described.
Budget roughly five model calls per table, so 40 tables is a couple of hundred calls plus
40 short reviews, once per database. The command prints the ceiling before it starts.
Nothing after this step costs that again.

`-j` runs tables concurrently, each on its own connection with a 30s statement timeout.
At `-j 8` that is eight short-lived query sessions against your database at once.

Two results that look like failures and are not:

- **`grain UNKNOWN`** — no proposed key survived testing against your rows. The table stays
  unqueryable until a person declares its grain. That is correct.
- **A refused watch** — the question can't be answered from what's documented. A watch
  monitoring something *nearly* what you asked would be worse than none.

## 4. Ask a question, then run it

```bash
aid watch new "Are payment totals drifting from item revenue?"
aid watch promote <watch-id>

aid check                  # must be 0 failures
aid run <watch-id>
```

Then `aid show` for the brief, `aid script` for the code that produced every figure in it.

**The model never computes the numbers.** It writes Python; a sandboxed container with no
network runs that Python against a pinned, hashed extract; the results come back as
observations. Every figure traces to a script you can read.

That container is local Docker by default. Set `AID_SANDBOX_URL` and it runs on a remote
executor instead — same isolation, same audit trail, written on this machine either way.

---

## Settings

Everything below is optional. AID picks safe defaults for a remote host on its own.

| Variable | Default | Set it when |
|---|---|---|
| `AID_DB_SCHEMA` | `public` | Your tables are in another schema — **check this first** |
| `AID_DB_READONLY` | off | The connection won't grant `CREATE` |
| `AID_DB_SSLMODE` | `require` for any remote host | You need `verify-full` with a CA bundle — **do this in production** |
| `AID_DB_STATEMENT_TIMEOUT` | `30s` | A legitimately slow warehouse |
| `AID_DB_CONNECT_TIMEOUT` | `10s` | A slow network path |
| `AID_EXTRACT_TTL_DAYS` | `7` | You need extracts kept longer, or not at all (`0`) |
| `AID_PROFILE` | — | Which stored connection to use |
| `AID_SANDBOX_URL` | — | Analysis should run on a remote executor instead of local Docker |

Anything you write into the DSN itself always wins over these.

## What leaves your database

| | |
|---|---|
| Pulled out per run | One extract, capped at 5M rows, written to `runs/<id>/extract.parquet` |
| Sent to the model | Table names, column names, your descriptions, and **computed results** — never raw rows |
| Deleted after | 7 days (`AID_EXTRACT_TTL_DAYS`) |
| Kept | The scripts, the manifest, and the brief, so every figure stays checkable |

Extracts are not encrypted by AID, deliberately: the sandbox has to read the file to run
code against it, so the key would have to travel into the least-trusted component. Use disk
encryption and the retention window instead.

## When something goes wrong

| Symptom | Cause |
|---|---|
| `0 tables in schema '<name>'` | `AID_DB_SCHEMA` is wrong, or the role has no `SELECT` |
| `aid check` fails on docker | Docker isn't running. It's needed even when the database is remote — unless you set `AID_SANDBOX_URL` |
| A table won't appear in a watch | It has no promoted semantics. Step 3 |
| `permission denied for schema aid_scratch` | Set `AID_DB_READONLY=1` |

## Other databases

Snowflake, BigQuery, Databricks, SQL Server, and Oracle need a connector written. It is a
small, well-fenced job: implement five methods from the `DbConnector` protocol in
`aid/ports.py` — `list_tables`, `describe_table`, `create_view`, `extract_to_parquet`,
`drop_view`. Nothing else in the system knows what database you use.

## Two things to know before you deploy

- **Connection profiles separate data; they do not isolate it.** Anything that can read one
  workspace can read the next. Real isolation needs authentication, which doesn't exist yet.
- **The web authoring API has no authentication.** It's off by default. Leave
  `AID_ENABLE_AUTHORING` unset unless the host is trusted.
