"""Prompt registry.

Each agent prompt is one file under ``prompts/<name>.json`` — versioned data,
not code, and split one-file-per-prompt so a single prompt can be read or
diffed without the rest. Shared fragments (``result_marker``,
``sandbox_contract``) live in ``_shared.json`` alongside them. Placeholders use
``{{name}}`` (double braces), chosen so literal JSON braces inside prompt text
(the AID_RESULT example line) never collide with substitution.

Two substitution passes:
* **load time** — shared fragments and per-prompt constants
  (``max_iterations``) are baked into the system text once, when the registry
  is first read.
* **render time** — run-specific values fill the user template. Any token left
  unresolved raises, so a renamed placeholder fails at the node that used it,
  not as silent literal text in a model prompt.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

_SHARED_PATH = Path(__file__).parent / "_shared.json"
_PROMPTS_DIR = Path(__file__).parent / "prompts"
_TOKEN_RE = re.compile(r"\{\{([a-z_]+)\}\}")


def _sub(text: str, mapping: dict[str, str], *, partial: bool) -> str:
    """Replace {{tokens}} from mapping. partial=True leaves unknown tokens for
    a later pass; partial=False raises on anything unresolved."""

    def repl(match: re.Match[str]) -> str:
        key = match.group(1)
        if key in mapping:
            return mapping[key]
        if partial:
            return match.group(0)
        raise KeyError(f"prompt placeholder '{{{{{key}}}}}' was never provided")

    return _TOKEN_RE.sub(repl, text)


@dataclass(frozen=True)
class Prompt:
    name: str
    purpose: str
    system: str
    _user_template: str
    _correction_template: str | None
    max_iterations: int | None

    def render_user(self, **values: Any) -> str:
        """Fill the user template. `correction` defaults to empty — pass
        `errors=[...]` instead to render the correction block."""
        errors = values.pop("errors", None)
        mapping = {k: str(v) for k, v in values.items()}
        if "correction" not in mapping:
            mapping["correction"] = self.render_correction(errors) if errors else ""
        return _sub(self._user_template, mapping, partial=False).strip() + "\n"

    def render_correction(self, errors: list[str] | None) -> str:
        if not errors or not self._correction_template:
            return ""
        bullets = "\n".join(f"- {e}" for e in errors)
        return _sub(self._correction_template, {"errors": bullets}, partial=False)


@lru_cache(maxsize=1)
def _registry() -> dict[str, Prompt]:
    shared_raw = json.loads(_SHARED_PATH.read_text(encoding="utf-8"))["shared"]
    # sandbox_contract itself references {{result_marker}}; resolve shared
    # fragments against each other first.
    shared: dict[str, str] = {}
    for key, value in shared_raw.items():
        text = "\n".join(value) if isinstance(value, list) else str(value)
        shared[key] = _sub(text, {k: v for k, v in shared.items()}, partial=True)
    shared = {k: _sub(v, shared, partial=True) for k, v in shared.items()}

    registry: dict[str, Prompt] = {}
    for path in sorted(_PROMPTS_DIR.glob("*.json")):
        name = path.stem
        spec = json.loads(path.read_text(encoding="utf-8"))
        constants = dict(shared)
        if spec.get("max_iterations") is not None:
            constants["max_iterations"] = str(spec["max_iterations"])
        system = _sub("\n".join(spec["system"]), constants, partial=True)

        leftover = sorted(set(_TOKEN_RE.findall(system)))
        if leftover:
            raise ValueError(f"prompt '{name}' system text has unresolved tokens: {leftover}")

        registry[name] = Prompt(
            name=name,
            purpose=spec.get("purpose", ""),
            system=system,
            _user_template="\n".join(spec["user"]),
            _correction_template=("\n".join(spec["correction"]) if spec.get("correction") else None),
            max_iterations=spec.get("max_iterations"),
        )
    return registry


def get_prompt(name: str) -> Prompt:
    registry = _registry()
    if name not in registry:
        raise KeyError(f"unknown prompt '{name}'; available: {sorted(registry)}")
    return registry[name]


def result_marker() -> str:
    """Single source of truth for the marker scripts must print; the invariant
    parser reads the same value."""
    data = json.loads(_SHARED_PATH.read_text(encoding="utf-8"))
    return data["shared"]["result_marker"]
