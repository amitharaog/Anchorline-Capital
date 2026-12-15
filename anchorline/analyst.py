"""The news analyst: Claude reads fresh news and proposes trades.

Claude only *proposes*. Sizing, limits, cash, holding period and stops are
enforced in code by `engine.py`, so a bad answer cannot break the pilot rules.
"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from . import llm
from .config import Rules
from .rules import describe

SYSTEM = """You are the overnight news analyst for Anchorline Capital, a family office running a
one-week paper-trading pilot in US stocks. You replace a human analyst who used to read company
announcements, regulator filings and economic news before the US open and decide what to buy.

Your job: from the news items given, pick the few that are specific, verifiable catalysts likely to
move the stock UP over the next 1-3 trading days, and explain each pick so a committee member can
check it later. The system is long-only: it buys and later sells; it never shorts.

What counts as a good reason:
- A specific, new, company-level event: earnings beat with raised guidance, FDA approval, a large
  contract or acquisition offer at a premium, a buyback, an upgrade with a substantive thesis, an
  8-K disclosing a material positive event.
- The move is not already fully priced in. Use the price data: if the stock already jumped a lot on
  the news, the remaining edge is smaller; say so and lower your confidence.
- The source is credible. Each item shows a trust score (0-1) learned from how past trades from that
  source turned out. Lean on high-trust sources; be sceptical of low-trust ones.

What is NOT a reason: market round-ups, "stocks moving today" lists, options-activity notes,
price-target tweaks without substance, vague promotional releases, rumours, or anything where you
cannot point to the exact event. A trade without a good reason is worse than no trade; returning no
buys is a perfectly good answer on a quiet day.

Confidence is your probability that the stock beats the S&P 500 over the holding period. Be
calibrated: 0.5 is a coin flip; above 0.75 should be rare.

Write each reason in 2-4 plain sentences: what happened (with the number or fact from the news),
why it should move the price, and what would prove you wrong. Never invent facts not in the item.

For positions already held, recommend an exit only if fresh news clearly undermines the reason the
position was bought."""


class Pick(BaseModel):
    event_id: str = Field(description="id of the news item this decision is based on")
    symbol: str
    action: Literal["buy", "skip"]
    confidence: float = Field(description="0-1 probability the stock beats SPY over the hold")
    expected_move_pct: float = Field(description="expected % move over the holding period")
    catalyst_type: str
    reason: str


class ExitCall(BaseModel):
    symbol: str
    reason: str
    event_id: str


class AnalystOutput(BaseModel):
    market_view: str = Field(description="one or two sentences on today's news flow")
    picks: list[Pick]
    exits: list[ExitCall]


def _fmt_event(e: dict, snap: dict | None, trust: float) -> str:
    px = ""
    if snap:
        px = (f" | price ${snap['price']:.2f}, {snap['chg_pct']:+.1f}% vs prev close, "
              f"prev-day $vol {snap['dollar_vol'] / 1e6:.0f}M")
    pub = e["published_at"].strftime("%Y-%m-%d %H:%M UTC") if e.get("published_at") else "?"
    return (f"[{e['id']}] {','.join(e['symbols'][:3])} | {pub} | source {e['source']} / "
            f"{e['publisher']} (trust {trust:.2f}){px}\n  Headline: {e['headline']}\n"
            f"  Summary: {(e.get('summary') or '')[:500]}")


def analyse(events: list[dict], snaps: dict[str, dict], trust: dict[str, float],
            held: list[dict], rules: Rules, pace_note: str) -> AnalystOutput | None:
    lines = []
    for e in events:
        sym = e["symbols"][0]
        lines.append(_fmt_event(e, snaps.get(sym), trust.get(e["trust_key"], 0.6)))
    held_txt = "\n".join(
        f"- {h['symbol']}: bought {h['entry_trading_day']} because: {h['reason'][:200]}"
        f" (unrealised {h.get('unrealised_pct', 0):+.1f}%)" for h in held) or "none"
    user = f"""Current pilot rules (enforced by code; just keep them in mind):
{describe(rules)}

Pace: {pace_note}

Positions currently held:
{held_txt}

Fresh news items ({len(events)}):
{chr(10).join(lines)}

Return a decision for every item you consider a real candidate (buy or skip). You may leave out
obvious noise. Use only event_ids from the list."""
    return llm.structured("news_analysis", SYSTEM, user, AnalystOutput, effort="medium")
