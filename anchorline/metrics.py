"""Read-side helpers shared by the email reports and the dashboard."""
from __future__ import annotations

import json
import os
from collections import defaultdict

from sqlalchemy import desc, select

from . import config, db

# The 14 client families and their share of the $100,000 pilot pool.
# The brief gives no split, so this is an illustrative allocation; replace it
# with the real one via the FAMILIES_JSON env var, e.g.
#   [{"id": "iyer", "name": "Iyer family", "share_pct": 9.5}, ...]
DEFAULT_FAMILIES = [
    ("F01", "Family 01", 12.0), ("F02", "Family 02", 10.0), ("F03", "Family 03", 9.0),
    ("F04", "Family 04", 8.5), ("F05", "Family 05", 8.0), ("F06", "Family 06", 7.5),
    ("F07", "Family 07", 7.0), ("F08", "Family 08", 6.5), ("F09", "Family 09", 6.0),
    ("F10", "Family 10", 6.0), ("F11", "Family 11", 5.5), ("F12", "Family 12", 5.0),
    ("F13", "Family 13", 4.5), ("F14", "Family 14", 4.5),
]


def families() -> list[dict]:
    raw = os.environ.get("FAMILIES_JSON")
    if raw:
        return json.loads(raw)
    return [{"id": i, "name": n, "share_pct": s} for i, n, s in DEFAULT_FAMILIES]


def all_trades() -> list[dict]:
    return db.rows(select(db.trades).order_by(desc(db.trades.c.id)))


def snapshots() -> list[dict]:
    return db.rows(select(db.snapshots).order_by(db.snapshots.c.taken_at))


def latest_snapshot() -> dict | None:
    return db.one(select(db.snapshots).order_by(desc(db.snapshots.c.taken_at)).limit(1))


def daily_equity() -> list[dict]:
    """Last snapshot of each trading day."""
    last: dict[str, dict] = {}
    for s in snapshots():
        last[s["trading_day"]] = s
    return [last[d] for d in sorted(last)]


def daily_costs() -> list[dict]:
    by_day: dict[str, dict] = defaultdict(lambda: {"llm_usd": 0.0, "calls": 0, "tokens": 0})
    for c in db.rows(select(db.llm_calls)):
        d = by_day[c["trading_day"]]
        d["llm_usd"] += c["cost_usd"] or 0
        d["calls"] += 1
        d["tokens"] += (c["input_tokens"] or 0) + (c["output_tokens"] or 0)
    out = []
    for day in sorted(by_day):
        d = by_day[day]
        out.append({"day": day, "llm_usd": round(d["llm_usd"], 4), "calls": d["calls"], "tokens": d["tokens"],
                    "infra_usd": config.INFRA_COST_PER_DAY_USD,
                    "total_usd": round(d["llm_usd"] + config.INFRA_COST_PER_DAY_USD, 4)})
    return out


def summary() -> dict:
    snap = latest_snapshot()
    equity = snap["equity"] if snap else config.STARTING_CAPITAL
    trades = all_trades()
    closed = [t for t in trades if t["status"] == "closed"]
    wins = [t for t in closed if (t["pnl"] or 0) > 0]
    return {
        "equity": equity,
        "cash": snap["cash"] if snap else config.STARTING_CAPITAL,
        "pnl": equity - config.STARTING_CAPITAL,
        "return_pct": (equity / config.STARTING_CAPITAL - 1) * 100,
        "closed": len(closed),
        "open": len([t for t in trades if t["status"] in ("submitting", "open", "pending", "closing")]),
        "win_rate": (len(wins) / len(closed) * 100) if closed else None,
        "realised_pnl": sum(t["pnl"] or 0 for t in closed),
        "best": max(closed, key=lambda t: t["return_pct"] or 0, default=None),
        "worst": min(closed, key=lambda t: t["return_pct"] or 0, default=None),
        "as_of": snap["taken_at"] if snap else None,
        "total_cost": sum(c["total_usd"] for c in daily_costs()),
    }
