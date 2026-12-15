"""Claude calls with structured output and cost logging.

Two ways to reach Claude, chosen automatically:
  * Vercel AI Gateway (no Anthropic account needed): used when the code runs on
    Vercel (VERCEL_OIDC_TOKEN, automatic) or AI_GATEWAY_API_KEY is set.
  * Anthropic API directly: used when ANTHROPIC_API_KEY is set.
If neither is available, `available()` is False and callers use the rule-based
fallback instead.
"""
from __future__ import annotations

import json
import os
import re
from typing import TypeVar

import anthropic
from pydantic import BaseModel, ValidationError

from . import config, db
from .market_time import today_et

T = TypeVar("T", bound=BaseModel)

GATEWAY_URL = "https://ai-gateway.vercel.sh"


class LLMUnavailable(RuntimeError):
    pass


def _gateway_token() -> str | None:
    return os.environ.get("AI_GATEWAY_API_KEY") or os.environ.get("VERCEL_OIDC_TOKEN")


def provider() -> str | None:
    if os.environ.get("LLM_DISABLED") == "1":
        return None
    if os.environ.get("ANTHROPIC_API_KEY"):
        return "anthropic"
    if os.environ.get("GEMINI_API_KEY"):
        return "gemini"  # free tier from Google AI Studio, no card needed
    if _gateway_token() and os.environ.get("USE_AI_GATEWAY", "1") == "1":
        return "gateway"
    return None


def available() -> bool:
    return provider() is not None


def model() -> str:
    if provider() == "gemini":
        return os.environ.get("GEMINI_MODEL", "gemini-flash-latest")
    if provider() == "gateway":
        return os.environ.get("GATEWAY_MODEL", "anthropic/claude-haiku-5.5")
    return config.ANTHROPIC_MODEL


def client() -> anthropic.Anthropic:
    # Built per call: on Vercel the OIDC token is short-lived and refreshed per request.
    p = provider()
    if p == "anthropic":
        return anthropic.Anthropic(max_retries=1, timeout=120.0)
    if p in ("gateway",):
        return anthropic.Anthropic(api_key=_gateway_token(), base_url=GATEWAY_URL,
                                   max_retries=1, timeout=120.0)
    raise LLMUnavailable("no Claude credentials configured")


def _prices() -> tuple[float, float, float]:
    if provider() == "gemini":
        return 0.0, 0.0, 0.0  # free tier
    if provider() == "gateway" and "haiku-5.5" in model():
        return 0.10, 0.50, 0.01
    return config.LLM_INPUT_PRICE_PER_M, config.LLM_OUTPUT_PRICE_PER_M, config.LLM_CACHE_READ_PRICE_PER_M


def _log_usage(purpose: str, resp) -> float:
    u = resp.usage
    inp = getattr(u, "input_tokens", 0) or 0
    out = getattr(u, "output_tokens", 0) or 0
    cache_read = getattr(u, "cache_read_input_tokens", 0) or 0
    cache_write = getattr(u, "cache_creation_input_tokens", 0) or 0
    pin, pout, pcache = _prices()
    cost = ((inp + cache_write * 1.25) * pin + out * pout + cache_read * pcache) / 1_000_000
    db.insert_row(db.llm_calls, purpose=purpose, model=getattr(resp, "model", None) or model(),
                  input_tokens=inp, output_tokens=out, cache_read_tokens=cache_read,
                  cost_usd=round(cost, 6), trading_day=today_et())
    return cost


def spent_today() -> float:
    from sqlalchemy import func, select
    r = db.one(select(func.coalesce(func.sum(db.llm_calls.c.cost_usd), 0.0).label("c"))
               .where(db.llm_calls.c.trading_day == today_et()))
    return float(r["c"]) if r else 0.0


def _extract_json(text: str) -> str:
    m = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.S)
    if m:
        return m.group(1)
    start, end = text.find("{"), text.rfind("}")
    return text[start:end + 1] if start >= 0 and end > start else text


class _Usage:
    def __init__(self, meta: dict):
        self.input_tokens = meta.get("promptTokenCount", 0)
        self.output_tokens = meta.get("candidatesTokenCount", 0) + meta.get("thoughtsTokenCount", 0)
        self.cache_read_input_tokens = meta.get("cachedContentTokenCount", 0)


