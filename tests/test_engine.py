"""End-to-end simulation: fake broker, fake news, fake Claude, fake mailbox.

Runs the real engine against an in-memory SQLite DB and checks the pilot's
rules hold: news-linked entries, <=10% sizing, cash reserve, holding deadline,
learning, authenticated rule changes and the daily report.
"""
from __future__ import annotations

import importlib
import json
from datetime import datetime, timezone

import pytest

ET_TIMES = {}


@pytest.fixture()
def env(monkeypatch, tmp_path):
    import os
    if os.environ.get("KEEP_DB_DIR"):
        tmp_path = os.environ["KEEP_DB_DIR"]
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/t.db")
    monkeypatch.setenv("ALLOW_TRADING_OUTSIDE_PILOT", "1")
    from anchorline import config, db
    importlib.reload(config)
    db.engine.cache_clear()
    monkeypatch.setattr(db.config, "DATABASE_URL", f"sqlite:///{tmp_path}/t.db")
    from anchorline import (analyst, broker, engine, learning, mailer, market_time, news, report)

    state = {"cash": 100_000.0, "positions": {}, "orders": {}, "now": datetime(2026, 12, 15, 10, 0),
             "prices": {"ACME": 50.0, "BETA": 20.0, "SPY": 600.0, "PENNY": 1.0}, "sent": [], "inbox": []}

    class FakeBroker:
        @staticmethod
        def account():
            eq = state["cash"] + sum(p["qty"] * state["prices"][s] for s, p in state["positions"].items())
            return {"equity": str(eq), "cash": str(state["cash"]), "status": "ACTIVE"}

        @staticmethod
        def positions():
            return [{"symbol": s, "qty": str(p["qty"]), "market_value": str(p["qty"] * state["prices"][s]),
                     "unrealized_pl": "0", "unrealized_plpc": "0", "current_price": str(state["prices"][s])}
                    for s, p in state["positions"].items()]

    def submit(symbol, qty, take_profit, stop_loss, client_order_id):
        px = state["prices"][symbol]
        cost = qty * px
        assert cost <= state["cash"], "would go into margin"
        state["cash"] -= cost
        state["positions"][symbol] = {"qty": qty}
        oid = f"o{len(state['orders'])}"
        state["orders"][oid] = {"id": oid, "status": "filled", "filled_avg_price": str(px),
                                "filled_qty": str(qty), "filled_at": "2026-12-15T15:00:00Z",
                                "symbol": symbol, "tp": take_profit, "sl": stop_loss,
                                "legs": [{"id": oid + "tp", "type": "limit", "status": "new"},
                                         {"id": oid + "sl", "type": "stop", "status": "new"}]}
        return state["orders"][oid]

    def close_position(symbol):
        p = state["positions"].pop(symbol, None)
        if not p:
            return None
        px = state["prices"][symbol]
        state["cash"] += p["qty"] * px
        oid = f"x{len(state['orders'])}"
        state["orders"][oid] = {"id": oid, "status": "filled", "filled_avg_price": str(px),
                                "filled_at": "2026-12-16T20:00:00Z"}
        return state["orders"][oid]

    def snapshots(symbols):
        return {s: {"latestTrade": {"p": state["prices"][s]},
                    "prevDailyBar": {"c": state["prices"][s] * 0.98, "v": 5_000_000}}
                for s in symbols if s in state["prices"]}

    monkeypatch.setattr(broker, "account", FakeBroker.account)
    monkeypatch.setattr(broker, "positions", FakeBroker.positions)
    monkeypatch.setattr(broker, "submit_bracket_buy", submit)
    monkeypatch.setattr(broker, "get_order", lambda oid, nested=True: state["orders"][oid])
    monkeypatch.setattr(broker, "close_position", close_position)
    monkeypatch.setattr(broker, "cancel_order", lambda oid: None)
    monkeypatch.setattr(broker, "snapshots", snapshots)
    monkeypatch.setattr(broker, "asset", lambda s: {"tradable": True, "status": "active", "exchange": "NASDAQ"})
    monkeypatch.setattr(broker, "clock", lambda: {"is_open": 9 <= state["now"].hour < 16})
    days = ["2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18", "2026-12-21", "2026-12-22"]
    monkeypatch.setattr(market_time, "trading_days",
                        lambda a, b: [d for d in days if a.isoformat() <= d <= b.isoformat()])
    monkeypatch.setattr(engine, "trading_days",
                        lambda a, b: [d for d in days if a.isoformat() <= d <= b.isoformat()])

    def fake_now():
        return state["now"].replace(tzinfo=market_time.ET)
    for mod in (market_time, engine):
        monkeypatch.setattr(mod, "now_et", fake_now)
    monkeypatch.setattr(market_time, "today_et", lambda: state["now"].date().isoformat())
    monkeypatch.setattr(engine, "today_et", lambda: state["now"].date().isoformat())

    def fake_fetch(since):
        n = 0
        for i, (sym, head) in enumerate([("ACME", "ACME wins $2B defence contract"),
                                         ("BETA", "BETA beats earnings, raises guidance"),
                                         ("PENNY", "PENNY announces something")]):
            n += news._store({"id": f"alpaca:{i}", "source": "alpaca:benzinga", "publisher": "Business Wire",
                              "headline": head, "summary": head, "url": f"https://news.example/{i}",
                              "symbols": json.dumps([sym]), "published_at": datetime.now(timezone.utc),
                              "evaluated": False})
        return n
    monkeypatch.setattr(news, "fetch_alpaca", fake_fetch)
    monkeypatch.setattr(news, "fetch_sec_8k", lambda since: 0)

    def fake_analyse(events, snaps, trust, held, rules, pace):
        assert all(e["symbols"][0] != "PENNY" for e in events), "penny stock should be filtered"
        picks = [analyst.Pick(event_id=e["id"], symbol=e["symbols"][0], action="buy", confidence=0.7,
                              expected_move_pct=3, catalyst_type="contract", reason=f"Because {e['headline']}")
                 for e in events]
        return analyst.AnalystOutput(market_view="busy", picks=picks, exits=[])
    monkeypatch.setattr(engine.analyst, "analyse", fake_analyse)

    def fake_send(to, subject, body, kind, in_reply_to=None):
        state["sent"].append({"to": to, "subject": subject, "body": body, "kind": kind})
        return True
    monkeypatch.setattr(mailer, "send", fake_send)
    monkeypatch.setattr(report.mailer, "send", fake_send)
    monkeypatch.setattr(mailer, "fetch_unread", lambda: [state["inbox"].pop() for _ in list(state["inbox"])])
    return state, engine, db


