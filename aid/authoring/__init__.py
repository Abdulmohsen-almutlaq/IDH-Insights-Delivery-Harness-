"""Watch authoring: propose, validate, review, promote.

The model proposes and deterministic code disposes — the same split the rest of
the pipeline runs on. A model may draft a watch; only the rule chain in
`rules.py` decides whether it can run, and only a human rename makes it live.

    from aid.authoring import lint_all, validate, DraftWatch

Layout:
    models.py     DraftWatch (a proposal), AuthoringContext, Diagnostic
    rules.py      the rule chain — one registry, applied to drafts and to
                  hand-written watches alike
    render.py     draft -> annotated YAML carrying PROVEN/GUESSED labels
    lifecycle.py  the draft -> promoted rename, gated by re-validation
    service.py    the façade the CLI uses
    suggest.py    catalog -> clickable proposals, no model and no database
"""

from .generate import (
    AuthoringOutcome,
    TableSelection,
    author_watch,
    draft_watch,
    select_tables,
)
from .lifecycle import (
    Promotion,
    PromotionRefused,
    draft_name,
    list_drafts,
    watch_draft_path,
    watch_promotion,
    write_watch_draft,
)
from .models import (
    TODO_MARKER,
    AuthoringContext,
    Diagnostic,
    DraftWatch,
    LintReport,
)
from .render import render_watch_yaml
from .rules import registered_rules, unresolved_todos, validate, validate_rendered
from .loop import (
    LoopOutcome,
    ThresholdProposal,
    author_from_suggestion,
    ground_thresholds,
    provenance_for,
    verify_thresholds,
)
from .probe import MeasureProbe, Percentiles, probe_measure
from .service import lint_all, lint_watch_file, revalidate_watch_text, watch_ids
from .suggest import HORIZONS, Horizon, Suggestion, horizon, suggest

__all__ = [
    "HORIZONS",
    "TODO_MARKER",
    "AuthoringContext",
    "AuthoringOutcome",
    "Diagnostic",
    "DraftWatch",
    "ThresholdProposal",
    "Horizon",
    "LintReport",
    "LoopOutcome",
    "MeasureProbe",
    "Percentiles",
    "author_from_suggestion",
    "ground_thresholds",
    "probe_measure",
    "provenance_for",
    "verify_thresholds",
    "Promotion",
    "PromotionRefused",
    "Suggestion",
    "TableSelection",
    "author_watch",
    "horizon",
    "suggest",
    "draft_name",
    "draft_watch",
    "list_drafts",
    "lint_all",
    "select_tables",
    "lint_watch_file",
    "registered_rules",
    "render_watch_yaml",
    "revalidate_watch_text",
    "unresolved_todos",
    "validate",
    "validate_rendered",
    "watch_draft_path",
    "watch_ids",
    "watch_promotion",
    "write_watch_draft",
]
