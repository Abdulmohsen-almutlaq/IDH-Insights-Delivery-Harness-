"""EDA skills — a methodology as a file, not as code.

A skill is one markdown file with YAML frontmatter, in the same shape Claude
Code uses: a `SKILL.md` with `name`, `description` and whatever else the loader
cares about, then the method itself as prose.

    aid/skills/eda/univariate/SKILL.md

Why a file and not another block in `prompts.json`: the prompt is the *contract*
— the role, the sandbox rules, the output format, the tokens that must resolve.
The method is the *judgement* — what a competent analyst actually does at this
stage, and the part that gets argued about, revised, and tuned per deployment.
Those change at different rates and by different people. A new EDA methodology
should be a directory someone drops in, reviewed as prose, with no Python
touched and no JSON re-indented.

Three things live in the frontmatter that are not decoration:

* `stage` orders the pipeline, so the graph reads its sequence from the skills
  rather than hard-coding it twice.
* `requires` is the **precondition**, and it is what makes skipping a stage
  deterministic. `requires: [time_column]` means a dataset with no time axis
  never pays for the temporal pass. The check is code reading the profile and
  the semantics contract, never a model deciding it has seen enough.
* `max_iterations` is the stage's script budget, next to the method that spends
  it, because the two are only meaningful together.

A skill cannot grant a capability. It is text appended to a user message: it
says what to look for, never what the agent is allowed to run. Tools, gates and
invariants stay in Python, where they cannot be edited by whoever edits the
method.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

SKILLS_DIR = Path(__file__).parent
EDA_DIR = SKILLS_DIR / "eda"

_FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n(.*)\Z", re.DOTALL)

# Preconditions a skill may declare in `requires`. Closed set on purpose: a
# typo in frontmatter must fail loudly at load, not silently disable the gate
# and let the stage run every time. That failure mode is invisible — the
# pipeline still works, it just quietly stops optimizing.
KNOWN_REQUIREMENTS = {
    "time_column",       # the semantics contract names a time axis
    "two_measures",      # at least two numeric columns, or there is nothing to relate
    "dimensions",        # the watch declares at least one reporting dimension
    "findings",          # at least one finding exists to work on
    "repeated_entity",   # some column value recurs across rows — there is an
                          # entity to compare repeat-vs-one-time behavior for
}


class SkillError(RuntimeError):
    """A skill file that cannot be trusted to mean what it says."""


@dataclass(frozen=True)
class Skill:
    """One methodology, loaded from disk."""

    name: str
    description: str
    stage: int
    requires: tuple[str, ...]
    max_iterations: int | None
    body: str
    path: Path

    def satisfied_by(self, context: dict[str, bool]) -> tuple[bool, str]:
        """Does this dataset justify running the stage at all?

        Returns the verdict and, when it is no, the reason — which is written
        into the run's observations. A stage that was skipped and a stage that
        found nothing look identical in a brief otherwise, and they are not the
        same thing.
        """
        missing = [r for r in self.requires if not context.get(r, False)]
        if missing:
            return False, f"skipped {self.name}: dataset lacks {', '.join(missing)}"
        return True, ""


def _parse(text: str, path: Path) -> Skill:
    match = _FRONTMATTER_RE.match(text)
    if not match:
        raise SkillError(f"{path}: no YAML frontmatter. A skill starts with a '---' block.")

    try:
        meta = yaml.safe_load(match.group(1)) or {}
    except yaml.YAMLError as exc:
        raise SkillError(f"{path}: frontmatter is not valid YAML: {exc}") from None
    if not isinstance(meta, dict):
        raise SkillError(f"{path}: frontmatter must be a mapping, got {type(meta).__name__}")

    for field in ("name", "description", "stage"):
        if field not in meta:
            raise SkillError(f"{path}: frontmatter is missing required field '{field}'")

    requires = meta.get("requires") or []
    if isinstance(requires, str):
        requires = [requires]
    unknown = sorted(set(requires) - KNOWN_REQUIREMENTS)
    if unknown:
        raise SkillError(
            f"{path}: unknown requirement(s) {unknown}. Known: {sorted(KNOWN_REQUIREMENTS)}. "
            f"An unrecognised requirement would never be satisfied and would disable this "
            f"stage permanently, so this is an error rather than a warning."
        )

    body = match.group(2).strip()
    if not body:
        raise SkillError(f"{path}: frontmatter but no method. The body is the skill.")

    return Skill(
        name=str(meta["name"]),
        description=str(meta["description"]),
        stage=int(meta["stage"]),
        requires=tuple(requires),
        max_iterations=meta.get("max_iterations"),
        body=body,
        path=path,
    )


@lru_cache(maxsize=1)
def _registry() -> dict[str, Skill]:
    skills: dict[str, Skill] = {}
    for skill_md in sorted(EDA_DIR.glob("*/SKILL.md")):
        skill = _parse(skill_md.read_text(encoding="utf-8"), skill_md)
        if skill.name in skills:
            raise SkillError(f"{skill_md}: duplicate skill name '{skill.name}'")
        skills[skill.name] = skill
    return skills


def get_skill(name: str) -> Skill:
    registry = _registry()
    if name not in registry:
        raise KeyError(f"unknown skill '{name}'; available: {sorted(registry)}")
    return registry[name]


def eda_pipeline() -> list[Skill]:
    """The exploratory stages, in the order their frontmatter declares."""
    return sorted((s for s in _registry().values() if s.stage > 0),
                  key=lambda s: s.stage)


def requirement_context(state: Any) -> dict[str, bool]:
    """Evaluate every known precondition against the run, once.

    Deterministic and model-free by construction — it reads the semantics
    contract the gate already verified, the profile the harness computed, and
    the watch the human wrote. Nothing here asks an agent whether it thinks a
    stage is needed.
    """
    semantics = state.get("semantics")
    profile = state.get("profile") or {}
    watch = state.get("watch")
    columns = profile.get("columns") or {}

    # "Numeric" from the attested profile's own dtype strings rather than a
    # second polars import: the profile is already the agreed description of
    # this extract, and deriving it twice is how two answers appear.
    numeric = [
        name for name, meta in columns.items()
        if any(tag in str(meta.get("dtype", "")).lower()
               for tag in ("int", "float", "decimal"))
    ]

    row_count = profile.get("row_count") or 0
    # A value that recurs (n_unique < row_count) is an entity with more than one
    # observation — the precondition for asking how it behaves ACROSS its rows,
    # as opposed to how one row compares to another. n_unique > 1 excludes a
    # constant column, which recurs by definition but has no behavior to split.
    repeated_entity = bool(row_count) and any(
        1 < (meta.get("n_unique") or 0) < row_count for meta in columns.values()
    )

    return {
        "time_column": bool(semantics is not None and getattr(semantics, "time_column", None)),
        "two_measures": len(numeric) >= 2,
        "dimensions": bool(watch is not None and getattr(watch, "dimensions", None)),
        "findings": bool(state.get("findings")),
        "repeated_entity": repeated_entity,
    }
