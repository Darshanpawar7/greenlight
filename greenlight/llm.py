"""Model access: Claude (Anthropic SDK) and Gemini (google-genai SDK).

The conversation is kept in a neutral form, so if one provider is rate-limited
or down the run can carry on with the other. Each provider's own response
objects are kept too and sent back unchanged to that provider (Claude's
thinking blocks and Gemini's thought signatures must be returned as they came).
"""

from __future__ import annotations

import asyncio
import json
import random
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

# Prices in USD per million tokens: (input, output, cache read, cache write).
PRICES: dict[str, tuple[float, float, float, float]] = {
    "claude-opus-5-5": (4.00, 20.00, 0.20, 5.00),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10, 2.50),
    "claude-haiku-5-5": (0.10, 0.50, 0.01, 0.125),
    "claude-opus-4-8": (5.00, 25.00, 0.50, 6.25),
    "claude-sonnet-5": (2.00, 10.00, 0.20, 2.50),
}
GEMINI_FREE_NOTE = "Gemini free tier: $0 at the free rate limits"


@dataclass
class ToolCall:
    id: str
    name: str
    args: dict


@dataclass
class Usage:
    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0

    def add(self, other: "Usage") -> None:
        self.input += other.input
        self.output += other.output
        self.cache_read += other.cache_read
        self.cache_write += other.cache_write


@dataclass
class Turn:
    provider: str
    model: str
    text: str
    tool_calls: list[ToolCall]
    usage: Usage
    cost_usd: float
    stop_reason: str
    raw: Any = None
    notes: list[str] = field(default_factory=list)


class ProviderUnavailable(RuntimeError):
    """The provider kept failing after retries (rate limit, outage, timeout)."""


class ProviderRefused(RuntimeError):
    pass


@dataclass
class Message:
    role: str  # user | assistant | tool
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    results: list[dict] = field(default_factory=list)  # {id, name, content, is_error}
    raw: dict = field(default_factory=dict)  # provider -> native content


def price(model: str, u: Usage) -> float:
    p = PRICES.get(model)
    if not p:
        return 0.0
    return (u.input * p[0] + u.output * p[1] + u.cache_read * p[2] + u.cache_write * p[3]) / 1_000_000


async def _backoff(attempt: int, base: float = 2.0, cap: float = 30.0) -> None:
    await asyncio.sleep(min(cap, base * (2 ** attempt)) + random.uniform(0, 1))


# ---------------------------------------------------------------------------
class ClaudeProvider:
    name = "anthropic"

    def __init__(self, api_key: str, model: str, effort: str = "medium", timeout: float = 240.0):
        import anthropic

        self._anthropic = anthropic
        self.model = model
        self.effort = effort
        self.client = anthropic.AsyncAnthropic(api_key=api_key, timeout=timeout, max_retries=2)

    def _tools(self, tools: list[dict]) -> list[dict]:
        return [{"name": t["name"], "description": t["description"], "input_schema": t["schema"], "strict": True} for t in tools]

    def _messages(self, history: list[Message]) -> list[dict]:
        out: list[dict] = []
        for m in history:
            if m.role == "user":
                out.append({"role": "user", "content": m.text})
            elif m.role == "assistant":
                if "anthropic" in m.raw:
                    out.append({"role": "assistant", "content": m.raw["anthropic"]})
                else:
                    blocks: list[dict] = []
                    if m.text:
                        blocks.append({"type": "text", "text": m.text})
                    blocks += [{"type": "tool_use", "id": c.id, "name": c.name, "input": c.args} for c in m.tool_calls]
                    out.append({"role": "assistant", "content": blocks or [{"type": "text", "text": "(no text)"}]})
            elif m.role == "tool":
                out.append({"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": r["id"], "content": r["content"], "is_error": bool(r.get("is_error"))}
                    for r in m.results]})
        return out

    async def complete(self, system: str, history: list[Message], tools: list[dict]) -> Turn:
        a = self._anthropic
        last: Exception | None = None
        for attempt in range(4):
            try:
                resp = await self.client.beta.messages.create(
                    model=self.model,
                    max_tokens=16000,
                    system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
                    tools=self._tools(tools),
                    messages=self._messages(history),
                    # Caches the whole conversation so each turn only pays full price for what is new.
                    cache_control={"type": "ephemeral"},
                    output_config={"effort": self.effort},
                    betas=["server-side-fallback-2026-07-01"],
                    fallbacks="default",
                )
                break
            except (a.RateLimitError, a.InternalServerError, a.APIConnectionError, a.APITimeoutError) as e:
                last = e
                await _backoff(attempt)
            except a.APIStatusError as e:
                if e.status_code in (429, 500, 502, 503, 504, 529):
                    last = e
                    await _backoff(attempt)
                    continue
                if e.status_code in (401, 403):
                    # A revoked or wrong key will not fix itself: hand over to the other provider at once.
                    raise ProviderUnavailable(f"Claude rejected the API key (HTTP {e.status_code})") from e
                raise
        else:
            raise ProviderUnavailable(f"Claude unavailable after retries: {type(last).__name__}: {last}")
        if resp.stop_reason == "refusal":
            raise ProviderRefused("Claude declined this request")
        text = "".join(b.text for b in resp.content if b.type == "text")
        calls = [ToolCall(b.id, b.name, dict(b.input or {})) for b in resp.content if b.type == "tool_use"]
        u = resp.usage
        usage = Usage(u.input_tokens or 0, u.output_tokens or 0, getattr(u, "cache_read_input_tokens", 0) or 0,
                      getattr(u, "cache_creation_input_tokens", 0) or 0)
        notes = [f"fallback to {b.to.model}" for b in resp.content if b.type == "fallback"]
        return Turn("anthropic", resp.model, text, calls, usage, price(resp.model, usage), resp.stop_reason or "",
                    raw=resp.content, notes=notes)


