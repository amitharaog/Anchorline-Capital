"""Claude calls with structured output, refusal handling and cost logging."""
from __future__ import annotations

from typing import TypeVar

import anthropic
from pydantic import BaseModel

from . import config, db
from .market_time import today_et

T = TypeVar("T", bound=BaseModel)

_client: anthropic.Anthropic | None = None


def client() -> anthropic.Anthropic:
    global _client
    if _client is None:
        _client = anthropic.Anthropic(max_retries=3, timeout=300.0)
    return _client


def _log_usage(purpose: str, resp) -> float:
    u = resp.usage
    inp = getattr(u, "input_tokens", 0) or 0
    out = getattr(u, "output_tokens", 0) or 0
    cache_read = getattr(u, "cache_read_input_tokens", 0) or 0
    cache_write = getattr(u, "cache_creation_input_tokens", 0) or 0
    cost = ((inp + cache_write * 1.25) * config.LLM_INPUT_PRICE_PER_M
            + out * config.LLM_OUTPUT_PRICE_PER_M
            + cache_read * config.LLM_CACHE_READ_PRICE_PER_M) / 1_000_000
    db.insert_row(db.llm_calls, purpose=purpose, model=getattr(resp, "model", config.ANTHROPIC_MODEL),
                  input_tokens=inp, output_tokens=out, cache_read_tokens=cache_read,
                  cost_usd=round(cost, 5), trading_day=today_et())
    return cost


def structured(purpose: str, system: str, user: str, schema: type[T],
               effort: str = "medium", max_tokens: int = 16000) -> T | None:
    """One Claude call returning a validated `schema` instance, or None on refusal."""
    resp = client().beta.messages.parse(
        model=config.ANTHROPIC_MODEL,
        max_tokens=max_tokens,
        system=system,
        messages=[{"role": "user", "content": user}],
        output_format=schema,
        output_config={"effort": effort},
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
    )
    _log_usage(purpose, resp)
    if resp.stop_reason == "refusal":
        return None
    return resp.parsed_output
