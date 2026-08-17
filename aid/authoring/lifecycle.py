"""Draft -> promoted, for anything generated.

The safety property is structural rather than procedural. A `_`-prefixed file is
invisible to `runner.watch_files()`, `cli._watch_ids()` and `data.load_semantics`
— none of them can be made to load one, because they look for exact names that a
draft does not have. Promotion is therefore a **rename**, and there is no
`enabled: false` flag anyone can forget to check and no registry to fall out of
sync.

`Promotion` exists because watches and semantics files need the identical dance —
re-validate against live data, refuse while judgement calls are outstanding, then
rename atomically — and writing that twice is how the two copies drift.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .models import Diagnostic, LintReport
from .rules import unresolved_todos

REPO = Path(__file__).resolve().parent.parent.parent
WATCHES_DIR = REPO / "watches"

DRAFT_PREFIX = "_draft_"


def draft_path(name: str, directory: Path, suffix: str = ".yaml") -> Path:
    return directory / f"{DRAFT_PREFIX}{name}{suffix}"


def promoted_path(name: str, directory: Path, suffix: str = ".yaml") -> Path:
    return directory / f"{name}{suffix}"


def list_drafts(directory: Path) -> list[Path]:
    return sorted(directory.glob(f"{DRAFT_PREFIX}*.yaml"))


def draft_name(path: Path) -> str:
    """`_draft_foo.yaml` -> `foo`."""
    stem = path.stem
    return stem[len(DRAFT_PREFIX):] if stem.startswith(DRAFT_PREFIX) else stem


@dataclass
class Promotion:
    """One draft's path to becoming live.

    `revalidate` re-runs the real checks against the *file's current text*, not
    against whatever was in memory when it was generated. That matters: the
    entire point of the review step is that a human edits the file, and
    promoting on the basis of the pre-edit validation would wave through
    exactly the changes review exists to catch.
    """

    draft: Path
    target: Path
    revalidate: Callable[[str], LintReport]

    def check(self) -> LintReport:
        if not self.draft.is_file():
            return LintReport(watch_id=self.draft.name, diagnostics=[
                Diagnostic(rule="promote", severity="error",
                           message=f"no draft at {self.draft}")])

        text = self.draft.read_text(encoding="utf-8")
        report = self.revalidate(text)

        for line in unresolved_todos(text):
            report.diagnostics.append(Diagnostic(
                rule="todo", severity="error",
                message=f"unresolved: {line}"))

        if self.target.exists():
            report.diagnostics.append(Diagnostic(
                rule="promote", severity="error",
                message=f"{self.target.name} already exists; promoting would overwrite it"))

        return report

    def apply(self) -> Path:
        """Rename the draft into place. Caller must have checked first.

        `os.replace` is atomic on both POSIX and Windows, so an interrupted
        promotion leaves either the draft or the promoted file — never a
        half-written watch that the runner would happily pick up.
        """
        report = self.check()
        if not report.ok:
            raise PromotionRefused(report)
        os.replace(self.draft, self.target)
        return self.target


class PromotionRefused(RuntimeError):
    def __init__(self, report: LintReport) -> None:
        self.report = report
        super().__init__(f"{len(report.errors)} error(s) block promotion")


# --------------------------------------------------------------------------
# Watches
# --------------------------------------------------------------------------


def watch_draft_path(watch_id: str) -> Path:
    return draft_path(watch_id, WATCHES_DIR)


def write_watch_draft(watch_id: str, text: str) -> Path:
    """Write a rendered draft. Never overwrites a promoted watch, because the
    draft name cannot collide with one by construction."""
    WATCHES_DIR.mkdir(parents=True, exist_ok=True)
    path = watch_draft_path(watch_id)
    path.write_text(text, encoding="utf-8")
    return path


def watch_promotion(watch_id: str) -> Promotion:
    from .service import revalidate_watch_text

    return Promotion(
        draft=watch_draft_path(watch_id),
        target=promoted_path(watch_id, WATCHES_DIR),
        revalidate=revalidate_watch_text,
    )
