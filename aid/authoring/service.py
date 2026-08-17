"""The façade the CLI talks to.

Kept separate so command functions stay about presentation. A CLI that assembles
an `AuthoringContext` inline is a CLI that will assemble it slightly differently
in the next command, and the two will disagree about which rules ran.
"""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import ValidationError

from .lifecycle import WATCHES_DIR
from .models import AuthoringContext, Diagnostic, DraftWatch, LintReport
from .rules import validate


def _error(rule: str, message: str) -> Diagnostic:
    return Diagnostic(rule=rule, severity="error", message=message)


def watch_paths() -> list[Path]:
    """Promoted watches only. `_`-prefixed files are drafts and templates, and
    the exclusion is the same one `runner.watch_files()` applies."""
    return sorted(p for p in WATCHES_DIR.glob("*.yaml") if not p.name.startswith("_"))


def watch_ids() -> set[str]:
    return {p.stem for p in watch_paths()}


def parse_draft(text: str) -> tuple[DraftWatch | None, LintReport | None]:
    """YAML text -> draft, or a report explaining why it is not one."""
    try:
        loaded = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        return None, LintReport("<unparsed>", [_error("parse", f"invalid YAML: {exc}")])

    if not isinstance(loaded, dict):
        return None, LintReport(
            "<unparsed>",
            [_error("parse", f"expected a mapping, got {type(loaded).__name__}")])

    # A watch file carries keys DraftWatch does not model (and should not
    # silently drop). Keep only what the draft understands; anything else is
    # reported rather than ignored.
    known = set(DraftWatch.model_fields)
    unknown = sorted(set(loaded) - known)
    payload = {k: v for k, v in loaded.items() if k in known}

    try:
        draft = DraftWatch(**payload)
    except ValidationError as exc:
        diagnostics = [
            _error("parse", f"{'.'.join(str(p) for p in e['loc']) or 'watch'}: {e['msg']}")
            for e in exc.errors()
        ]
        return None, LintReport(str(payload.get("id", "<unnamed>")), diagnostics)

    report = None
    if unknown:
        report = LintReport(draft.id, [Diagnostic(
            rule="parse", severity="warning",
            message=f"ignored unrecognised key(s): {unknown}")])
    return draft, report


def revalidate_watch_text(text: str, ctx: AuthoringContext | None = None) -> LintReport:
    """Re-run the full chain over a watch file's current text. Used by promotion,
    which must judge the file as edited rather than as generated."""
    draft, failure = parse_draft(text)
    if draft is None:
        return failure                                    # type: ignore[return-value]

    ctx = ctx or AuthoringContext.load(
        existing_watch_ids=watch_ids() - {draft.id},
    )
    report = validate(draft, ctx)
    if failure is not None:
        report.diagnostics.extend(failure.diagnostics)
    return report


def lint_watch_file(path: Path, ctx: AuthoringContext | None = None) -> LintReport:
    """Audit one watch on disk.

    The watch's own id is removed from `existing_watch_ids` first — otherwise
    every promoted watch reports a collision with itself, which would train a
    reader to ignore the collision rule entirely.
    """
    text = path.read_text(encoding="utf-8")
    if ctx is None:
        ctx = AuthoringContext.load(existing_watch_ids=watch_ids() - {path.stem})
    ctx.source_stem = path.stem
    report = revalidate_watch_text(text, ctx)
    report.watch_id = path.stem
    return report


def lint_all(watch_id: str | None = None) -> list[LintReport]:
    """Audit every promoted watch, sharing one context across them.

    The catalog and every semantics file are read once. On a real warehouse
    that is the difference between one pass and one pass per watch.
    """
    paths = watch_paths()
    if watch_id:
        paths = [p for p in paths if p.stem == watch_id]
        if not paths:
            return [LintReport(watch_id, [_error("lint", f"no watch {watch_id!r} in {WATCHES_DIR}")])]

    base = AuthoringContext.load()
    all_ids = {p.stem for p in paths} | watch_ids()

    reports = []
    for path in paths:
        base.existing_watch_ids = all_ids - {path.stem}
        reports.append(lint_watch_file(path, base))
    return reports
