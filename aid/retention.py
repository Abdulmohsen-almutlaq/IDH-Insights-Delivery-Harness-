"""Extracts expire. The audit trail does not.

A run leaves two very different things on disk:

  * `extract.parquet` — **company data**. Rows pulled out of the customer's
    database. This is the only file here anyone would call sensitive, and it is
    the reason `.gitignore` says "Never commit an extract".
  * `manifest.json`, `scripts/`, `brief.md` — the **audit trail**. The SQL that
    ran, the sha256 of what came back, the row count, per-column null rates,
    every script the model wrote, and the brief that resulted.

Only the first needs to expire, and the split is what makes that possible:
deleting the parquet costs nothing an auditor needs. `ExtractManifest` keeps
`view_sql` and `sha256`, so the query is still readable and the file it produced
is still identifiable. `attested_ids()` keeps working, so a `manifest:` evidence
ID cited by a brief written months ago still resolves — the figure remains
checkable after the data behind it is gone.

What is lost is byte-identical replay, and that is the trade being made
deliberately: the run can be re-executed against the same SQL, but the result is
whatever the database holds now. A purged run says so, loudly, rather than
failing with a missing file — which reads as corruption and sends whoever finds
it looking for a bug.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from aid import workspace

REPO = Path(__file__).resolve().parent.parent
RUNS_DIR = workspace.runs_dir()

EXTRACT_NAME = "extract.parquet"

# Written where the extract was. A later reader must be told the file expired,
# not left to conclude the run is broken.
TOMBSTONE_NAME = "extract.purged.json"

# Days an extract is kept. Deliberately a real default rather than "off": a
# retention policy nobody switched on protects nobody, and this is the setting
# whose absence is expensive. `AID_EXTRACT_TTL_DAYS=0` disables purging.
DEFAULT_TTL_DAYS = 7


def ttl_days() -> int:
    raw = (os.environ.get("AID_EXTRACT_TTL_DAYS") or "").strip()
    if not raw:
        return DEFAULT_TTL_DAYS
    try:
        return max(int(raw), 0)
    except ValueError:
        return DEFAULT_TTL_DAYS


# --------------------------------------------------------------------------
# shapes
# --------------------------------------------------------------------------


@dataclass
class ExpiredExtract:
    run_id: str
    path: Path
    bytes_held: int
    created_at: datetime | None
    age_days: float
    dated_by: str          # "manifest" | "mtime"


@dataclass
class PurgeReport:
    ttl_days: int
    dry_run: bool
    purged: list[ExpiredExtract] = field(default_factory=list)
    kept: int = 0
    failed: list[tuple[str, str]] = field(default_factory=list)

    @property
    def bytes_freed(self) -> int:
        return sum(e.bytes_held for e in self.purged)

    def summary(self) -> str:
        verb = "would purge" if self.dry_run else "purged"
        mb = self.bytes_freed / (1024 * 1024)
        return (f"{verb} {len(self.purged)} extract(s), {mb:,.1f} MB, "
                f"older than {self.ttl_days} day(s); {self.kept} kept")


# --------------------------------------------------------------------------
# age
# --------------------------------------------------------------------------


def _created_at(run_dir: Path) -> tuple[datetime | None, str]:
    """When the run happened, from the manifest rather than the filesystem.

    An mtime is whatever last touched the bytes — a restore from backup, a
    volume copy, a sync tool — so a directory of old runs moved to a new disk
    would all look fresh and none would ever expire. `created_at` is what the
    run itself recorded and does not move.

    Falls back to mtime when there is no readable manifest, and says which was
    used, because "this run has no manifest" is worth seeing.
    """
    manifest = run_dir / "manifest.json"
    if manifest.is_file():
        try:
            raw = json.loads(manifest.read_text(encoding="utf-8"))
            stamp = datetime.fromisoformat(str(raw["created_at"]).replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            return stamp, "manifest"
        except (OSError, ValueError, KeyError, TypeError):
            pass

    extract = run_dir / EXTRACT_NAME
    if extract.is_file():
        return (datetime.fromtimestamp(extract.stat().st_mtime, tz=timezone.utc),
                "mtime")
    return None, "unknown"


def expired_extracts(runs_dir: Path | None = None, *, days: int | None = None,
                     now: datetime | None = None) -> list[ExpiredExtract]:
    """Every extract past its TTL. Reads only — safe to call anywhere."""
    base = runs_dir or RUNS_DIR
    keep_days = ttl_days() if days is None else max(days, 0)
    moment = now or datetime.now(timezone.utc)

    if keep_days == 0 or not base.is_dir():
        return []

    cutoff = moment - timedelta(days=keep_days)
    out: list[ExpiredExtract] = []
    for run_dir in sorted(base.iterdir()):
        extract = run_dir / EXTRACT_NAME
        if not run_dir.is_dir() or not extract.is_file():
            continue
        created, dated_by = _created_at(run_dir)
        if created is None or created > cutoff:
            continue
        out.append(ExpiredExtract(
            run_id=run_dir.name, path=extract,
            bytes_held=extract.stat().st_size, created_at=created,
            age_days=(moment - created).total_seconds() / 86400,
            dated_by=dated_by,
        ))
    return out


# --------------------------------------------------------------------------
# the sweep
# --------------------------------------------------------------------------


def _write_tombstone(run_dir: Path, expired: ExpiredExtract, keep_days: int) -> None:
    """Replace the data with the reason it is gone.

    Without this, a purged run is indistinguishable from a corrupted one. The
    sha256 is carried across from the manifest so the file that was deleted
    stays identifiable — an auditor asking "which bytes did this brief rest on"
    still has an answer, they just no longer have the bytes.
    """
    sha = None
    manifest = run_dir / "manifest.json"
    if manifest.is_file():
        try:
            sha = json.loads(manifest.read_text(encoding="utf-8")).get("sha256")
        except (OSError, ValueError):
            sha = None

    payload = {
        "purged": True,
        "file": EXTRACT_NAME,
        "sha256": sha,
        "bytes_held": expired.bytes_held,
        "run_created_at": expired.created_at.isoformat() if expired.created_at else None,
        "purged_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "policy": f"AID_EXTRACT_TTL_DAYS={keep_days}",
        "note": ("The extract expired under the retention policy. The manifest, "
                 "the scripts and the brief are intact, so every figure remains "
                 "auditable; only byte-identical replay is lost."),
    }
    (run_dir / TOMBSTONE_NAME).write_text(
        json.dumps(payload, indent=2), encoding="utf-8")


def purge_extracts(runs_dir: Path | None = None, *, days: int | None = None,
                   dry_run: bool = False, now: datetime | None = None) -> PurgeReport:
    """Delete expired extracts. Touches nothing else in the run directory."""
    base = runs_dir or RUNS_DIR
    keep_days = ttl_days() if days is None else max(days, 0)
    expired = expired_extracts(base, days=keep_days, now=now)

    total = sum(1 for d in base.iterdir()
                if d.is_dir() and (d / EXTRACT_NAME).is_file()) if base.is_dir() else 0

    report = PurgeReport(ttl_days=keep_days, dry_run=dry_run,
                         kept=total - len(expired))
    for item in expired:
        if dry_run:
            report.purged.append(item)
            continue
        try:
            # Tombstone first. If the delete then fails the directory carries a
            # claim that is merely early; the reverse order can leave data gone
            # with nothing on disk saying why.
            _write_tombstone(item.path.parent, item, keep_days)
            item.path.unlink()
            report.purged.append(item)
        except OSError as exc:
            report.failed.append((item.run_id, str(exc)))
    return report


def purge_status(run_dir: Path) -> dict | None:
    """The tombstone for a run, if its extract was purged. None if it was not."""
    path = run_dir / TOMBSTONE_NAME
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"purged": True, "note": "tombstone unreadable"}
