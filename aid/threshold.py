"""Recommending a threshold from data that actually exists.

The absolute threshold is the one number in a watch a model cannot know, because it
depends on the scale of the data rather than on anything readable in a schema.
Left to a model it gets guessed, and a guessed threshold is how
`customers_revenue_by_state` ended up with `min_amount: 100` — a
threshold a Brazilian state clears on a quiet afternoon, which means that watch
would report every week forever.

So this module does not guess. It reads a **previous run's extract**, which is
the analysis at exactly the grain the findings are made at, and measures the
distribution of the thing being watched. A recommendation derived that way is
labelled `measured` and carries the numbers it came from. When no extract
exists the answer is `unmeasurable`, stated plainly — an honest "run it once
and ask me again" beats a confident number with nothing behind it.

The rule, in one line:

    absolute threshold = relative threshold x (25th percentile of group totals)

which reads as: **a group at the 25th percentile has to move by the full
relative threshold before it counts.** Anything smaller than that group needs a
proportionally larger swing to clear the bar, which is precisely the job the
absolute threshold exists to do.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from aid.contracts import Watch

from aid import workspace

# Resolved centrally: this module used to declare `Path("runs")`, relative to
# the working directory, so every caller running from anywhere but the repo
# root silently found no previous extract and recommended nothing.
RUNS_DIR = workspace.runs_dir()

# Where the recommendation sits in the group distribution. Low enough that most
# groups stay in scope, high enough to drop the long tail of tiny ones that
# generate the repeat noise.
PERCENTILE = 0.25

Basis = Literal["measured", "unmeasurable"]


@dataclass
class ThresholdRecommendation:
    """A proposed absolute threshold for one measure, and what it rests on."""

    metric: str
    column: str
    unit: str = ""
    basis: Basis = "unmeasurable"
    current: float | None = None
    recommended: float | None = None
    relative: float = 0.0
    explain: str = ""
    groups: int = 0
    percentiles: dict[str, float] = field(default_factory=dict)
    source_run: str | None = None

    @property
    def changed(self) -> bool:
        """Whether accepting this would actually move the threshold.

        A recommendation identical to the current value is not a decision worth
        putting in front of anybody.
        """
        if self.recommended is None or self.current is None:
            return False
        return not math.isclose(self.recommended, self.current, rel_tol=0.05)

    def public(self) -> dict[str, Any]:
        return {
            "metric": self.metric,
            "column": self.column,
            "unit": self.unit,
            "basis": self.basis,
            "current": self.current,
            "recommended": self.recommended,
            "relative": self.relative,
            "explain": self.explain,
            "groups": self.groups,
            "percentiles": self.percentiles,
            "source_run": self.source_run,
            "changed": self.changed,
        }


# --------------------------------------------------------------------------
# units
# --------------------------------------------------------------------------


def resolve_unit(watch: Watch, metric: str) -> str:
    """The measure's unit, followed through the control total's provenance.

    `column` is the extract's name for it and is whatever the author chose;
    the unit is a property of the SOURCE column, in the source table's
    semantics. That is the same rename the additivity gate has to see through,
    and the same reason `source_column` exists.
    """
    from aid.data import load_semantics

    for total in watch.control_totals:
        if total.metric != metric:
            continue
        traced = total.traces_to()
        if traced is None:
            return ""
        dataset, source_column = traced
        try:
            semantics = load_semantics(dataset) or {}
        except FileNotFoundError:
            return ""
        # Generated files write `columns:`, the older hand-written ones write
        # `measures:`. Both are live on disk, so both are read.
        for section in ("columns", "measures"):
            entry = (semantics.get(section) or {}).get(source_column)
            if isinstance(entry, dict) and entry.get("unit"):
                return str(entry["unit"])
    return ""


def round_sig(value: float, digits: int = 2) -> float:
    """Round to significant figures, then to something a person would type.

    A threshold of 4,983.2 is a rounding artifact pretending to be a decision. The
    number is a judgement call about scale, so it should look like one.
    """
    if value == 0 or not math.isfinite(value):
        return 0.0
    magnitude = math.floor(math.log10(abs(value)))
    factor = 10 ** (magnitude - digits + 1)
    rounded = round(value / factor) * factor
    return float(round(rounded, max(0, -int(magnitude - digits + 1))))


def fmt(value: float | None) -> str:
    """Render a threshold the way it will be stored.

    Used for every number in an explanation so the prose and the value a
    reviewer is accepting cannot disagree — printing "move 2" beside a stored
    `1.5` is a small lie that makes the whole recommendation harder to trust.
    """
    if value is None:
        return "—"
    return f"{value:,.0f}" if abs(value) >= 10 or value == int(value) else f"{value:,.1f}"


# --------------------------------------------------------------------------
# measuring
# --------------------------------------------------------------------------


def latest_extract(watch_id: str, runs_dir: Path | None = None) -> Path | None:
    """The most recent run of this watch that produced an extract."""
    base = runs_dir or RUNS_DIR
    if not base.is_dir():
        return None
    candidates = sorted(
        (d for d in base.iterdir()
         if d.is_dir() and d.name.startswith(f"{watch_id}__") and (d / "extract.parquet").exists()),
        key=lambda d: d.name,
    )
    return candidates[-1] / "extract.parquet" if candidates else None


def _measure_columns(watch: Watch, columns: dict[str, Any]) -> list[tuple[str, str]]:
    """(metric, column) pairs worth recommending a threshold for.

    Control totals first, because those are the measures the watch already
    names. Then any other numeric output column that is not a dimension or the
    time axis — `customer_count` is exactly that case, and it is the one the
    single shared threshold was silently mis-gating.
    """
    import polars as pl

    pairs: list[tuple[str, str]] = []
    seen: set[str] = set()
    for total in watch.control_totals:
        if total.column in columns and total.column not in seen:
            pairs.append((total.metric, total.column))
            seen.add(total.column)

    dimensions = set(watch.dimensions)
    for name, dtype in columns.items():
        if name in seen or name in dimensions or dtype == pl.String or not dtype.is_numeric():
            continue
        pairs.append((name, name))
        seen.add(name)
    return pairs


def _group_keys(watch: Watch, columns: dict[str, Any]) -> list[str]:
    """Dimensions plus the time axis, restricted to what the extract has.

    Grouping by the time axis as well as the dimensions is deliberate: findings
    compare one period against a baseline, so a "group" is a state-month, not a
    state. Summing a state across two years and setting a threshold from that would
    overstate the scale by roughly the number of periods.
    """
    import polars as pl

    keys = [d for d in watch.dimensions if d in columns]
    keys += [name for name, dtype in columns.items()
             if dtype in (pl.Date, pl.Datetime) and name not in keys]
    return keys


def recommend_thresholds(watch: Watch, runs_dir: Path | None = None) -> list[ThresholdRecommendation]:
    """One recommendation per measure this watch reports."""
    import polars as pl

    relative = watch.threshold.min_percent_change
    extract = latest_extract(watch.id, runs_dir)

    if extract is None:
        # Still enumerate the measures. "We cannot measure this yet" is a more
        # useful answer per-measure than one blanket silence, and it is what
        # makes the missing second threshold on a two-measure watch visible.
        return [
            ThresholdRecommendation(
                metric=total.metric, column=total.column,
                unit=resolve_unit(watch, total.metric),
                basis="unmeasurable",
                current=watch.threshold.threshold_for(total.metric)[1],
                relative=relative,
                explain="no run of this watch has produced an extract yet, so the scale of "
                        "the data cannot be measured. Run it once and ask again.",
            )
            for total in watch.control_totals
        ]

    frame = pl.read_parquet(extract)
    columns = dict(frame.schema)
    keys = _group_keys(watch, columns)

    out: list[ThresholdRecommendation] = []
    for metric, column in _measure_columns(watch, columns):
        current_rel, current_abs = watch.threshold.threshold_for(metric)
        rec = ThresholdRecommendation(
            metric=metric, column=column,
            unit=resolve_unit(watch, metric),
            current=current_abs, relative=current_rel,
            source_run=extract.parent.name,
        )

        totals = (
            frame.group_by(keys).agg(pl.col(column).sum().alias("_v"))["_v"]
            if keys else frame[column]
        ).drop_nulls()

        if totals.len() == 0:
            rec.explain = f"`{column}` is empty in the last extract; nothing to measure."
            out.append(rec)
            continue

        rec.basis = "measured"
        rec.groups = totals.len()
        rec.percentiles = {
            "p25": float(totals.quantile(0.25) or 0.0),
            "p50": float(totals.quantile(0.50) or 0.0),
            "p90": float(totals.quantile(0.90) or 0.0),
        }
        rec.recommended = round_sig(current_rel * rec.percentiles["p25"])
        unit = f" {rec.unit}" if rec.unit else ""
        rec.explain = (
            f"measured over {rec.groups:,} groups in {extract.parent.name}: a typical group "
            f"holds {fmt(rec.percentiles['p50'])}{unit} and the 25th percentile is "
            f"{fmt(rec.percentiles['p25'])}{unit}. At a {current_rel:.0%} relative threshold, "
            f"that group has to move {fmt(rec.recommended)}{unit} to be material."
        )
        out.append(rec)

    fallback = _fallback_recommendation(watch, out)
    return out + ([fallback] if fallback else [])


# The empty metric name addresses the watch-level threshold rather than an override.
# Same convention `apply_thresholds` uses, so a decision about the fallback travels
# the same path as a decision about a measure.
WATCH_LEVEL = ""


def _fallback_recommendation(watch: Watch, measured: list[ThresholdRecommendation]
                             ) -> ThresholdRecommendation | None:
    """The watch-level threshold, which gates any measure without an override.

    Easy to forget once every named measure has its own threshold: the old value
    sits there looking settled and applies to whatever the model reports next.
    On `customers_revenue_by_state` that was 100 BRL — the number the per-measure
    thresholds were added to replace, still live for anything unnamed.

    Anchored to the first control total, because that is the watch's headline
    measure and the unit an unnamed figure is most likely to be in.
    """
    primary = next((r for r in measured
                    if r.basis == "measured" and r.recommended is not None
                    and any(ct.metric == r.metric for ct in watch.control_totals)), None)
    if primary is None:
        return None

    current = watch.threshold.min_amount
    rec = ThresholdRecommendation(
        metric=WATCH_LEVEL, column="(any measure without its own threshold)",
        unit=primary.unit, basis="measured",
        current=current, recommended=primary.recommended, relative=primary.relative,
        groups=primary.groups, percentiles=primary.percentiles, source_run=primary.source_run,
        explain=f"the fallback threshold, used for any measure with no entry under `per_measure`. "
                f"Anchored to {primary.metric}, this watch's control total.",
    )
    return rec if rec.changed else None


# --------------------------------------------------------------------------
# writing the decision back
# --------------------------------------------------------------------------


_BLOCK_RE = re.compile(r"^threshold:\s*$")


def _existing_per_measure(text: str) -> dict[str, float]:
    """Per-measure thresholds already declared in this file.

    Parsed from the loaded document rather than from the lines being rewritten,
    so it does not depend on the block's formatting.
    """
    import yaml

    try:
        doc = yaml.safe_load(text) or {}
    except yaml.YAMLError:
        return {}

    declared = ((doc.get("threshold") or {}).get("per_measure") or {})
    out: dict[str, float] = {}
    for metric, threshold in declared.items():
        if isinstance(threshold, dict) and threshold.get("min_amount") is not None:
            out[str(metric)] = float(threshold["min_amount"])
    return out


def apply_thresholds(text: str, thresholds: dict[str, float], watch_level: float | None = None) -> str:
    """Rewrite only the `threshold:` block of a watch file.

    Surgical rather than a dump-and-rewrite because everything else in these
    files — the section comments, the provenance notes on each control total —
    is the reason they are reviewable at all, and `yaml.safe_dump` would erase
    all of it. The block is located, replaced, and the rest of the file is
    returned untouched byte for byte.
    """
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if _BLOCK_RE.match(line)), None)
    if start is None:
        raise ValueError("no `threshold:` block in this file")

    end = start + 1
    while end < len(lines) and (not lines[end].strip() or lines[end].startswith((" ", "\t"))):
        end += 1
    # Give back the blank lines the scan swallowed on its way to the next
    # top-level key, so replacing the block does not close the gap between
    # sections and reflow a file nobody asked to reformat.
    trailing = 0
    while end - 1 > start and not lines[end - 1].strip():
        end -= 1
        trailing += 1

    block = ["threshold:"]
    existing = "\n".join(lines[start:end])
    relative = watch_level
    if relative is None:
        found = re.search(r"min_percent_change:\s*([0-9.]+)", existing)
        relative = float(found.group(1)) if found else 0.1
    block.append(f"  min_percent_change: {relative}")

    default = thresholds.get("")
    if default is not None:
        block.append(f"  min_amount: {default}")
    else:
        found = re.search(r"^\s*min_amount:\s*([0-9.]+)", existing, re.M)
        block.append(f"  min_amount: {found.group(1) if found else '0.0'}")

    # Merge with what is already declared rather than replacing it. The caller
    # sends only the thresholds a reviewer approved in this sitting, so a plain
    # overwrite would silently delete every override they approved earlier —
    # approving one measure would un-gate the others.
    per_measure = dict(_existing_per_measure(text))
    per_measure.update({k: v for k, v in thresholds.items() if k})
    if per_measure:
        block.append("")
        block.append("  # Per-measure overrides. The absolute threshold is in the measure's own")
        block.append("  # unit, so a watch reporting two measures needs two of them — one")
        block.append("  # number cannot mean both '100 reais' and '100 customers'.")
        block.append("  per_measure:")
        for metric in sorted(per_measure):
            block.append(f"    {metric}:")
            block.append(f"      min_amount: {per_measure[metric]}")

    return "\n".join(lines[:start] + block + [""] * trailing + lines[end:]).rstrip("\n") + "\n"
