"""Context-window logging.

Every call to a model is recorded: what went into the context window, broken
down by component, and what came back. Two outputs —
`runs/<run_id>/context_log.jsonl` for machine analysis, and a rendered table
for reading.

Token counts come from the provider's `usage` field when a real API answered.
Without one they are estimated from character count, and every estimated figure
is marked `~` so a cost baseline is never quietly built on a guess.
"""

from __future__ import annotations

import json
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

# Rough chars-per-token for English prose mixed with Python and JSON. Only used
# when the provider gave us nothing better.
CHARS_PER_TOKEN = 3.7

# USD per 1M tokens. Published prices, recorded here so a run reports what it
# cost rather than leaving that to be reconstructed from a dashboard.
#
# These go stale — DeepSeek has announced a significant increase — so treat the
# figure as an order-of-magnitude baseline, not an invoice. Unknown models
# report tokens only.
PRICING: dict[str, dict[str, float]] = {
    "deepseek-v4-flash": {"input": 0.14, "cached_input": 0.0028, "output": 0.28},
    "deepseek-v4-pro":   {"input": 0.435, "cached_input": 0.003625, "output": 0.87},
}


def estimate_tokens(text: str) -> int:
    return int(len(text) / CHARS_PER_TOKEN) if text else 0


def price_for(model: str) -> dict[str, float] | None:
    """Longest-prefix match so a dated snapshot id still resolves."""
    if model in PRICING:
        return PRICING[model]
    matches = [k for k in PRICING if model.startswith(k)]
    return PRICING[max(matches, key=len)] if matches else None


@dataclass
class ContextComponent:
    """One addressable piece of a context window."""

    name: str
    chars: int
    est_tokens: int
    preview: str = ""


@dataclass
class LlmCall:
    seq: int
    node: str
    model: str
    kind: str                       # "structured" | "loop-turn"
    components: list[ContextComponent] = field(default_factory=list)
    context_chars: int = 0
    context_est_tokens: int = 0
    input_tokens: int | None = None   # real, from provider usage
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    stop_reason: str | None = None
    tools_offered: list[str] = field(default_factory=list)
    tool_calls: list[str] = field(default_factory=list)
    duration_s: float = 0.0
    estimated: bool = True

    @property
    def effective_input(self) -> int:
        return self.input_tokens if self.input_tokens is not None else self.context_est_tokens

    @property
    def effective_output(self) -> int:
        return self.output_tokens if self.output_tokens is not None else 0

    @property
    def cost_usd(self) -> float | None:
        """None when the model has no published price in PRICING."""
        rates = price_for(self.model)
        if rates is None:
            return None
        cached = self.cache_read_tokens or 0
        fresh = max(self.effective_input - cached, 0)
        return (fresh * rates["input"]
                + cached * rates["cached_input"]
                + self.effective_output * rates["output"]) / 1_000_000


def _safe_print(text: str) -> None:
    """Echo progress without letting the console's encoding kill the run.

    The JSONL log is written as UTF-8 and is the record that matters. The
    console copy is a convenience, and on Windows it is written to a cp1252
    stream — so a box-drawing character or an em-dash in a rendered line raises
    UnicodeEncodeError. Under the CLI that is an ugly traceback; under the HTTP
    job runner it killed a run that had already done its work.

    Nothing observable about the run should depend on whether the terminal can
    draw a character.
    """
    try:
        print(text, flush=True)
    except UnicodeEncodeError:
        encoding = getattr(sys.stdout, "encoding", None) or "ascii"
        print(text.encode(encoding, errors="replace").decode(encoding), flush=True)
    except Exception:                                  # noqa: BLE001
        pass