# ---------------------------------------------------------------------------
class GeminiProvider:
    name = "gemini"

    def __init__(self, api_key: str, model: str, attempts: int = 5):
        from google import genai
        from google.genai import errors, types

        self.types, self.errors = types, errors
        self.model = model
        self.attempts = attempts  # fewer when a backup model follows, so an overloaded model is left sooner
        self.call_timeout = 240.0  # seconds one request may take; shorter when a backup model follows
        self.client = genai.Client(api_key=api_key)

    def _contents(self, history: list[Message]) -> list:
        t = self.types
        out = []
        for m in history:
            if m.role == "user":
                out.append(t.Content(role="user", parts=[t.Part(text=m.text)]))
            elif m.role == "assistant":
                if "gemini" in m.raw:
                    out.append(m.raw["gemini"])
                else:
                    parts = [t.Part(text=m.text)] if m.text else []
                    parts += [t.Part(function_call=t.FunctionCall(id=c.id, name=c.name, args=c.args)) for c in m.tool_calls]
                    out.append(t.Content(role="model", parts=parts or [t.Part(text="(no text)")]))
            elif m.role == "tool":
                out.append(t.Content(role="user", parts=[
                    t.Part(function_response=t.FunctionResponse(id=r["id"], name=r["name"],
                                                                response={"error" if r.get("is_error") else "result": r["content"]}))
                    for r in m.results]))
        return out

    async def complete(self, system: str, history: list[Message], tools: list[dict]) -> Turn:
        t = self.types
        cfg = t.GenerateContentConfig(
            system_instruction=system,
            tools=[t.Tool(function_declarations=[
                t.FunctionDeclaration(name=x["name"], description=x["description"], parameters_json_schema=x["schema"])
                for x in tools])],
            automatic_function_calling=t.AutomaticFunctionCallingConfig(disable=True),
        )
        last: Exception | None = None
        for attempt in range(self.attempts):
            try:
                resp = await asyncio.wait_for(
                    self.client.aio.models.generate_content(model=self.model, contents=self._contents(history), config=cfg),
                    timeout=self.call_timeout)
                break
            except asyncio.TimeoutError as e:
                last = e
            except self.errors.ClientError as e:
                code = getattr(e, "code", 0)
                if code in (401, 403) or (code == 400 and "API_KEY_INVALID" in str(e)):
                    raise ProviderUnavailable(f"Gemini rejected the API key (HTTP {code})") from e
                if code != 429:
                    raise
                last = e
            except self.errors.ServerError as e:
                last = e
            if attempt + 1 < self.attempts:
                await _backoff(attempt, base=4.0, cap=45.0)
        else:
            raise ProviderUnavailable(f"Gemini unavailable after retries: {type(last).__name__}: {str(last)[:200]}")
        cand = (resp.candidates or [None])[0]
        if cand is None or cand.content is None:
            reason = getattr(cand, "finish_reason", None) if cand else "no candidate"
            raise ProviderRefused(f"Gemini returned no content ({reason})")
        parts = cand.content.parts or []
        text = "".join(p.text for p in parts if p.text and not p.thought)
        calls = []
        for i, p in enumerate(parts):
            if p.function_call:
                calls.append(ToolCall(p.function_call.id or f"call_{i}", p.function_call.name, dict(p.function_call.args or {})))
        um = resp.usage_metadata
        usage = Usage((um.prompt_token_count or 0) - (um.cached_content_token_count or 0),
                      (um.candidates_token_count or 0) + (um.thoughts_token_count or 0),
                      um.cached_content_token_count or 0, 0)
        return Turn("gemini", self.model, text, calls, usage, 0.0, str(cand.finish_reason or ""), raw=cand.content,
                    notes=[GEMINI_FREE_NOTE])


