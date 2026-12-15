"""Live pilot rules: the latest row of rules_history, or the defaults."""
from __future__ import annotations

import dataclasses
import json

from sqlalchemy import desc, select

from . import db
from .config import Rules


def current() -> Rules:
    row = db.one(select(db.rules_history).order_by(desc(db.rules_history.c.id)).limit(1))
    if not row:
        r = Rules()
        r.clamp()
        save(r, changed_by="system", summary="Initial rules from the pilot brief")
        return r
    data = json.loads(row["rules_json"])
    known = {f.name for f in dataclasses.fields(Rules)}
    r = Rules(**{k: v for k, v in data.items() if k in known})
    r.clamp()
    return r


def save(r: Rules, changed_by: str, summary: str, email_id: str | None = None) -> list[str]:
    notes = r.clamp()
    db.insert_row(
        db.rules_history,
        rules_json=json.dumps(dataclasses.asdict(r)),
        changed_by=changed_by,
        summary=summary + (f" (clamped: {'; '.join(notes)})" if notes else ""),
        email_id=email_id,
    )
    return notes


def describe(r: Rules) -> str:
    lines = [
        f"- Max position size: {r.max_position_pct}% of portfolio (new buys sized at {r.target_position_pct}%)",
        f"- Cash reserve kept at all times: {r.cash_reserve_pct}% (no margin, long-only)",
        f"- Sell within {r.max_hold_trading_days} trading day(s) of entry",
        f"- Stop-loss {r.stop_loss_pct}% / take-profit {r.take_profit_pct}% on every position",
        f"- At most {r.max_new_trades_per_day} new trades per day, {r.max_open_positions} open positions",
        f"- Minimum analyst confidence to trade: {r.min_confidence}",
        f"- Trading paused: {'YES' if r.trading_paused else 'no'}",
    ]
    if r.blocked_symbols:
        lines.append(f"- Blocked symbols: {', '.join(r.blocked_symbols)}")
    if r.allowed_symbols:
        lines.append(f"- Only these symbols allowed: {', '.join(r.allowed_symbols)}")
    for x in r.extra_instructions:
        lines.append(f"- Standing instruction: {x}")
    return "\n".join(lines)
