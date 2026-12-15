"""Source trust that learns from closed trades.

Each source (feed + publisher, e.g. "alpaca:benzinga|Business Wire" or
"sec:8-K|SEC 8-K Item 2.02") has a Beta-style score:

    trust = (wins + 3) / (wins + losses + 5)        -> starts at 0.60

A "win" is a trade that beat SPY over the same holding period. The size of the
excess return scales how much one trade counts (0.5 to 2 units), so a source
that keeps leading the system into losing trades sinks toward 0, and its news
needs much higher confidence before it can trigger a trade.
"""
from __future__ import annotations

from sqlalchemy import select, update

from . import db

PRIOR_WINS, PRIOR_LOSSES = 3.0, 2.0


def key(source: str, publisher: str | None) -> str:
    return f"{source}|{publisher or 'unknown'}"[:160]


def all_trust() -> dict[str, float]:
    return {r["source_key"]: r["trust"] for r in db.rows(select(db.source_trust))}


def trust_of(k: str) -> float:
    r = db.one(select(db.source_trust.c.trust).where(db.source_trust.c.source_key == k))
    return r["trust"] if r else PRIOR_WINS / (PRIOR_WINS + PRIOR_LOSSES)


def adjusted_confidence(confidence: float, trust: float) -> float:
    """Confidence scaled by how much the source has earned (neutral at 0.6)."""
    return max(0.0, min(1.0, confidence * (trust / 0.6) ** 0.5))


def learn_from_closed_trades(log) -> None:
    pending = db.rows(select(db.trades).where(
        (db.trades.c.status == "closed") & (db.trades.c.learned.is_(False))))
    for t in pending:
        k = key(t["news_source"], t["news_publisher"])
        excess = (t["return_pct"] or 0.0) - (t["benchmark_return_pct"] or 0.0)
        weight = min(2.0, max(0.5, abs(excess) / 2.0))
        row = db.one(select(db.source_trust).where(db.source_trust.c.source_key == k))
        wins = (row["wins"] if row else 0.0) + (weight if excess > 0 else 0.0)
        losses = (row["losses"] if row else 0.0) + (weight if excess <= 0 else 0.0)
        n = (row["trades"] if row else 0) + 1
        avg = ((row["avg_excess_return"] if row else 0.0) * (n - 1) + excess) / n
        trust = (wins + PRIOR_WINS) / (wins + losses + PRIOR_WINS + PRIOR_LOSSES)
        vals = dict(wins=wins, losses=losses, trades=n, avg_excess_return=avg,
                    trust=round(trust, 4), updated_at=db.utcnow())
        if row:
            db.execute(update(db.source_trust).where(db.source_trust.c.source_key == k).values(**vals))
        else:
            db.insert_row(db.source_trust, source_key=k, **vals)
        db.execute(update(db.trades).where(db.trades.c.id == t["id"]).values(learned=True))
        log(f"learn: {t['symbol']} excess {excess:+.2f}% -> trust[{k}] = {trust:.2f}")