# ---------------------------------------------------------------------------
class ScriptedProvider:
    """For unit tests only: replays fixed turns. Never used in a real run."""

    name = "scripted"

    def __init__(self, turns: list[Turn | Callable[[list[Message]], Turn]]):
        self.turns = list(turns)
        self.model = "scripted"

    async def complete(self, system: str, history: list[Message], tools: list[dict]) -> Turn:
        if not self.turns:
            raise ProviderUnavailable("script exhausted")
        nxt = self.turns.pop(0)
        return nxt(history) if callable(nxt) else nxt


class Router:
    """Uses the primary provider; switches to the secondary if it stays down."""

    def __init__(self, providers: list, on_event: Callable[[str, dict], None] | None = None):
        if not providers:
            raise RuntimeError("no model provider configured: set ANTHROPIC_API_KEY or GEMINI_API_KEY in .env")
        self.providers = providers
        self.active = 0
        self.on_event = on_event or (lambda kind, data: None)

    @property
    def current(self):
        return self.providers[self.active]

    async def complete(self, system: str, history: list[Message], tools: list[dict]) -> Turn:
        while True:
            prov = self.providers[self.active]
            try:
                return await prov.complete(system, history, tools)
            except ProviderUnavailable as e:
                if self.active + 1 >= len(self.providers):
                    raise
                self.active += 1
                nxt = self.providers[self.active]
                self.on_event("llm.failover", {"from": f"{prov.name} {prov.model}", "to": f"{nxt.name} {nxt.model}", "reason": str(e)[:300]})


def build_router(settings, on_event=None) -> Router:
    claude = ClaudeProvider(settings.anthropic_api_key, settings.anthropic_model, settings.anthropic_effort) if settings.anthropic_api_key else None
    gemini = GeminiProvider(settings.gemini_api_key, settings.gemini_model) if settings.gemini_api_key else None
    fb_model = getattr(settings, "gemini_fallback_model", "")
    # A lighter Gemini model as the last resort: on the free tier the main model is often overloaded.
    lite = (GeminiProvider(settings.gemini_api_key, fb_model)
            if settings.gemini_api_key and fb_model and fb_model != settings.gemini_model else None)
    if gemini and lite:
        # One try, then the lighter model: on the free tier an overloaded reply took two minutes to arrive
        # (30 Nov), and two tries kept a run waiting four minutes before the lighter model fixed it in seconds.
        gemini.attempts, gemini.call_timeout = 1, 90.0
    order = {"anthropic": [claude, gemini, lite], "gemini": [gemini, lite, claude]}.get(settings.provider, [claude, gemini, lite])
    return Router([p for p in order if p], on_event)


def tool_result_text(obj: Any, limit: int = 12000) -> str:
    s = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False, indent=1, default=str)
    return s if len(s) <= limit else s[:limit] + f"\n...(cut {len(s) - limit} chars)"