class _Resp:
    def __init__(self, usage, model_name):
        self.usage, self.model = usage, model_name


def _gemini(purpose: str, system: str, user: str, schema: type[T], max_tokens: int) -> T | None:
    import requests
    url = (f"https://generativelanguage.googleapis.com/v1beta/models/{model()}:generateContent")
    body = {
        "systemInstruction": {"parts": [{"text": system + "\n\nReply with ONLY one JSON object that "
                                         "validates against this JSON Schema:\n" +
                                         json.dumps(schema.model_json_schema())}]},
        "contents": [{"role": "user", "parts": [{"text": user}]}],
        "generationConfig": {"responseMimeType": "application/json", "maxOutputTokens": max_tokens},
    }
    try:
        r = requests.post(url, json=body, timeout=120,
                          headers={"x-goog-api-key": os.environ["GEMINI_API_KEY"]})
    except requests.RequestException as e:
        raise LLMUnavailable(f"gemini connection failed: {e}")
    if r.status_code in (400, 401, 403, 404, 429) or r.status_code >= 500:
        raise LLMUnavailable(f"gemini error {r.status_code}: {r.text[:200]}")
    r.raise_for_status()
    data = r.json()
    _log_usage(purpose, _Resp(_Usage(data.get("usageMetadata", {})), model()))
    cands = data.get("candidates") or []
    if not cands or cands[0].get("finishReason") in ("SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST"):
        return None
    text = "".join(p.get("text", "") for p in cands[0].get("content", {}).get("parts", []))
    try:
        return schema.model_validate_json(_extract_json(text))
    except ValidationError as e:
        raise LLMUnavailable(f"gemini returned invalid JSON: {str(e)[:200]}")


def structured(purpose: str, system: str, user: str, schema: type[T],
               effort: str = "medium", max_tokens: int = 16000) -> T | None:
    """One Claude call returning a validated `schema` instance, or None on refusal.

    Raises LLMUnavailable when no credentials exist or the provider refuses service
    (e.g. credits exhausted), so the caller can fall back to rules.
    """
    spent = spent_today()
    if spent >= config.LLM_DAILY_BUDGET_USD:
        raise LLMUnavailable(f"daily AI budget ${config.LLM_DAILY_BUDGET_USD:.2f} reached (${spent:.2f})")
    if provider() == "gemini":
        return _gemini(purpose, system, user, schema, max_tokens)
    c = client()
    try:
        if provider() == "anthropic":
            resp = c.beta.messages.parse(
                model=model(), max_tokens=max_tokens, system=system,
                messages=[{"role": "user", "content": user}],
                output_format=schema, output_config={"effort": effort},
                betas=["server-side-fallback-2026-07-01"], fallbacks="default")
            _log_usage(purpose, resp)
            return None if resp.stop_reason == "refusal" else resp.parsed_output
        # Gateway: plain Messages call asking for JSON matching the schema; validated here.
        schema_txt = json.dumps(schema.model_json_schema())
        resp = c.messages.create(
            model=model(), max_tokens=max_tokens,
            system=system + "\n\nReply with ONLY one JSON object (no prose, no code fences) that "
                            "validates against this JSON Schema:\n" + schema_txt,
            messages=[{"role": "user", "content": user}],
        )
        _log_usage(purpose, resp)
        if resp.stop_reason == "refusal":
            return None
        text = "".join(b.text for b in resp.content if b.type == "text")
        try:
            return schema.model_validate_json(_extract_json(text))
        except ValidationError as e:
            raise LLMUnavailable(f"model returned invalid JSON: {str(e)[:200]}")
    except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as e:
        raise LLMUnavailable(f"auth refused: {e.message[:200]}")
    except anthropic.APIStatusError as e:
        if e.status_code in (402, 429) or e.status_code >= 500:
            raise LLMUnavailable(f"provider error {e.status_code}: {e.message[:200]}")
        raise
    except anthropic.APIConnectionError as e:
        raise LLMUnavailable(f"connection failed: {e}")
