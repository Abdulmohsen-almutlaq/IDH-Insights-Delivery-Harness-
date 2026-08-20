"""This tool ships to any project, so nothing it SENDS may name one project's data.

`aid/cli.py` states the rule in its module docstring and `check()` repeats it,
but a rule stated only in prose is a rule the next edit breaks. The failure is
invisible when it happens: every prompt still renders, every test still passes,
and the tool quietly reasons about one customer's schema as though it were
another's.

**What is enforced here, and why only this.** Two things actually reach a
customer's deployment and change what it does:

* **Model-facing text** — `aid/prompts/prompts/*.json` and the skill files. A
  domain example in there is read by the model as context about the database
  in front of it, and a model told the wrong domain guesses worse on every
  field.
* **Per-database artifact paths** — anything describing ONE database has to go
  through `aid/workspace.py`. A fixed path inside the package ships the first
  project's catalog, semantics or orientation note to every project after it.

Python comments citing a real motivating case — "`payment_installments` is the
motivating case: 24 distinct integers over 103k rows" — are deliberately NOT
covered. They document why a rule exists, they are not sent anywhere, and
stripping them would make the codebase harder to understand to satisfy a rule
about behaviour they do not affect.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
PACKAGE = REPO / "aid"

# A table name, or a dimension only one dataset has. Kept narrow on purpose:
# "revenue", "price" and "orders" are legitimate generic illustrations of a
# measure and a fact table, and the existing prompts use them that way.
FORBIDDEN = re.compile(
    r"\bolist\w*|\bcustomer_state\b|\bpayment_installments\b"
    r"|\bseller_zip_code_prefix\b|\bproduct_photos_qty\b|\bgeolocation_l(at|ng)\b",
    re.IGNORECASE)


def _model_facing() -> list[Path]:
    """Every file whose text is sent to a model as context."""
    return sorted(PACKAGE.glob("skills/**/*.md")) + sorted(
        PACKAGE.glob("prompts/prompts/*.json"))


@pytest.mark.parametrize("path", _model_facing(), ids=lambda p: str(p.relative_to(REPO)))
def test_no_model_facing_text_names_one_projects_data(path: Path):
    hits = FORBIDDEN.findall(path.read_text(encoding="utf-8"))
    assert not hits, (
        f"{path.relative_to(REPO)} names a specific dataset: {sorted(set(hits))}. "
        f"A model reads this as context about whatever database it is pointed at, "
        f"so the example must be structural ('a small-range integer column'), "
        f"never domain-specific."
    )


def test_every_prompt_renders_without_assuming_a_domain():
    """A prompt that hardcodes a schema still renders — which is exactly why
    this needs a check rather than being caught by a broken run."""
    for path in sorted(PACKAGE.glob("prompts/prompts/*.json")):
        spec = json.loads(path.read_text(encoding="utf-8"))
        text = "\n".join(spec["system"]) + "\n".join(spec["user"])
        hits = FORBIDDEN.findall(text)
        assert not hits, f"prompt {path.stem!r} names a specific dataset: {sorted(set(hits))}"


# --------------------------------------------------------------------------
# per-database artifacts
# --------------------------------------------------------------------------


def test_no_per_database_artifact_is_written_inside_the_package():
    from aid import workspace

    for name, path in workspace.all_paths("acme").items():
        assert "acme" in path.parts, (
            f"{name} resolves to {path}, which is not scoped to the profile. An "
            f"artifact describing one database must never live inside the package.")


def test_the_workspace_knows_about_every_per_database_artifact():
    """An artifact added without registering it here gets no directory from
    `ensure`, and its first write lands somewhere nobody looks — which is how
    the overview ended up inside the package."""
    from aid import workspace

    assert set(workspace.all_paths()) == {
        "runs", "watches", "semantics", "catalog", "overview"}


def test_the_package_ships_no_database_specific_data_file():
    """Per-database files may EXIST under `aid/data/` — with no `--profile`,
    that is where the default workspace resolves — but they must never be
    tracked. A committed one means a fresh clone pointed at a different
    database starts with another project's tables already described.

    Checked against git rather than the filesystem, because the filesystem
    cannot tell a local default-workspace write from a file that ships.
    """
    import subprocess

    tracked = subprocess.run(
        ["git", "ls-files", "aid/data/semantics", "aid/data/overview.yaml"],
        cwd=REPO, capture_output=True, text=True, timeout=30).stdout.split()

    assert tracked == [], (
        f"{tracked} are tracked by git. These describe one customer's schema, "
        f"not the project — the same reason `catalog/` is ignored.")
