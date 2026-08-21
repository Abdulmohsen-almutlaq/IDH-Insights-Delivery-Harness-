"""LLM client factory — env-driven, provider-agnostic.

Reads AID_LLM_* from the environment (or .env) and returns an object
satisfying the LlmClient port. Local servers (ollama, vllm, lmstudio) speak
the OpenAI API, so "local" is just openai with a base_url and no key.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable


# Which .env was actually read. Exposed so `aid check` can show it — a config
# that silently falls back to defaults is the worst kind of failure.
DOTENV_PATH: Path | None = None


def find_dotenv() -> Path | None:
    """Locate .env without depending on the current working directory.

    `Path(".env")` resolves against cwd, so an installed console script run
    from anywhere but the repo root found nothing and silently used the
    built-in defaults. Search order: explicit override, the repo root next to
    this package, then upward from cwd.
    """
    if override := os.environ.get("AID_ENV_FILE"):
        candidate = Path(override).expanduser()
        return candidate if candidate.is_file() else None

    repo_root = Path(__file__).resolve().parent.parent / ".env"
    if repo_root.is_file():
        return repo_root

    for directory in (Path.cwd(), *Path.cwd().parents):
        candidate = directory / ".env"
        if candidate.is_file():
            return candidate
    return None


def _load_dotenv() -> None:
    """Minimal .env loader — no dependency. A real shell variable wins."""
    global DOTENV_PATH

    env = find_dotenv()
    DOTENV_PATH = env
    if env is None:
        return
    for line in env.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip().strip('"').strip("'")   # tolerate quoted values
        if value:
            os.environ.setdefault(key.strip(), value)


PROVIDERS = ("anthropic", "openai", "deepseek", "local")

# Providers that need a base_url and model we can infer rather than have the
# user retype. `local` is left blank on purpose — there is no sane default for
# "whatever server you happen to be running".
PROVIDER_DEFAULTS: dict[str, dict[str, str]] = {
    "anthropic": {"model": "claude-opus-5"},
    "openai": {"model": "gpt-5"},
    # Flash by default: 3x cheaper than pro on input, 1M context either way,
    # and both support tool calls. Switch to deepseek-v4-pro if the planner or
    # the semantics contract turns out to need it.
    "deepseek": {"model": "deepseek-v4-flash", "base_url": "https://api.deepseek.com"},
    "local": {"model": "llama3.1", "base_url": "http://localhost:11434/v1"},
}



def _stored_settings() -> dict:
    """Settings saved through the UI, or `{}`.

    Imported lazily and failure-tolerant on purpose: the model client must keep
    working on an install that has no settings file, no encryption key, or a
    file it cannot read. None of those are reasons to refuse to start.
    """
    try:
        from aid.llm_settings import load

        return load()
    except Exception:                                    # noqa: BLE001
        return {}

@dataclass(frozen=True)
class LlmConfig:
    provider: str  # anthropic | openai | deepseek | local
    model: str
    api_key: str | None
    base_url: str | None
    max_tokens: int
    structured_mode: str = "json_schema"   # "json_schema" | "json_object" | "tools"
    thinking: str | None = None            # "enabled" | "disabled" (DeepSeek)
    reasoning_effort: str | None = None    # "low" | "medium" | "high"

    def extra_body(self) -> dict[str, Any]:
        """Provider-specific params the OpenAI SDK passes through untouched.

        Only sent when explicitly configured, so an unset value inherits the
        provider's own default rather than us silently picking one.
        """
        body: dict[str, Any] = {}
        if self.thinking:
            body["thinking"] = {"type": self.thinking}
        if self.reasoning_effort:
            body["reasoning_effort"] = self.reasoning_effort
        return body

    @classmethod
    def from_env(cls) -> "LlmConfig":
        _load_dotenv()
        # Settings stored through the UI are a LOWER-priority source than the
        # environment: an operator who exported AID_LLM_* said what they wanted
        # and is not overruled by a file. See aid/llm_settings.py.
        stored = _stored_settings()

        def setting(name: str, fallback: str = "") -> str:
            return (os.environ.get(f"AID_LLM_{name.upper()}") or "").strip()                 or str(stored.get(name) or "") or fallback

        provider = (setting("provider") or "anthropic").lower()
        if provider not in PROVIDERS:
            raise ValueError(
                f"AID_LLM_PROVIDER must be one of {'|'.join(PROVIDERS)}, got '{provider}'")
        defaults = PROVIDER_DEFAULTS.get(provider, {})

        # Structured-output path, per provider:
        #   openai    json_schema — strict response_format
        #   deepseek  json_object — thinking mode (on by default on V4) rejects
        #             a forced tool_choice with "Thinking mode does not support
        #             this tool_choice", so the forced-function path is
        #             unavailable unless thinking is explicitly disabled
        #   local     tools       — most servers implement forced calls fine
        thinking = setting("thinking").lower()
        if provider == "deepseek":
            default_mode = "tools" if thinking == "disabled" else "json_object"
        elif provider == "local":
            default_mode = "tools"
        else:
            default_mode = "json_schema"

        return cls(
            provider=provider,
            model=setting("model") or defaults.get("model", ""),
            api_key=setting("api_key") or None,
            base_url=setting("base_url") or defaults.get("base_url"),
            max_tokens=int(setting("max_tokens") or "4096"),
            structured_mode=setting("structured_mode") or default_mode,
            thinking=setting("thinking") or None,
            reasoning_effort=setting("reasoning_effort") or None,
        )


def make_llm(config: LlmConfig | None = None, logger: Any = None):
    """Return an LlmClient for the configured provider.

    `logger` is an optional ContextLogger; passing one records the full context
    window of every call.
    """
    cfg = config or LlmConfig.from_env()
    if cfg.provider == "anthropic":
        return _AnthropicClient(cfg, logger)
    return _OpenAICompatClient(cfg, logger)  # openai and local share one client


class _AnthropicClient:
    def __init__(self, cfg: LlmConfig, logger: Any = None):
        from anthropic import Anthropic

        self.cfg = cfg
        self.log = logger
        self.client = Anthropic(api_key=cfg.api_key, base_url=cfg.base_url)

    def structured(self, *, system: str, user: str, schema: type, max_tokens: int = 0) -> Any:
        tool = {
            "name": "answer",
            "description": f"Return the {schema.__name__}.",
            "input_schema": schema.model_json_schema(),
        }
        call = None
        if self.log:
            import json as _json

            call = self.log.start("structured", self.cfg.model,
                                  {"system": system, "user": user,
                                   "tool_schema": _json.dumps(tool)},
                                  tools=["answer"])
        resp = self.client.messages.create(
            model=self.cfg.model,
            max_tokens=max_tokens or self.cfg.max_tokens,
            # Anthropic has no automatic prefix cache (unlike a local vLLM/Ollama
            # server or the DeepSeek API), so a retry loop that resends the same
            # system prompt — e.g. plan_extract on a validate_sql retry — pays
            # full input price every attempt unless we mark the breakpoint
            # ourselves. The system text is identical across retries within a
            # run, so it is always safe to mark cacheable here.
            system=[{"type": "text", "text": system,
                     "cache_control": {"type": "ephemeral"}}],
            messages=[{"role": "user", "content": user}],
            tools=[tool],
            tool_choice={"type": "tool", "name": "answer"},
        )
        if self.log and call:
            self.log.finish(call, usage=resp.usage, stop_reason=resp.stop_reason,
                            tool_calls=["answer"])
        block = next(b for b in resp.content if b.type == "tool_use")
        return schema(**block.input)

    def loop(self, *, system: str, user: str, tools: list[dict[str, Any]],
             handlers: dict[str, Callable[..., Any]], max_iterations: int) -> list[dict[str, Any]]:
        import json

        messages: list[dict[str, Any]] = [{"role": "user", "content": user}]
        trail: list[dict[str, Any]] = []
        exhausted = True     # cleared by the break when the model stops on its own
        for _ in range(max_iterations):
            call = None
            if self.log:
                call = self.log.start(
                    "loop-turn", self.cfg.model,
                    {"system": system, "tool_schemas": json.dumps(tools),
                     "conversation": json.dumps(messages, default=str)},
                    tools=[t["name"] for t in tools])
            resp = self.client.messages.create(
                model=self.cfg.model, max_tokens=self.cfg.max_tokens,
                # Same cache breakpoint as structured() — the system prompt is
                # unchanged across every turn of this loop.
                system=[{"type": "text", "text": system,
                         "cache_control": {"type": "ephemeral"}}],
                messages=messages, tools=tools,
            )
            called = [b.name for b in resp.content if b.type == "tool_use"]
            if self.log and call:
                self.log.finish(call, usage=resp.usage, stop_reason=resp.stop_reason,
                                tool_calls=called)

            messages.append({"role": "assistant", "content": resp.content})
            for b in resp.content:
                if b.type == "text" and b.text.strip():
                    trail.append({"text": b.text})
            if resp.stop_reason != "tool_use":
                exhausted = False
                break
            results = []
            for b in resp.content:
                if b.type == "tool_use":
                    out = handlers[b.name](**b.input)
                    trail.append({"tool": b.name, "result": out})
                    results.append({"type": "tool_result", "tool_use_id": b.id,
                                    "content": json.dumps(out, default=str)})
            messages.append({"role": "user", "content": results})
        if exhausted:
            trail.append({"budget_exhausted": True})
        return trail


class _OpenAICompatClient:
    """openai provider, and any local OpenAI-compatible server (ollama, vllm)."""

    def __init__(self, cfg: LlmConfig, logger: Any = None):
        from openai import OpenAI

        self.cfg = cfg
        self.log = logger
        self.client = OpenAI(api_key=cfg.api_key or "local", base_url=cfg.base_url)

    def structured(self, *, system: str, user: str, schema: type, max_tokens: int = 0) -> Any:
        import json

        json_schema = schema.model_json_schema()
        mode = self.cfg.structured_mode

        system_text = system
        if mode == "json_object":
            # No schema enforcement from the server, so the contract goes in the
            # prompt and pydantic is the real validator.
            system_text = (
                f"{system}\n\n"
                f"OUTPUT FORMAT\n"
                f"Respond with a single JSON object and nothing else — no prose before or "
                f"after, no markdown fences. It must validate against this JSON Schema:\n"
                f"{json.dumps(json_schema, indent=2)}\n"
                f"Every property listed under \"required\" must be present."
            )

        call = None
        if self.log:
            call = self.log.start("structured", self.cfg.model,
                                  {"system": system_text, "user": user,
                                   "response_schema": json.dumps(json_schema)},
                                  tools=["answer"] if mode == "tools" else [])

        common: dict[str, Any] = dict(
            model=self.cfg.model, max_tokens=max_tokens or self.cfg.max_tokens,
            messages=[{"role": "system", "content": system_text},
                      {"role": "user", "content": user}])
        if extra := self.cfg.extra_body():
            common["extra_body"] = extra

        if mode == "tools":
            # Forced function call. NOTE: DeepSeek rejects this while thinking
            # mode is on — set AID_LLM_THINKING=disabled to use this path there.
            tool = {"type": "function", "function": {
                "name": "answer", "description": f"Return the {schema.__name__}.",
                "parameters": json_schema}}
            resp = self.client.chat.completions.create(
                **common, tools=[tool],
                tool_choice={"type": "function", "function": {"name": "answer"}})
            message = resp.choices[0].message
            if not message.tool_calls:
                raise RuntimeError(
                    f"{self.cfg.provider} returned no tool call for {schema.__name__}; "
                    f"content was: {(message.content or '')[:300]}")
            payload = json.loads(message.tool_calls[0].function.arguments)
        elif mode == "json_object":
            resp = self.client.chat.completions.create(
                **common, response_format={"type": "json_object"})
            payload = _extract_json(resp.choices[0].message.content, schema.__name__)
        else:
            resp = self.client.chat.completions.create(
                **common,
                response_format={"type": "json_schema", "json_schema": {
                    "name": schema.__name__, "schema": json_schema}})
            payload = _extract_json(resp.choices[0].message.content, schema.__name__)

        if self.log and call:
            self.log.finish(call, usage=resp.usage,
                            stop_reason=resp.choices[0].finish_reason,
                            tool_calls=["answer"] if mode == "tools" else [])
        return schema(**payload)

    def loop(self, *, system: str, user: str, tools: list[dict[str, Any]],
             handlers: dict[str, Callable[..., Any]], max_iterations: int) -> list[dict[str, Any]]:
        import json

        oa_tools = [{"type": "function", "function": {
            "name": t["name"], "description": t["description"], "parameters": t["input_schema"],
        }} for t in tools]
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system}, {"role": "user", "content": user}]
        trail: list[dict[str, Any]] = []
        for _ in range(max_iterations):
            call = None
            if self.log:
                call = self.log.start("loop-turn", self.cfg.model,
                                      {"tool_schemas": json.dumps(oa_tools),
                                       "conversation": json.dumps(messages, default=str)},
                                      tools=[t["name"] for t in tools])
            resp = self.client.chat.completions.create(
                model=self.cfg.model, max_tokens=self.cfg.max_tokens,
                messages=messages, tools=oa_tools,
                **({"extra_body": extra} if (extra := self.cfg.extra_body()) else {}),
            )
            msg = resp.choices[0].message
            called = [tc.function.name for tc in (msg.tool_calls or [])]
            if self.log and call:
                self.log.finish(call, usage=resp.usage,
                                stop_reason=resp.choices[0].finish_reason, tool_calls=called)

            messages.append(msg)
            if msg.content:
                trail.append({"text": msg.content})
            if not msg.tool_calls:
                exhausted = False
                break
            for tc in msg.tool_calls:
                out = handlers[tc.function.name](**json.loads(tc.function.arguments))
                trail.append({"tool": tc.function.name, "result": out})
                messages.append({"role": "tool", "tool_call_id": tc.id,
                                 "content": json.dumps(out, default=str)})
        if exhausted:
            trail.append({"budget_exhausted": True})
        return trail


def _extract_json(content: str | None, schema_name: str) -> dict[str, Any]:
    """Parse a JSON object out of a model response.

    Without server-side schema enforcement the reply can arrive wrapped in a
    markdown fence or trailed by a sentence, so fall back to the outermost
    brace-balanced object before giving up.
    """
    import json

    text = (content or "").strip()
    if not text:
        raise RuntimeError(f"{schema_name}: model returned empty content")

    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    if text.startswith("```"):
        body = text.split("```", 2)
        if len(body) >= 2:
            candidate = body[1]
            candidate = candidate.split("\n", 1)[1] if candidate.lower().startswith("json") else candidate
            try:
                return json.loads(candidate.strip())
            except json.JSONDecodeError:
                pass

    start = text.find("{")
    if start != -1:
        depth, in_string, escaped = 0, False, False
        for index in range(start, len(text)):
            char = text[index]
            if in_string:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    in_string = False
                continue
            if char == '"':
                in_string = True
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(text[start:index + 1])
                    except json.JSONDecodeError:
                        break

    raise RuntimeError(f"{schema_name}: could not parse JSON from response: {text[:400]}")


class ScriptedLlm:
    """A stand-in that replays canned responses. NOT a model.

    Exists so the harness — graph wiring, gates, sandbox, invariants, brief —
    can be exercised end to end without a provider, and so the exact context
    window that *would* be sent is still logged and measurable.

    Every response it returns was written by a human. Any run using it is a
    test of the plumbing, never evidence that a model behaves a certain way.
    """

    model = "scripted"

    def __init__(self, responses: dict[str, Any], logger: Any = None,
                 loop_scripts: dict[str, list[dict[str, Any]]] | None = None):
        self.responses = responses
        self.loop_scripts = loop_scripts or {}
        self.log = logger
        self.calls: list[str] = []

    def structured(self, *, system: str, user: str, schema: type, max_tokens: int = 0) -> Any:
        import json

        name = schema.__name__
        self.calls.append(name)
        call = None
        if self.log:
            call = self.log.start("structured", self.model,
                                  {"system": system, "user": user,
                                   "response_schema": json.dumps(schema.model_json_schema())})
        if name not in self.responses:
            raise KeyError(f"ScriptedLlm has no canned response for {name}")
        result = schema(**self.responses[name])
        if self.log and call:
            self.log.finish(call, stop_reason="scripted",
                            tool_calls=[name])
        return result

    def loop(self, *, system: str, user: str, tools: list[dict[str, Any]],
             handlers: dict[str, Callable[..., Any]], max_iterations: int) -> list[dict[str, Any]]:
        import json

        # Which canned script to replay. The answering stage is identified by
        # its tool, which is unambiguous. The exploratory stages share a tool
        # set, so they are told apart by the role line in their system text —
        # ugly, but the alternative is widening the LlmClient port with a
        # parameter that exists solely for a demo fixture.
        if any(t["name"] == "emit_finding" for t in tools):
            key = "emit_finding"
        elif "second of three" in system:
            key = "relational"
        else:
            key = "shape"
        script = self.loop_scripts.get(key, [])
        messages: list[dict[str, Any]] = [{"role": "user", "content": user}]
        trail: list[dict[str, Any]] = []

        last_result: Any = None
        for turn in script[:max_iterations]:
            call = None
            if self.log:
                call = self.log.start("loop-turn", self.model,
                                      {"system": system, "tool_schemas": json.dumps(tools),
                                       "conversation": json.dumps(messages, default=str)},
                                      tools=[t["name"] for t in tools])
            tool_name = turn.get("tool")
            if self.log and call:
                self.log.finish(call, stop_reason="tool_use" if tool_name else "end_turn",
                                tool_calls=[tool_name] if tool_name else [])
            if turn.get("text"):
                trail.append({"text": turn["text"]})
            if not tool_name:
                break

            # `input_from` lets a scripted turn derive its arguments from the
            # previous tool result, so a canned finding still carries numbers
            # that a real script actually computed rather than invented ones.
            builder = turn.get("input_from")
            payload = builder(last_result) if builder else turn["input"]
            out = handlers[tool_name](**payload)
            last_result = out
            trail.append({"tool": tool_name, "result": out})
            messages.append({"role": "assistant", "content": f"[calling {tool_name}]"})
            messages.append({"role": "user", "content": json.dumps(out, default=str)[:4000]})
        return trail
