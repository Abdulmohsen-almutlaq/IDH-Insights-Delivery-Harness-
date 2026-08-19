"""Load the Olist Brazilian E-Commerce dataset into Postgres.

    python scripts/seed_olist.py

Two ways in, because Kaggle has no anonymous download:

1. **Kaggle API** — set KAGGLE_USERNAME + KAGGLE_KEY, or drop kaggle.json at
   ~/.kaggle/kaggle.json. Get it from kaggle.com > Settings > Create New Token.
2. **Manual** — download the zip yourself from
   kaggle.com/datasets/olistbr/brazilian-ecommerce and save it to
   data/raw/brazilian-ecommerce.zip

Optimizations actually applied here (in order of how much they matter):
  * COPY ... FROM STDIN rather than INSERT           — ~50x on 1.5M rows
  * indexes created AFTER the load, not before       — ~3x on the load itself
  * ANALYZE after indexing                           — the planner needs stats
  * streaming the zip member straight into COPY      — no CSV materialized to disk
  * geolocation (1M rows, unused by the watch) skippable via --skip-geolocation
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import sys
import time
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import psycopg

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))   # so `aid` imports work when run as a script

ZIP_PATH = REPO / "data" / "raw" / "brazilian-ecommerce.zip"
KAGGLE_DATASET = "olistbr/brazilian-ecommerce"
KAGGLE_URL = f"https://www.kaggle.com/api/v1/datasets/download/{KAGGLE_DATASET}"

# csv member in the zip -> destination table. Order matters only for readability;
# there are no FKs during load.
TABLES: list[tuple[str, str]] = [
    ("olist_customers_dataset.csv", "olist_customers"),
    ("olist_orders_dataset.csv", "olist_orders"),
    ("olist_order_items_dataset.csv", "olist_order_items"),
    ("olist_order_payments_dataset.csv", "olist_order_payments"),
    ("olist_order_reviews_dataset.csv", "olist_order_reviews"),
    ("olist_products_dataset.csv", "olist_products"),
    ("olist_sellers_dataset.csv", "olist_sellers"),
    ("olist_geolocation_dataset.csv", "olist_geolocation"),
    ("product_category_name_translation.csv", "product_category_name_translation"),
]

# Built after the load. These are the joins and filters the watch actually uses.
INDEXES = [
    ("olist_orders", "idx_orders_customer", "(customer_id)"),
    ("olist_orders", "idx_orders_purchase_ts", "(order_purchase_timestamp)"),
    ("olist_orders", "idx_orders_status", "(order_status)"),
    ("olist_order_items", "idx_items_order", "(order_id)"),
    ("olist_order_items", "idx_items_product", "(product_id)"),
    ("olist_order_payments", "idx_payments_order", "(order_id)"),
    ("olist_customers", "idx_customers_state", "(customer_state)"),
    ("olist_order_reviews", "idx_reviews_order", "(order_id)"),
]

# Asserted after load. If one of these fails, every semantics YAML written
# against it is wrong, and it is far cheaper to find out here.
GRAIN_CHECKS = [
    ("olist_orders", ["order_id"]),
    ("olist_order_items", ["order_id", "order_item_id"]),
    ("olist_order_payments", ["order_id", "payment_sequential"]),
    ("olist_customers", ["customer_id"]),
]


def log(msg: str) -> None:
    print(msg, flush=True)


# --------------------------------------------------------------------------
# Getting the zip
# --------------------------------------------------------------------------


def _kaggle_credentials() -> tuple[str, str] | None:
    user, key = os.environ.get("KAGGLE_USERNAME"), os.environ.get("KAGGLE_KEY")
    if user and key:
        return user, key
    for candidate in (Path.home() / ".kaggle" / "kaggle.json",
                      Path(os.environ.get("KAGGLE_CONFIG_DIR", "")) / "kaggle.json"):
        try:
            if candidate.is_file():
                data = json.loads(candidate.read_text(encoding="utf-8"))
                if data.get("username") and data.get("key"):
                    return data["username"], data["key"]
        except (OSError, json.JSONDecodeError):
            continue
    return None


def resolve_zip() -> Path:
    """Local zip wins; otherwise try Kaggle; otherwise explain both options."""
    if ZIP_PATH.is_file() and zipfile.is_zipfile(ZIP_PATH):
        log(f"Using existing archive: {ZIP_PATH}")
        return ZIP_PATH

    creds = _kaggle_credentials()
    if creds:
        import requests

        log(f"Downloading {KAGGLE_DATASET} from Kaggle...")
        ZIP_PATH.parent.mkdir(parents=True, exist_ok=True)
        with requests.get(KAGGLE_URL, auth=creds, stream=True, timeout=120) as resp:
            resp.raise_for_status()
            tmp = ZIP_PATH.with_suffix(".part")
            written = 0
            with tmp.open("wb") as fh:
                for chunk in resp.iter_content(chunk_size=1 << 20):
                    fh.write(chunk)
                    written += len(chunk)
            tmp.replace(ZIP_PATH)
        log(f"Downloaded {written / 1e6:.1f} MB")
        if not zipfile.is_zipfile(ZIP_PATH):
            ZIP_PATH.unlink(missing_ok=True)
            raise SystemExit("Kaggle returned a non-zip response — check your credentials.")
        return ZIP_PATH

    raise SystemExit(
        "No dataset archive and no Kaggle credentials.\n\n"
        "Option 1 — Kaggle API:\n"
        "  kaggle.com > your avatar > Settings > API > Create New Token\n"
        f"  save the downloaded kaggle.json to {Path.home() / '.kaggle' / 'kaggle.json'}\n"
        "  (or export KAGGLE_USERNAME and KAGGLE_KEY)\n\n"
        "Option 2 — manual download:\n"
        "  kaggle.com/datasets/olistbr/brazilian-ecommerce  ->  Download\n"
        f"  save the zip to {ZIP_PATH}\n"
    )


# --------------------------------------------------------------------------
# Loading
# --------------------------------------------------------------------------


def load_table(conn: psycopg.Connection, archive: zipfile.ZipFile,
               member: str, table: str) -> int:
    """Stream one CSV member from the zip straight into COPY.

    The CSV is never written to disk and never fully held in memory — psycopg
    pushes 64KB blocks into the COPY stream as the zip decompresses.
    """
    names = archive.namelist()
    if member not in names:
        matches = [n for n in names if n.endswith(member)]
        if not matches:
            log(f"  ! {member} not in archive, skipping")
            return 0
        member = matches[0]

    started = time.perf_counter()
    sql = f"COPY {table} FROM STDIN WITH (FORMAT csv, HEADER true, NULL '')"
    with conn.cursor() as cur:
        cur.execute(f"TRUNCATE {table} CASCADE")
        with archive.open(member) as src, cur.copy(sql) as copy:
            while block := src.read(1 << 16):
                copy.write(block)
        cur.execute(f"SELECT count(*) FROM {table}")
        count = cur.fetchone()[0]
    conn.commit()
    log(f"  {table:<34} {count:>9,} rows  {time.perf_counter() - started:5.1f}s")
    return count


def build_indexes(conn: psycopg.Connection) -> None:
    log("Building indexes (after load — 3x faster than loading into an indexed table)")
    started = time.perf_counter()
    with conn.cursor() as cur:
        for table, name, cols in INDEXES:
            cur.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {table} {cols}")
    conn.commit()
    log(f"  {len(INDEXES)} indexes in {time.perf_counter() - started:.1f}s")


def analyze(conn: psycopg.Connection) -> None:
    log("Running ANALYZE (planner stats)")
    started = time.perf_counter()
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("ANALYZE")
    conn.autocommit = False
    log(f"  done in {time.perf_counter() - started:.1f}s")


def grant_reader(conn: psycopg.Connection) -> None:
    """Explicit grant on top of ALTER DEFAULT PRIVILEGES in 01_roles.sql.

    The init SQL runs before these tables exist, so the default-privileges rule
    is what actually covers them. This is the belt-and-braces check.
    """
    with conn.cursor() as cur:
        cur.execute("GRANT USAGE ON SCHEMA public TO aid_reader")
        cur.execute("GRANT SELECT ON ALL TABLES IN SCHEMA public TO aid_reader")
    conn.commit()
    log("Granted SELECT on public.* to aid_reader")


def verify_grain(conn: psycopg.Connection) -> bool:
    """Prove the declared grain of each table against the loaded rows."""
    log("Verifying declared grain (this is what the semantics YAMLs assert)")
    ok = True
    # One implementation of the grain proof, in aid.catalog. It documents why
    # count(DISTINCT (a,b)) is the wrong test — a composite containing NULL
    # compares as unknown, so NULL-bearing keys silently vanish from the count
    # and a broken grain appears to hold.
    from aid.catalog import prove_grain

    with conn.cursor() as cur:
        for table, keys in GRAIN_CHECKS:
            proof = prove_grain(conn, table, keys)
            if proof.total_rows == 0:
                log(f"  ~ {table:<28} empty, skipped")
                continue
            ok &= proof.holds
            mark = "OK  " if proof.holds else "FAIL"
            log(f"  {mark} {table:<28} {proof.explain()}  ({', '.join(keys)})")

        # The fan-out that makes this dataset a good fixture.
        cur.execute("""
            SELECT (SELECT count(*) FROM olist_orders),
                   (SELECT count(*) FROM olist_order_items),
                   (SELECT count(*) FROM olist_order_payments)
        """)
        orders, items, payments = cur.fetchone()
        if orders:
            log(f"  fan-out: {orders:,} orders -> {items:,} item rows "
                f"({items / orders:.2f}x) and {payments:,} payment rows "
                f"({payments / orders:.2f}x)")
    return ok


def verify_archive(archive: zipfile.ZipFile, wanted: list[str]) -> list[str]:
    """CRC-check the members about to be loaded. Returns the damaged ones.

    A truncated or partially-corrupted download does not announce itself: the
    zip opens, the namelist is complete, and the byte stream decompresses into
    plausible-looking CSV until it doesn't. What COPY then reports is
    `BadCopyFileFormat: extra data after last expected column` at some line
    deep in the file — which reads as a bug in the loader or a change in the
    dataset's schema, and sends the reader to the wrong problem entirely.

    The check costs one pass over the archive. It runs before TRUNCATE, so a
    bad download cannot empty tables that currently hold good data.
    """
    damaged = []
    for member in wanted:
        try:
            with archive.open(member) as src:
                while src.read(1 << 20):
                    pass
        except (zipfile.BadZipFile, EOFError) as exc:
            damaged.append(f"{member}: {exc}")
    return damaged



# --------------------------------------------------------------------------
# Loose CSVs — the other way this dataset arrives
# --------------------------------------------------------------------------

# Published row counts for the Olist release.
#
# The zip carries a CRC; extracted CSVs carry nothing. Without a check of their
# own they would be the one source that is trusted because nobody looked, so
# these counts are the integrity check for that path: a file that parses cleanly
# but is short is still damaged, and truncation is the failure a parser cannot
# see. Loading a table that is silently 90% complete produces totals that are
# confidently wrong, which is the failure this project exists to prevent.
EXPECTED_ROWS = {
    "olist_customers_dataset.csv": 99_441,
    "olist_geolocation_dataset.csv": 1_000_163,
    "olist_order_items_dataset.csv": 112_650,
    "olist_order_payments_dataset.csv": 103_886,
    "olist_order_reviews_dataset.csv": 99_224,
    "olist_orders_dataset.csv": 99_441,
    "olist_products_dataset.csv": 32_951,
    "olist_sellers_dataset.csv": 3_095,
    "product_category_name_translation.csv": 71,
}


def csv_source(members: list[str]) -> Path | None:
    """The directory holding every wanted member as a loose CSV, or None.

    Preferred over the archive when it exists: an extracted CSV is what someone
    ends up with after a partial or damaged download, and refusing to look at it
    sends them back to a zip that may be the thing that was broken.
    """
    directory = ZIP_PATH.parent
    if all((directory / member).is_file() for member in members):
        return directory
    return None


def verify_csv(path: Path, expected: int | None) -> list[str]:
    """Structural integrity for a file with no checksum. Empty means good.

    Streams rather than reading whole: geolocation is 61MB and there is no
    reason to hold it in memory to count its rows.
    """
    problems: list[str] = []
    width = None
    rows = 0

    with path.open("r", encoding="utf-8", errors="replace", newline="") as handle:
        reader = csv.reader(handle)
        try:
            header = next(reader)
        except StopIteration:
            return [f"{path.name} is empty"]
        width = len(header)
        try:
            for row in reader:
                if len(row) != width:
                    problems.append(f"{path.name}: row {rows + 2} has {len(row)} "
                                    f"columns, expected {width}")
                    break
                rows += 1
        except csv.Error as exc:
            problems.append(f"{path.name}: unreadable past row {rows + 2}: {exc}")

    if expected is not None and not problems and rows != expected:
        problems.append(f"{path.name}: {rows:,} rows, expected {expected:,} — "
                        f"the file is incomplete")
    return problems


def load_csv_file(conn: psycopg.Connection, path: Path, table: str) -> int:
    """Stream one CSV straight into COPY, same as the zip path does."""
    started = time.perf_counter()
    sql = f"COPY {table} FROM STDIN WITH (FORMAT csv, HEADER true, NULL '')"
    with conn.cursor() as cur:
        cur.execute(f"TRUNCATE {table} CASCADE")
        with path.open("rb") as src, cur.copy(sql) as copy:
            while block := src.read(1 << 16):
                copy.write(block)
        cur.execute(f"SELECT count(*) FROM {table}")
        count = cur.fetchone()[0]
    conn.commit()
    log(f"  {table:<34} {count:>9,} rows  {time.perf_counter() - started:5.1f}s")
    return count


# --------------------------------------------------------------------------
# Damage assessment and partial recovery
# --------------------------------------------------------------------------

# Below this share of intact rows a table is not loaded even with --recover.
# The number is a judgement, not a law: a table missing 1 row in 100,000 changes
# no decision, and one missing half its rows produces totals that are confidently
# wrong. Wrong totals are the failure this whole project exists to prevent, so
# the bar is set where "incomplete" stops being a footnote.
RECOVERY_FLOOR = 0.99


def assess_member(archive: zipfile.ZipFile, member: str) -> dict:
    """How damaged is this member, in ROWS rather than in bytes?

    A CRC failure says some bytes are wrong and nothing about how many or where.
    That is correct for a checksum and useless for deciding what to do next: a
    file with three flipped bytes and a file that is half garbage fail
    identically. So inflate without the check, parse, and count what survives.
    """
    info = archive.getinfo(member)
    with archive.open(member) as handle:
        handle._expected_crc = None
        raw = handle.read()

    text = raw.decode("utf-8", "replace")
    reader = csv.reader(io.StringIO(text))
    try:
        header = next(reader)
    except StopIteration:
        return {"member": member, "readable": False, "clean": 0, "total": 0, "share": 0.0}

    width = len(header)
    clean = dropped = 0
    truncated = False
    rows: list[list[str]] = []
    try:
        for row in reader:
            if len(row) != width or any("\ufffd" in cell for cell in row):
                dropped += 1
                continue
            clean += 1
            rows.append(row)
    except csv.Error:
        # The parser hit something it cannot walk past. Everything after this
        # point is unread — NOT counted as dropped, because we never saw it.
        truncated = True

    total = clean + dropped
    # A truncated file's `total` counts only what the parser reached, so the
    # naive share is 100% of a file we stopped reading a tenth of the way into.
    # Estimate the real denominator from bytes instead: rows we DID read, scaled
    # by the fraction of the file they occupied. Imprecise, and far closer to
    # true than a ratio that cannot fail.
    consumed = sum(len(",".join(r)) + 1 for r in rows) + len(",".join(header)) + 1
    if truncated and consumed:
        estimated_total = max(total, int(total * len(raw) / consumed))
    else:
        estimated_total = total

    return {
        "member": member,
        "header": header,
        "rows": rows,
        "readable": True,
        "complete_bytes": len(raw) == info.file_size,
        "truncated": truncated,
        "clean": clean,
        "dropped": dropped,
        "total": total,
        "estimated_total": estimated_total,
        "share": (clean / estimated_total) if estimated_total else 0.0,
    }


def load_rows(conn: psycopg.Connection, table: str, header: list[str],
              rows: list[list[str]]) -> int:
    """COPY already-parsed rows in. Used only on the recovery path."""
    started = time.perf_counter()
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(header)
    writer.writerows(rows)
    buffer.seek(0)

    sql = f"COPY {table} FROM STDIN WITH (FORMAT csv, HEADER true, NULL '')"
    with conn.cursor() as cur:
        cur.execute(f"TRUNCATE {table} CASCADE")
        with cur.copy(sql) as copy:
            copy.write(buffer.read())
        cur.execute(f"SELECT count(*) FROM {table}")
        count = cur.fetchone()[0]
    conn.commit()
    log(f"  {table:<34} {count:>9,} rows  {time.perf_counter() - started:5.1f}s  RECOVERED")
    return count


def write_provenance(report: list[dict], path: Path) -> None:
    """Record what was recovered, so no figure built on it is unattributed.

    A partially loaded table is not a footnote — it is a permanent caveat on
    every total computed from it. Left only in a terminal it is gone by the next
    run; written here it survives to be read by whoever asks why a number looks
    low.
    """
    path.write_text(json.dumps({
        "recovered_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "reason": "the source archive failed its CRC on one or more members",
        "tables": report,
    }, indent=2), encoding="utf-8")
    log(f"\nProvenance written to {path}")

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dsn", default=os.environ.get(
        "AID_ADMIN_DSN", "postgresql://aid_admin:aid_dev_only@localhost:55432/aid"))
    parser.add_argument("--skip-geolocation", action="store_true",
                        help="skip the 1M-row geolocation table (unused by the revenue watch)")
    parser.add_argument("--from-zip", action="store_true",
                        help="ignore extracted CSVs and read the archive, even when both "
                             "are present.")
    parser.add_argument("--recover", action="store_true",
                        # argparse runs help text through %-formatting, so a
                        # literal percent sign here raises at --help time.
                        help="load the intact rows of damaged members instead of refusing "
                             "the whole archive. A table is only loaded when at least "
                             f"{RECOVERY_FLOOR:.4f} of its rows survive; what was dropped "
                             "is recorded in data/raw/RECOVERY.json.")
    args = parser.parse_args()

    overall = time.perf_counter()

    wanted_members = [member for member, table in TABLES
                      if not (args.skip_geolocation and table == "olist_geolocation")]

    # Loose CSVs win over the archive. Someone who had to unpack a damaged zip
    # by hand should not be sent back to it, and these can be verified on their
    # own terms — see EXPECTED_ROWS.
    source_dir = None if args.from_zip else csv_source(wanted_members)

    if source_dir is not None:
        log(f"Using extracted CSVs in {source_dir}")
        log("Verifying row counts (extracted files carry no checksum)")
        problems: list[str] = []
        for member in wanted_members:
            problems += verify_csv(source_dir / member, EXPECTED_ROWS.get(member))
        if problems:
            for line in problems:
                log(f"  {line}")
            log("\nNothing was loaded. Re-download the dataset:")
            log("  kaggle.com/datasets/olistbr/brazilian-ecommerce")
            return 2
        log(f"  {len(wanted_members)} file(s) OK")

        with psycopg.connect(args.dsn) as conn:
            log(f"Connected: {conn.info.host}:{conn.info.port}/{conn.info.dbname} "
                f"as {conn.info.user}")
            log("Loading tables via COPY FROM STDIN")
            for member, table in TABLES:
                if args.skip_geolocation and table == "olist_geolocation":
                    log(f"  {table:<34} skipped (--skip-geolocation)")
                    continue
                load_csv_file(conn, source_dir / member, table)

            build_indexes(conn)
            analyze(conn)
            grant_reader(conn)
            grain_ok = verify_grain(conn)

        log(f"\nSeed complete in {time.perf_counter() - overall:.1f}s")
        if not grain_ok:
            log("WARNING: a declared grain did not hold — check the semantics YAMLs "
                "before running a watch.")
            return 1
        return 0

    archive_path = resolve_zip()

    with psycopg.connect(args.dsn) as conn:
        log(f"Connected: {conn.info.host}:{conn.info.port}/{conn.info.dbname} as {conn.info.user}")
        with zipfile.ZipFile(archive_path) as archive:
            wanted = [member for member, table in TABLES
                      if not (args.skip_geolocation and table == "olist_geolocation")]

            log("Verifying archive integrity")
            damaged = verify_archive(archive, wanted)
            damaged_members = {line.split(":")[0] for line in damaged}

            if damaged and not args.recover:
                log(f"\n{archive_path} is damaged — {len(damaged)} member(s) failed CRC:")
                for line in damaged:
                    log(f"  {line}")
                log("\nNothing was loaded. Re-download the dataset:")
                log("  kaggle.com/datasets/olistbr/brazilian-ecommerce")
                log(f"  and replace {archive_path}")
                log("\nOr assess the damage and load what survives:")
                log(f"  python {Path(__file__).name} --recover")
                return 2

            if not damaged:
                log(f"  {len(wanted)} member(s) OK")

            report: list[dict] = []
            log("Loading tables via COPY FROM STDIN")
            for member, table in TABLES:
                if args.skip_geolocation and table == "olist_geolocation":
                    log(f"  {table:<34} skipped (--skip-geolocation)")
                    continue

                if member not in damaged_members:
                    load_table(conn, archive, member, table)
                    continue

                # Damaged: measure before deciding. A CRC failure is not a row count.
                found = assess_member(archive, member)
                entry = {k: found[k] for k in
                         ("member", "clean", "dropped", "total", "estimated_total",
                          "share", "truncated")}
                entry["table"] = table

                if found["share"] < RECOVERY_FLOOR or not found["readable"]:
                    scope = ("~" if found["truncated"] else "") + f"{found['estimated_total']:,}"
                    log(f"  {table:<34} REFUSED — only {found['share']:.2%} of rows "
                        f"survive ({found['clean']:,} of {scope})"
                        + ("; the parser could not read past the damage"
                           if found["truncated"] else ""))
                    # Emptied, not merely skipped. A refusal that leaves rows
                    # from an earlier run means "refused" and "loaded" produce
                    # the same database, and the operator is told one thing
                    # while the planner sees the other.
                    with conn.cursor() as cur:
                        cur.execute(f"TRUNCATE {table} CASCADE")
                    conn.commit()
                    entry["loaded"] = 0
                    entry["decision"] = "refused"
                else:
                    entry["loaded"] = load_rows(conn, table, found["header"], found["rows"])
                    entry["decision"] = "recovered"
                    log(f"      {found['dropped']:,} row(s) dropped as unparseable")
                report.append(entry)

            if report:
                write_provenance(report, archive_path.parent / "RECOVERY.json")

        build_indexes(conn)
        analyze(conn)
        grant_reader(conn)
        grain_ok = verify_grain(conn)

    log(f"\nSeed complete in {time.perf_counter() - overall:.1f}s")
    if not grain_ok:
        log("WARNING: a declared grain did not hold — check the semantics YAMLs before running a watch.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