class ContextLogger:
    """Collects LlmCall records for one run."""

    def __init__(self, run_dir: Path, echo: bool = True,
                 on_node: Callable[[str], None] | None = None):
        self.run_dir = Path(run_dir)
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.run_dir / "context_log.jsonl"
        self.calls: list[LlmCall] = []
        self.echo = echo
        self._seq = 0
        self._node = "unknown"
        # Somebody watching the run from outside this thread — the HTTP job
        # registry, so a browser can be told what is happening instead of being
        # shown a spinner for four minutes. Optional and inert by default: the
        # CLI passes nothing and behaves exactly as before.
        self._on_node = on_node

    def set_node(self, node: str) -> None:
        """Which graph node is about to make calls. Cheap ambient context —
        the LlmClient port has no node parameter and should not grow one."""
        self._node = node
        if self._on_node is not None:
            try:
                self._on_node(node)
            except Exception:                          # noqa: BLE001
                # A progress display must never be able to fail a run. This is
                # the one place a UI concern touches the pipeline, so it is the
                # one place that has to be unable to break it.
                pass

    # -- recording ---------------------------------------------------------

    def start(self, kind: str, model: str, parts: dict[str, str],
              tools: list[str] | None = None) -> LlmCall:
        self._seq += 1
        components = [
            ContextComponent(name=name, chars=len(text), est_tokens=estimate_tokens(text),
                             preview=_first_line(text))
            for name, text in parts.items() if text
        ]
        call = LlmCall(
            seq=self._seq, node=self._node, model=model, kind=kind,
            components=components,
            context_chars=sum(c.chars for c in components),
            context_est_tokens=sum(c.est_tokens for c in components),
            tools_offered=tools or [],
        )
        call._started = time.perf_counter()  # type: ignore[attr-defined]
        return call

    def finish(self, call: LlmCall, *, usage: Any = None, stop_reason: str | None = None,
               tool_calls: list[str] | None = None) -> None:
        call.duration_s = round(time.perf_counter() - getattr(call, "_started", time.perf_counter()), 3)
        call.stop_reason = stop_reason
        call.tool_calls = tool_calls or []

        if usage is not None:
            call.input_tokens = _usage_field(usage, "input_tokens", "prompt_tokens")
            call.output_tokens = _usage_field(usage, "output_tokens", "completion_tokens")
            call.cache_read_tokens = _usage_field(usage, "cache_read_input_tokens", None)
            call.estimated = call.input_tokens is None

        self.calls.append(call)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(_serialize(call), default=str) + "\n")
        if self.echo:
            _safe_print(self.render_call(call))

    # -- rendering ---------------------------------------------------------

    def render_call(self, call: LlmCall) -> str:
        mark = "~" if call.estimated else " "
        head = (f"  [{call.seq:>2}] {call.node:<18} {call.kind:<11} "
                f"in {mark}{call.effective_input:>7,}  out {mark}{call.effective_output:>6,}  "
                f"{call.duration_s:>6.2f}s")
        lines = [head]
        for c in call.components:
            share = (c.est_tokens / call.context_est_tokens * 100) if call.context_est_tokens else 0
            lines.append(f"       ├─ {c.name:<22} {c.chars:>8,} ch  ~{c.est_tokens:>6,} tok  "
                         f"{share:>4.0f}%   {c.preview}")
        if call.tools_offered:
            lines.append(f"       └─ tools: {', '.join(call.tools_offered)}"
                         + (f"  ->  called: {', '.join(call.tool_calls)}" if call.tool_calls else ""))
        return "\n".join(lines)

    def summary(self) -> str:
        if not self.calls:
            return "No model calls."

        total_in = sum(c.effective_input for c in self.calls)
        total_out = sum(c.effective_output for c in self.calls)
        total_cached = sum(c.cache_read_tokens or 0 for c in self.calls)
        peak = max(c.effective_input for c in self.calls)
        any_estimated = any(c.estimated for c in self.calls)

        by_node: dict[str, list[float]] = {}
        for c in self.calls:
            entry = by_node.setdefault(c.node, [0, 0, 0, 0.0])
            entry[0] += 1
            entry[1] += c.effective_input
            entry[2] += c.effective_output
            entry[3] += c.cost_usd or 0.0

        costs = [c.cost_usd for c in self.calls]
        priced = all(x is not None for x in costs)
        total_cost = sum(x for x in costs if x is not None)

        width = 78
        header = f" {'node':<20}{'calls':>6}{'in tokens':>13}{'out tokens':>12}"
        if priced:
            header += f"{'cost USD':>15}"
        lines = ["", "=" * width, " CONTEXT WINDOW LOG".ljust(width), "=" * width,
                 header, "-" * width]
        for node, (n, tin, tout, cost) in by_node.items():
            row = f" {node:<20}{int(n):>6}{int(tin):>13,}{int(tout):>12,}"
            if priced:
                row += f"{cost:>15.6f}"
            lines.append(row)
        total_row = f" {'TOTAL':<20}{len(self.calls):>6}{total_in:>13,}{total_out:>12,}"
        if priced:
            total_row += f"{total_cost:>15.6f}"
        lines += ["-" * width, total_row, "",
                  f" peak single context : {peak:,} tokens",
                  f" avg context / call  : {total_in // len(self.calls):,} tokens"]
        if total_cached:
            share = total_cached / total_in * 100 if total_in else 0
            lines.append(f" cache hits          : {total_cached:,} tokens ({share:.0f}% of input)")
        if priced:
            model = self.calls[0].model
            lines += [f" model               : {model}",
                      f" cost this run       : ${total_cost:.6f}",
                      f" projected daily     : ${total_cost * 24:.4f} (hourly schedule)"]
        if any_estimated:
            lines += ["",
                      " NOTE: figures marked ~ are estimated from character count",
                      f"       ({CHARS_PER_TOKEN} chars/token). No provider usage data was",
                      "       returned, so do not treat these as a cost baseline."]
        lines.append("=" * width)
        return "\n".join(lines)

    def write_summary(self) -> Path:
        path = self.run_dir / "context_summary.txt"
        path.write_text(self.summary(), encoding="utf-8")
        return path


# --------------------------------------------------------------------------


def _first_line(text: str, limit: int = 54) -> str:
    line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    return line[:limit] + ("..." if len(line) > limit else "")


def _usage_field(usage: Any, *names: str | None) -> int | None:
    for name in names:
        if not name:
            continue
        value = getattr(usage, name, None)
        if value is None and isinstance(usage, dict):
            value = usage.get(name)
        if value is not None:
            return int(value)
    return None


def _serialize(call: LlmCall) -> dict[str, Any]:
    data = asdict(call)
    data.pop("_started", None)
    data["effective_input"] = call.effective_input
    data["effective_output"] = call.effective_output
    return data
