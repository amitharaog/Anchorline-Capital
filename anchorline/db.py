"""Storage. Postgres in production (DATABASE_URL), SQLite locally.

Everything the committee may want to check later lives here: each news event
seen, each decision (including the ones *not* taken), each trade with its
written reason, each email, the rules history, source trust, and run costs.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from functools import lru_cache
from typing import Any

from sqlalchemy import (
    Boolean, Column, DateTime, Float, Integer, MetaData, String, Table, Text,
    create_engine, insert, inspect, select, text, update,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.engine import Engine

from . import config

metadata = MetaData()


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


news_events = Table(
    "news_events", metadata,
    Column("id", String(128), primary_key=True),       # source-specific stable id
    Column("source", String(64), nullable=False),      # feed, e.g. alpaca:benzinga, sec:8-K
    Column("publisher", String(128)),                  # the outlet / filer used for trust
    Column("headline", Text, nullable=False),
    Column("summary", Text),
    Column("url", Text),
    Column("symbols", Text),                           # JSON list
    Column("published_at", DateTime(timezone=True)),
    Column("fetched_at", DateTime(timezone=True), default=utcnow),
    Column("evaluated", Boolean, default=False),
)

decisions = Table(
    "decisions", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("created_at", DateTime(timezone=True), default=utcnow),
    Column("event_id", String(128)),
    Column("symbol", String(16)),
    Column("action", String(16)),                      # buy / skip / exit
    Column("confidence", Float),
    Column("reason", Text),
    Column("executed", Boolean, default=False),
    Column("blocked_by", Text),                        # risk rule that stopped it, if any
)

trades = Table(
    "trades", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("symbol", String(16), nullable=False),
    Column("status", String(16), nullable=False),      # pending / open / closed / cancelled
    Column("qty", Float),
    Column("entry_order_id", String(64)),
    Column("entry_price", Float),
    Column("entry_time", DateTime(timezone=True)),
    Column("entry_trading_day", String(10)),
    Column("exit_deadline_day", String(10)),
    Column("stop_price", Float),
    Column("target_price", Float),
    Column("exit_order_id", String(64)),
    Column("exit_price", Float),
    Column("exit_time", DateTime(timezone=True)),
    Column("exit_reason", Text),
    Column("pnl", Float),
    Column("return_pct", Float),
    Column("benchmark_entry_price", Float),            # SPY at entry
    Column("benchmark_return_pct", Float),             # SPY over the same holding period
    Column("event_id", String(128)),
    Column("news_source", String(64)),
    Column("news_publisher", String(128)),
    Column("news_headline", Text),
    Column("news_url", Text),
    Column("reason", Text, nullable=False),            # the written reason for the trade
    Column("confidence", Float),
    Column("expected_move_pct", Float),
    Column("learned", Boolean, default=False),
    Column("client_order_id", String(64)),             # idempotency key sent to the broker
)

source_trust = Table(
    "source_trust", metadata,
    Column("source_key", String(160), primary_key=True),  # "<feed>|<publisher>"
    Column("wins", Float, default=0.0),
    Column("losses", Float, default=0.0),
    Column("trust", Float, default=0.6),
    Column("trades", Integer, default=0),
    Column("avg_excess_return", Float, default=0.0),
    Column("updated_at", DateTime(timezone=True), default=utcnow),
)

rules_history = Table(
    "rules_history", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("created_at", DateTime(timezone=True), default=utcnow),
    Column("rules_json", Text, nullable=False),
    Column("changed_by", String(256)),
    Column("summary", Text),
    Column("email_id", String(256)),
)

emails = Table(
    "emails", metadata,
    Column("id", String(256), primary_key=True),       # Message-ID
    Column("received_at", DateTime(timezone=True), default=utcnow),
    Column("sender", String(256)),
    Column("subject", Text),
    Column("body", Text),
    Column("authenticated", Boolean, default=False),
    Column("authorised", Boolean, default=False),
    Column("classification", String(32)),              # rule_change / question / other / ignored
    Column("action_summary", Text),
    Column("replied", Boolean, default=False),
)

sent_emails = Table(
    "sent_emails", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("sent_at", DateTime(timezone=True), default=utcnow),
    Column("kind", String(32)),                        # daily_report / ack / alert
    Column("to_addr", String(256)),
    Column("subject", Text),
    Column("body", Text),
    Column("trading_day", String(10)),
    Column("ok", Boolean, default=True),
    Column("error", Text),
)

llm_calls = Table(
    "llm_calls", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("created_at", DateTime(timezone=True), default=utcnow),
    Column("purpose", String(64)),
    Column("model", String(64)),
    Column("input_tokens", Integer),
    Column("output_tokens", Integer),
    Column("cache_read_tokens", Integer),
    Column("cost_usd", Float),
    Column("trading_day", String(10)),
)

snapshots = Table(
    "snapshots", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("taken_at", DateTime(timezone=True), default=utcnow),
    Column("trading_day", String(10)),
    Column("equity", Float),
    Column("cash", Float),
    Column("positions_value", Float),
    Column("positions_json", Text),
)

runs = Table(
    "runs", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("started_at", DateTime(timezone=True), default=utcnow),
    Column("finished_at", DateTime(timezone=True)),
    Column("trading_day", String(10)),
    Column("ok", Boolean),
    Column("log", Text),
)

alerts = Table(
    "alerts", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("created_at", DateTime(timezone=True), default=utcnow),
    Column("trading_day", String(10)),
    Column("level", String(16)),                       # info / warn / critical
    Column("code", String(64)),                        # e.g. orphan_position, daily_loss
    Column("message", Text),
)

kv = Table(
    "kv", metadata,
    Column("key", String(128), primary_key=True),
    Column("value", Text),
)


@lru_cache(maxsize=1)
def engine() -> Engine:
    url = config.DATABASE_URL
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://"):]
    eng = create_engine(url, pool_pre_ping=True, future=True)
    metadata.create_all(eng)
    _add_missing_columns(eng)
    return eng


def _add_missing_columns(eng: Engine) -> None:
    """create_all() never alters existing tables: add columns introduced after first deploy."""
    insp = inspect(eng)
    for table in metadata.sorted_tables:
        have = {c["name"] for c in insp.get_columns(table.name)}
        for col in table.columns:
            if col.name not in have:
                ddl = f'ALTER TABLE {table.name} ADD COLUMN {col.name} {col.type.compile(eng.dialect)}'
                with eng.begin() as c:
                    c.execute(text(ddl))


def rows(stmt) -> list[dict[str, Any]]:
    with engine().connect() as c:
        return [dict(r._mapping) for r in c.execute(stmt)]


def one(stmt) -> dict[str, Any] | None:
    r = rows(stmt)
    return r[0] if r else None


def execute(stmt):
    with engine().begin() as c:
        return c.execute(stmt)


def insert_row(table: Table, **values) -> int | None:
    with engine().begin() as c:
        res = c.execute(insert(table).values(**values))
        pk = res.inserted_primary_key
        return pk[0] if pk else None


def kv_get(key: str, default: Any = None) -> Any:
    r = one(select(kv.c.value).where(kv.c.key == key))
    return json.loads(r["value"]) if r else default


def kv_set(key: str, value: Any) -> None:
    payload = json.dumps(value, default=str)
    with engine().begin() as c:
        exists = c.execute(select(kv.c.key).where(kv.c.key == key)).first()
        if exists:
            c.execute(update(kv).where(kv.c.key == key).values(value=payload))
        else:
            c.execute(insert(kv).values(key=key, value=payload))


def try_lock(name: str, ttl_s: int) -> bool:
    """Atomic lease: True if we now hold `name`. A lease older than ttl_s is taken over,
    so a crashed holder cannot block forever. Works on Postgres and SQLite."""
    import time
    now = int(time.time())
    key = f"lock:{name}"
    with engine().begin() as c:
        res = c.execute(update(kv).where(kv.c.key == key, kv.c.value < str(now - ttl_s))
                        .values(value=str(now)))
        if res.rowcount == 1:
            return True
    try:
        with engine().begin() as c:
            c.execute(insert(kv).values(key=key, value=str(now)))
        return True
    except IntegrityError:
        return False


def release_lock(name: str) -> None:
    with engine().begin() as c:
        c.execute(update(kv).where(kv.c.key == f"lock:{name}").values(value="0"))