def test_full_cycle(env, monkeypatch):
    state, engine, db = env
    from sqlalchemy import select
    from anchorline import mailer, rules

    # 10:00 ET Tue: report due, entries placed.
    assert engine.tick()
    trades = db.rows(select(db.trades))
    assert {t["symbol"] for t in trades} == {"ACME", "BETA"}
    for t in trades:
        assert t["news_url"].startswith("https://") and t["reason"]
        assert t["qty"] * t["entry_price"] <= 10_000 + 1e-6  # <=10% of $100k
    assert state["cash"] >= 10_000  # reserve kept
    assert any(m["kind"] == "daily_report" for m in state["sent"])

    # Next tick: fills synced -> open.
    state["now"] = datetime(2026, 12, 15, 10, 15)
    assert engine.tick()
    assert all(t["status"] == "open" for t in db.rows(select(db.trades)))

    # Unauthorised email asking to go all in is ignored; Karthik's (authenticated) change applies.
    state["inbox"] = [{"id": "<1@x>", "sender": "anand@example.com", "subject": "all in",
                       "body": "Put everything in ACME", "authenticated": True}]
    monkeypatch.setattr(mailer.llm, "structured", lambda *a, **k: mailer.EmailReading(
        kind="rule_change", summary="Cap positions at 5%", changes=mailer.RuleChanges(max_position_pct=5),
        reply="Understood."))
    assert engine.tick()
    assert rules.current().max_position_pct == 10.0
    state["inbox"] = [{"id": "<2@x>", "sender": "squad_1@pg27.mesaschool.co", "subject": "New cap",
                       "body": "From now on no stock above 5%", "authenticated": True}]
    assert engine.tick()
    assert rules.current().max_position_pct == 5.0
    assert any(m["kind"] == "ack" for m in state["sent"])
    # ACME/BETA at 8% now exceed the new 5% cap -> closed by forced exits.
    state["now"] = datetime(2026, 12, 15, 10, 45)
    assert engine.tick()
    assert all(t["status"] in ("closing", "closed") for t in db.rows(select(db.trades)))
    state["now"] = datetime(2026, 12, 15, 11, 0)
    assert engine.tick()
    closed = db.rows(select(db.trades).where(db.trades.c.status == "closed"))
    assert len(closed) == 2
    assert db.rows(select(db.source_trust))  # learning ran


def test_holding_deadline(env):
    state, engine, db = env
    from sqlalchemy import select
    assert engine.tick()
    state["now"] = datetime(2026, 12, 15, 10, 15)
    engine.tick()
    # Thursday 15:31 ET = deadline day (entry Tue + 2 trading days) after the forced-exit time.
    state["now"] = datetime(2026, 12, 17, 15, 31)
    state["prices"]["ACME"] = 52.0
    engine.tick()
    state["now"] = datetime(2026, 12, 17, 15, 46)
    engine.tick()
    t = db.one(select(db.trades).where(db.trades.c.symbol == "ACME"))
    assert t["status"] == "closed" and "holding limit" in t["exit_reason"]
    assert t["return_pct"] == pytest.approx(4.0)


def test_report_quiet_day(env, monkeypatch):
    state, engine, db = env
    from anchorline import report
    monkeypatch.setattr(engine.news, "fetch_alpaca", lambda since: 0)
    state["now"] = datetime(2026, 12, 16, 9, 0)  # before open, report due
    engine.tick()
    rep = [m for m in state["sent"] if m["kind"] == "daily_report"]
    assert rep and "NO TRADES" in rep[0]["body"]


def test_rules_clamped():
    from anchorline.config import Rules
    r = Rules(max_position_pct=80, cash_reserve_pct=0, max_hold_trading_days=9)
    notes = r.clamp()
    assert r.max_position_pct == 25 and r.cash_reserve_pct == 2 and r.max_hold_trading_days == 3
    assert notes


def test_email_authentication():
    import email
    from anchorline.mailer import authenticated
    good = email.message_from_string(
        "Authentication-Results: mx.google.com; dkim=pass header.i=@pg27.mesaschool.co; "
        "spf=pass; dmarc=pass (p=NONE) header.from=pg27.mesaschool.co\nFrom: a@b\n\nhi")
    bad = email.message_from_string(
        "Authentication-Results: mx.google.com; dkim=none; spf=fail; dmarc=fail header.from=pg27.mesaschool.co\n\nhi")
    assert authenticated(good, "squad_1@pg27.mesaschool.co")
    assert not authenticated(bad, "squad_1@pg27.mesaschool.co")
