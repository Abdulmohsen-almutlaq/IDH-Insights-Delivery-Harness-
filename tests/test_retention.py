"""Extracts expire; the audit trail does not.

The tests that matter are the ones proving the split holds — that a purge takes
the company data and leaves everything an auditor needs, and that what it leaves
behind explains itself.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from aid.retention import (
    DEFAULT_TTL_DAYS,
    EXTRACT_NAME,
    TOMBSTONE_NAME,
    expired_extracts,
    purge_extracts,
    purge_status,
    ttl_days,
)

NOW = datetime(2026, 8, 18, 12, 0, tzinfo=timezone.utc)


def _run(base: Path, run_id: str, *, age_days: float, manifest: bool = True,
         payload: bytes = b"PAR1-not-really-parquet") -> Path:
    """A run directory shaped like a real one."""
    run_dir = base / run_id
    (run_dir / "scripts").mkdir(parents=True)
    (run_dir / EXTRACT_NAME).write_bytes(payload)
    (run_dir / "scripts" / "001.py").write_text("print('hi')", encoding="utf-8")
    (run_dir / "brief.md").write_text("# brief", encoding="utf-8")
    if manifest:
        created = NOW - timedelta(days=age_days)
        (run_dir / "manifest.json").write_text(json.dumps({
            "run_id": run_id,
            "view_name": "v_test",
            "view_sql": "SELECT region, revenue FROM sales",
            "extract_path": str(run_dir / EXTRACT_NAME),
            "sha256": "abc123",
            "row_count": 500,
            "created_at": created.isoformat(),
            "columns": [],
        }), encoding="utf-8")
    return run_dir


# --------------------------------------------------------------------------
# what expires
# --------------------------------------------------------------------------


def test_an_old_extract_expires_and_a_recent_one_does_not(tmp_path):
    _run(tmp_path, "w__old", age_days=30)
    _run(tmp_path, "w__fresh", age_days=1)

    expired = expired_extracts(tmp_path, days=7, now=NOW)
    assert [e.run_id for e in expired] == ["w__old"]


def test_age_comes_from_the_manifest_not_the_filesystem(tmp_path):
    """An mtime is whatever last touched the bytes — a restore from backup, a
    volume copy, a sync tool. A directory of old runs moved to a new disk would
    all look fresh and none would ever expire."""
    run_dir = _run(tmp_path, "w__old", age_days=90)
    # Touch it: on disk this is brand new, in the manifest it is 90 days old.
    (run_dir / EXTRACT_NAME).touch()

    expired = expired_extracts(tmp_path, days=7, now=NOW)
    assert [e.run_id for e in expired] == ["w__old"]
    assert expired[0].dated_by == "manifest"


def test_a_run_without_a_manifest_falls_back_to_mtime_and_says_so(tmp_path):
    """An unfinished run has no manifest. Its extract is still company data, so
    it must still expire — but which clock was used is worth seeing, because
    mtime is the less trustworthy of the two."""
    import os

    run_dir = _run(tmp_path, "w__nomanifest", age_days=30, manifest=False)
    old = (NOW - timedelta(days=30)).timestamp()
    os.utime(run_dir / EXTRACT_NAME, (old, old))

    expired = expired_extracts(tmp_path, days=7, now=NOW)
    assert [e.run_id for e in expired] == ["w__nomanifest"]
    assert expired[0].dated_by == "mtime"


def test_zero_days_disables_purging_entirely(tmp_path):
    _run(tmp_path, "w__ancient", age_days=10_000)
    assert expired_extracts(tmp_path, days=0, now=NOW) == []
    assert purge_extracts(tmp_path, days=0, now=NOW).purged == []


def test_a_run_with_no_extract_is_not_a_candidate(tmp_path):
    run_dir = _run(tmp_path, "w__gone", age_days=30)
    (run_dir / EXTRACT_NAME).unlink()
    assert expired_extracts(tmp_path, days=7, now=NOW) == []


def test_the_ttl_default_is_read_from_the_environment(monkeypatch):
    monkeypatch.delenv("AID_EXTRACT_TTL_DAYS", raising=False)
    assert ttl_days() == DEFAULT_TTL_DAYS

    monkeypatch.setenv("AID_EXTRACT_TTL_DAYS", "30")
    assert ttl_days() == 30

    monkeypatch.setenv("AID_EXTRACT_TTL_DAYS", "0")
    assert ttl_days() == 0

    # A typo must not silently mean "keep forever".
    monkeypatch.setenv("AID_EXTRACT_TTL_DAYS", "seven")
    assert ttl_days() == DEFAULT_TTL_DAYS


# --------------------------------------------------------------------------
# the split: data goes, audit trail stays
# --------------------------------------------------------------------------


def test_the_purge_takes_the_data_and_leaves_the_audit_trail(tmp_path):
    """This is the whole point. Deleting the parquet must cost nothing an
    auditor needs."""
    run_dir = _run(tmp_path, "w__old", age_days=30)

    report = purge_extracts(tmp_path, days=7, now=NOW)

    assert report.purged and not report.failed
    assert not (run_dir / EXTRACT_NAME).exists()
    assert (run_dir / "manifest.json").is_file()
    assert (run_dir / "scripts" / "001.py").is_file()
    assert (run_dir / "brief.md").is_file()


def test_the_manifest_still_identifies_the_deleted_file(tmp_path):
    """'Which bytes did this brief rest on' keeps an answer — the hash and the
    SQL survive, only the rows are gone."""
    run_dir = _run(tmp_path, "w__old", age_days=30)
    purge_extracts(tmp_path, days=7, now=NOW)

    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["sha256"] == "abc123"
    assert manifest["view_sql"].startswith("SELECT")
    assert manifest["row_count"] == 500


def test_a_purged_run_explains_itself(tmp_path):
    """Without a tombstone a purged run is indistinguishable from a corrupted
    one, and the second sends whoever finds it looking for a bug."""
    run_dir = _run(tmp_path, "w__old", age_days=30)
    purge_extracts(tmp_path, days=7, now=NOW)

    stone = purge_status(run_dir)
    assert stone is not None
    assert stone["purged"] is True
    assert stone["sha256"] == "abc123"
    assert "AID_EXTRACT_TTL_DAYS=7" in stone["policy"]
    assert stone["purged_at"]


def test_a_run_that_was_never_purged_has_no_tombstone(tmp_path):
    run_dir = _run(tmp_path, "w__fresh", age_days=1)
    purge_extracts(tmp_path, days=7, now=NOW)
    assert purge_status(run_dir) is None
    assert (run_dir / EXTRACT_NAME).exists()


def test_reading_a_purged_extract_names_the_policy_not_a_missing_file(tmp_path):
    """The error a developer actually sees."""
    from aid.ports import Deps

    run_dir = _run(tmp_path, "w__old", age_days=30)
    purge_extracts(tmp_path, days=7, now=NOW)

    deps = Deps(db=object(), sandbox=object(), llm=object(), run_dir=run_dir)
    with pytest.raises(FileNotFoundError, match="deleted on"):
        deps.extract_path()


def test_a_fresh_run_can_still_be_written_to(tmp_path):
    """`extract_path` is called BEFORE the extract exists, to decide where to
    write it. Guarding it must not break the write path."""
    from aid.ports import Deps

    run_dir = tmp_path / "w__new"
    run_dir.mkdir()
    deps = Deps(db=object(), sandbox=object(), llm=object(), run_dir=run_dir)
    assert deps.extract_path() == run_dir / "extract.parquet"


# --------------------------------------------------------------------------
# the sweep as an operation
# --------------------------------------------------------------------------


def test_a_dry_run_deletes_nothing(tmp_path):
    run_dir = _run(tmp_path, "w__old", age_days=30)
    report = purge_extracts(tmp_path, days=7, dry_run=True, now=NOW)

    assert len(report.purged) == 1
    assert (run_dir / EXTRACT_NAME).exists()
    assert not (run_dir / TOMBSTONE_NAME).exists()
    assert "would purge" in report.summary()


def test_the_report_counts_what_was_kept(tmp_path):
    _run(tmp_path, "w__old", age_days=30)
    _run(tmp_path, "w__a", age_days=1)
    _run(tmp_path, "w__b", age_days=2)

    report = purge_extracts(tmp_path, days=7, now=NOW)
    assert len(report.purged) == 1 and report.kept == 2
    assert report.bytes_freed > 0


def test_purging_is_idempotent(tmp_path):
    _run(tmp_path, "w__old", age_days=30)
    first = purge_extracts(tmp_path, days=7, now=NOW)
    second = purge_extracts(tmp_path, days=7, now=NOW)

    assert len(first.purged) == 1
    assert second.purged == [] and second.failed == []


def test_a_missing_runs_directory_is_not_an_error(tmp_path):
    assert expired_extracts(tmp_path / "nope", days=7, now=NOW) == []


def test_retention_failure_never_stops_a_run(monkeypatch, capsys):
    """Housekeeping failing is not a reason to refuse the analysis someone
    asked for."""
    import aid.runner

    def boom(*a, **kw):
        raise OSError("disk is read-only")

    monkeypatch.setattr("aid.retention.purge_extracts", boom)
    aid.runner._purge_expired_extracts(echo=True)      # must not raise
    assert "retention: skipped" in capsys.readouterr().out
