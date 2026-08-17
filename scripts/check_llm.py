"""Preflight the configured model before spending a graph run on it.

    python scripts/check_llm.py

Exercises exactly the two call shapes the graph uses — structured output and a
tool-use loop — because a provider can serve chat happily and still fail on
either of those. Never prints the API key.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pydantic import BaseModel, Field  # noqa: E402

from aid.llm import LlmConfig, make_llm  # noqa: E402
from aid.observability import ContextLogger  # noqa: E402


class Probe(BaseModel):
    """Mirrors the shape of ExtractPlan: strings, a list, an int."""

    answer: str = Field(description="A one-sentence answer.")
    keywords: list[str] = Field(description="Two or three keywords.")
    confidence_bucket: int = Field(description="1, 2 or 3.")


def main() -> int:
    try:
        cfg = LlmConfig.from_env()
    except ValueError as exc:
        print(f"config error: {exc}")
        return 2

    print(f"provider        : {cfg.provider}")
    print(f"model           : {cfg.model}")
    print(f"base_url        : {cfg.base_url or '(sdk default)'}")
    print(f"structured mode : {cfg.structured_mode}")
    print(f"api key         : {'set (' + str(len(cfg.api_key)) + ' chars)' if cfg.api_key else 'MISSING'}")

    if not cfg.api_key and cfg.provider != "local":
        print(f"\nNo API key. Put it in .env as AID_LLM_API_KEY=... for provider '{cfg.provider}'.")
        return 2

    logger = ContextLogger(Path("runs") / "_preflight", echo=True)
    llm = make_llm(cfg, logger=logger)

    print("\n1. structured output ------------------------------------------")
    try:
        result = llm.structured(
            system="You answer concisely and always use the provided schema.",
            user="What is a join fan-out in SQL, and why is it dangerous for revenue reporting?",
            schema=Probe,
        )
        print(f"   OK  answer   : {result.answer[:110]}")
        print(f"       keywords : {result.keywords}")
    except Exception as exc:
        print(f"   FAILED: {type(exc).__name__}: {str(exc)[:400]}")
        if cfg.structured_mode == "json_schema":
            print("   -> try AID_LLM_STRUCTURED_MODE=tools in .env")
        return 1

    print("\n2. tool-use loop ---------------------------------------------")
    calls: list[dict] = []

    def add(a: float, b: float) -> dict:
        calls.append({"a": a, "b": b})
        return {"status": "ok", "sum": a + b}

    tools = [{
        "name": "add",
        "description": "Add two numbers. Use this rather than computing mentally.",
        "input_schema": {
            "type": "object",
            "properties": {"a": {"type": "number"}, "b": {"type": "number"}},
            "required": ["a", "b"],
        },
    }]
    try:
        trail = llm.loop(
            system="You must use the `add` tool for arithmetic. Never compute it yourself.",
            user="What is 13591643.70 plus 617471.64? Use the tool, then state the result.",
            tools=tools, handlers={"add": add}, max_iterations=4,
        )
        if not calls:
            print("   FAILED: the model never called the tool.")
            print("   -> this model cannot drive the agent loop; use deepseek-chat, not -reasoner")
            return 1
        print(f"   OK  tool called {len(calls)}x, returned {calls[-1]['a'] + calls[-1]['b']:,.2f}")
        final = next((t["text"] for t in reversed(trail) if t.get("text")), "")
        print(f"       final text: {final[:110]}")
    except Exception as exc:
        print(f"   FAILED: {type(exc).__name__}: {str(exc)[:400]}")
        return 1

    print(logger.summary())
    print("\nBoth call shapes work. Run:  python -m aid run --watch olist_revenue")
    return 0


if __name__ == "__main__":
    sys.exit(main())
