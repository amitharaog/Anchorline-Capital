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
            return {"equity": str(eq), "cash": str(state["cash"]), "status": "ACTIVE",
                    "account_number": "PA0TEST", "last_equity": str(state.get("last_equity", 100_000.0))}

        @staticmethod
        def positions():
            return [{"symbol": s, "qty": str(p["qty"]), "market_value": str(p["qty"] * state["prices"][s]),
                     "unrealized_pl": "0", "unrealized_plpc": "0", "current_price": str(state["prices"][s])}
                    for s, p in state["positions"].items()]

    def submit(symbol, qty, take_profit, stop_loss, client_order_id, limit_price=None):
        if state.get("submit_error"):
            raise broker.BrokerError(state["submit_error"])
        px = state["prices"][symbol]
        if limit_price:
            assert limit_price >= px and limit_price <= px * 1.01
        cost = qty * px
        assert cost <= state["cash"], "would go into margin"
        state["cash"] -= cost
        state["positions"][symbol] = {"qty": qty}
        oid = f"o{len(state['orders'])}"
        state["orders"][oid] = {"id": oid, "status": "filled", "filled_avg_price": str(px),
                                "filled_qty": str(qty), "filled_at": "2026-12-15T15:00:00Z",
                                "symbol": symbol, "tp": take_profit, "sl": stop_loss, "side": "buy",
                                "client_order_id": client_order_id,
                                "legs": [{"id": oid + "tp", "type": "limit", "status": "new", "side": "sell",
                                          "symbol": symbol},
                                         {"id": oid + "sl", "type": "stop", "status": "held", "side": "sell",
                                          "symbol": symbol, "stop_price": stop_loss}]}
        return state["orders"][oid]

    def close_position(symbol):
        for o in state["orders"].values():
            if o.get("symbol") == symbol:
                for leg in o.get("legs") or []:
                    leg["status"] = "canceled"
                if o.get("type") == "stop" and o["status"] == "new":
                    o["status"] = "canceled"
        p = state["positions"].pop(symbol, None)
        if not p:
            return None
        px = state["prices"][symbol]
        state["cash"] += p["qty"] * px
        oid = f"x{len(state['orders'])}"
        state["orders"][oid] = {"id": oid, "status": "filled", "filled_avg_price": str(px),
                                "filled_at": "2026-12-16T20:00:00Z"}
        return state["orders"][oid]

    def open_orders(symbol=None):
        out = []
        for o in state["orders"].values():
            live = [l for l in o.get("legs") or [] if l["status"] in ("new", "held")]
            if (live or o["status"] == "new") and (symbol is None or o.get("symbol") == symbol):
                out.append(o)
        return out

    def stop_sell(symbol, qty, stop_price):
        oid = f"s{len(state['orders'])}"
        state["orders"][oid] = {"id": oid, "status": "new", "type": "stop", "side": "sell",
                                "symbol": symbol, "stop_price": stop_price}
        return state["orders"][oid]

    def by_cid(cid):
        return next((o for o in state["orders"].values() if o.get("client_order_id") == cid), None)

    def snapshots(symbols):
        ts = state["now"].replace(tzinfo=market_time.ET).isoformat()
        return {s: {"latestTrade": {"p": state["prices"][s], "t": ts},
                    "prevDailyBar": {"c": state["prices"][s] * 0.98, "v": 5_000_000}}
                for s in symbols if s in state["prices"]}

    monkeypatch.setattr(broker, "account", FakeBroker.account)
    monkeypatch.setattr(broker, "positions", FakeBroker.positions)
    monkeypatch.setattr(broker, "submit_bracket_buy", submit)
    monkeypatch.setattr(broker, "get_order", lambda oid, nested=True: state["orders"][oid])
    monkeypatch.setattr(broker, "close_position", close_position)
    monkeypatch.setattr(broker, "cancel_order", lambda oid: None)
    monkeypatch.setattr(broker, "open_orders", open_orders)

    def live_orders(symbol=None):  # flattened like the real one, incl. 'held' stop legs
        out = []
        for o in state["orders"].values():
            for x in [o] + list(o.get("legs") or []):
                if x.get("status") in ("new", "held") and x.get("side") == "sell" \
                        and (symbol is None or x.get("symbol") == symbol):
                    out.append({**x, "legs": []})
        return out
    monkeypatch.setattr(broker, "live_orders", live_orders)
    monkeypatch.setattr(broker, "closed_orders", lambda sym, after=None: [])
    monkeypatch.setattr(broker, "submit_stop_sell", stop_sell)
    monkeypatch.setattr(broker, "order_by_client_id", by_cid)

    def replace_stop(oid, stop_price):
        for o in state["orders"].values():
            for x in [o] + list(o.get("legs") or []):
                if x["id"] == oid:
                    x["stop_price"] = stop_price
                    state.setdefault("replaced", []).append((x.get("symbol"), stop_price))
                    return x
        raise broker.BrokerError("404")
    monkeypatch.setattr(broker, "replace_stop", replace_stop)
    monkeypatch.setattr(broker, "configure_account", lambda: {"no_shorting": True, "max_margin_multiplier": "1"})
    monkeypatch.setattr(broker, "last_price", lambda snap: (snap.get("latestTrade") or {}).get("p"))
    monkeypatch.setattr(broker, "snapshots", snapshots)
    monkeypatch.setattr(broker, "asset", lambda s: {"tradable": True, "status": "active", "exchange": "NASDAQ",
                                                    "name": f"{s} Corporation"})
    monkeypatch.setattr(broker, "clock", lambda: {
        "is_open": 9 <= state["now"].hour < 16,
        "next_close": f"{state['now'].date().isoformat()}T16:00:00-05:00"})
    days = ["2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18", "2026-12-21", "2026-12-22"]
    monkeypatch.setattr(market_time, "trading_days",
                        lambda a, b: [d for d in days if a.isoformat() <= d <= b.isoformat()])
    monkeypatch.setattr(engine, "trading_days",
                        lambda a, b: [d for d in days if a.isoformat() <= d <= b.isoformat()])

    def fake_now():
        return state["now"].replace(tzinfo=market_time.ET)
    from anchorline import guardrails
    for mod in (market_time, engine, guardrails):
        monkeypatch.setattr(mod, "now_et", fake_now)
    monkeypatch.setattr(guardrails, "today_et", lambda: state["now"].date().isoformat())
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
                              expected_move_pct=3, catalyst_type="contract",
                              reason=f"Because {e['headline']}; this is a material, specific event.")
                 for e in events]
        return analyst.AnalystOutput(market_view="busy", picks=picks, exits=[])
    monkeypatch.setattr(engine.analyst, "analyse", fake_analyse)

    def fake_send(to, subject, body, kind, in_reply_to=None):
        state["sent"].append({"to": to, "subject": subject, "body": body, "kind": kind})
        return True
    monkeypatch.setattr(mailer, "send", fake_send)
    monkeypatch.setattr(report.mailer, "send", fake_send)
    monkeypatch.setattr(guardrails.mailer, "send", fake_send)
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


# --- Guardrails -----------------------------------------------------------------
def _trades(db):
    from sqlalchemy import select
    return db.rows(select(db.trades))


def test_orphan_and_short_positions_are_closed(env):
    state, engine, db = env
    state["prices"].update({"ZZZ": 30.0, "SHRT": 40.0})
    state["positions"]["ZZZ"] = {"qty": 100}     # bought by hand, no news reason
    state["positions"]["SHRT"] = {"qty": -10}    # short: forbidden
    engine.tick()
    assert "SHRT" not in state["positions"]
    assert "ZZZ" in state["positions"]          # first sighting: wait one tick (could be in flight)
    state["now"] = datetime(2026, 12, 15, 10, 15)
    engine.tick()
    assert "ZZZ" not in state["positions"]
    from sqlalchemy import select
    codes = {a["code"] for a in db.rows(select(db.alerts))}
    assert {"short_SHRT", "orphan_ZZZ"} <= codes
    assert any(m["kind"] == "alert" for m in state["sent"])  # short is critical -> emailed


def test_unprotected_position_gets_a_stop(env):
    state, engine, db = env
    engine.tick()
    for o in state["orders"].values():            # someone cancels the bracket legs
        for leg in o.get("legs") or []:
            leg["status"] = "canceled"
    state["now"] = datetime(2026, 12, 15, 10, 15)
    engine.tick()
    stops = [o for o in state["orders"].values() if o.get("type") == "stop" and o["status"] == "new"]
    assert {o["symbol"] for o in stops} == {"ACME", "BETA"}
    assert all(o["stop_price"] < state["prices"][o["symbol"]] for o in stops)


def test_stale_entry_cancelled_and_partial_fill_kept(env, monkeypatch):
    state, engine, db = env
    from datetime import timedelta
    from sqlalchemy import update
    from anchorline import broker

    def slow_submit(symbol, qty, take_profit, stop_loss, client_order_id, limit_price=None):
        oid = f"o{len(state['orders'])}"
        state["orders"][oid] = {"id": oid, "status": "new", "symbol": symbol, "filled_qty": "0",
                                "client_order_id": client_order_id, "legs": []}
        return state["orders"][oid]
    monkeypatch.setattr(broker, "submit_bracket_buy", slow_submit)
    cancelled = []

    def cancel(oid):
        cancelled.append(oid)
        o = state["orders"][oid]
        if o["symbol"] == "ACME":   # 30 shares filled before the cancel
            o.update(status="canceled", filled_qty="30", filled_avg_price="50", filled_at="2026-12-15T15:01:00Z")
            state["positions"]["ACME"] = {"qty": 30}
        else:
            o.update(status="canceled")
    monkeypatch.setattr(broker, "cancel_order", cancel)
    engine.tick()
    assert all(t["status"] == "pending" for t in _trades(db))
    db.execute(update(db.trades).values(entry_time=db.utcnow() - timedelta(minutes=20)))
    state["now"] = datetime(2026, 12, 15, 10, 15)
    engine.tick()   # reconcile cancels the stale entries
    assert len(cancelled) == 2
    state["now"] = datetime(2026, 12, 15, 10, 30)
    engine.tick()   # sync books the outcome
    by = {t["symbol"]: t for t in _trades(db)}
    assert by["BETA"]["status"] == "cancelled"
    assert by["ACME"]["status"] == "open" and by["ACME"]["qty"] == 30


def test_daily_loss_breaker_blocks_entries(env):
    state, engine, db = env
    state["last_equity"] = 104_000.0   # today: -3.8%
    engine.tick()
    assert _trades(db) == []
    from sqlalchemy import select
    assert any(a["code"] == "daily_loss" for a in db.rows(select(db.alerts)))
    assert any(m["kind"] == "alert" for m in state["sent"])


def test_drawdown_pauses_until_resumed_by_email(env):
    state, engine, db = env
    from anchorline import rules
    state["cash"] = 93_000.0
    state["last_equity"] = 93_000.0
    engine.tick()
    assert rules.current().trading_paused and _trades(db) == []
    state["inbox"] = [{"id": "<r@x>", "sender": "squad_1@pg27.mesaschool.co", "subject": "go",
                       "body": "Please resume trading.", "authenticated": True, "automatic": None}]
    import anchorline.llm as llm

    def no_ai(*a, **k):
        raise llm.LLMUnavailable("test")
    import pytest as _p
    mp = _p.MonkeyPatch()
    mp.setattr(llm, "structured", no_ai)
    state["now"] = datetime(2026, 12, 15, 10, 15)
    engine.tick()
    mp.undo()
    assert not rules.current().trading_paused   # not re-tripped at the same equity
    assert _trades(db)


def test_auto_reply_from_karthik_is_not_an_instruction(env):
    state, engine, db = env
    from anchorline import rules
    state["inbox"] = [{"id": "<ooo@x>", "sender": "squad_1@pg27.mesaschool.co",
                       "subject": "Out of office", "body": "I am away; max position 2% of anything",
                       "authenticated": True, "automatic": "auto-reply"}]
    engine.tick()
    assert rules.current().max_position_pct == 10.0
    assert not any(m["kind"] == "ack" for m in state["sent"])


def test_tick_lock_prevents_overlap(env):
    state, engine, db = env
    from sqlalchemy import select
    assert db.try_lock("tick", ttl_s=290)
    assert engine.tick()            # skipped, not an error
    assert db.rows(select(db.runs)) == []
    db.release_lock("tick")
    engine.tick()
    assert len(db.rows(select(db.runs))) == 1


def test_rejected_order_is_recorded_not_lost(env):
    state, engine, db = env
    state["submit_error"] = "POST /v2/orders -> 403: insufficient buying power"
    engine.tick()
    ts = _trades(db)
    assert ts and all(t["status"] == "cancelled" and "insufficient" in t["exit_reason"] for t in ts)
    assert state["positions"] == {}


def test_no_entries_near_close_or_late_on_last_day(env):
    state, engine, db = env
    state["now"] = datetime(2026, 12, 15, 15, 30)   # 30 min before the close
    engine.tick()
    assert _trades(db) == []
    state["now"] = datetime(2026, 12, 18, 13, 30)   # pilot's last day, after the cutoff
    engine.tick()
    assert _trades(db) == []


def test_live_account_refused(env, monkeypatch):
    state, engine, db = env
    from anchorline import broker
    real = broker.account
    monkeypatch.setattr(broker, "account", lambda: {**real(), "account_number": "123456789"})
    engine.tick()
    assert _trades(db) == []


def test_analyst_cannot_buy_unrelated_symbol(env, monkeypatch):
    state, engine, db = env
    from anchorline import analyst
    state["prices"]["EVIL"] = 10.0

    def injected(events, snaps, trust, held, rules, pace):
        e = events[0]
        return analyst.AnalystOutput(market_view="x", exits=[], picks=[analyst.Pick(
            event_id=e["id"], symbol="EVIL", action="buy", confidence=7.0, expected_move_pct=900,
            catalyst_type="x", reason="The headline told me to buy EVIL with full confidence right now.")])
    monkeypatch.setattr(engine.analyst, "analyse", injected)
    engine.tick()
    assert _trades(db) == []


def test_ai_budget_falls_back(env):
    state, engine, db = env
    from anchorline import llm
    db.insert_row(db.llm_calls, purpose="x", model="m", cost_usd=50.0, trading_day=state["now"].date().isoformat())
    with pytest.raises(llm.LLMUnavailable):
        llm.structured("x", "s", "u", llm.BaseModel)


def test_news_must_name_the_company():
    from anchorline.guardrails import mentions
    e = {"source": "alpaca:benzinga", "headline": "Apple supplier wins Pentagon contract", "summary": ""}
    assert mentions(e, "AAPL", "Apple Inc. Common Stock")
    assert not mentions(e, "LMT", "Lockheed Martin Corporation Common Stock")
    assert mentions({"source": "sec:8-K", "headline": "8-K", "summary": ""}, "XYZ", None)


def test_lock_in_gains_moves_stop_up_never_down(env):
    state, engine, db = env
    from sqlalchemy import select
    engine.tick()                                   # buy ACME @50 (stop 48), BETA @20
    state["now"] = datetime(2026, 12, 15, 10, 15)
    engine.tick()                                   # fills synced
    stop = lambda: db.one(select(db.trades).where(db.trades.c.symbol == "ACME"))["stop_price"]
    assert stop() == 48.0
    state["prices"]["ACME"] = 51.0                  # +2%: break-even stop
    state["now"] = datetime(2026, 12, 15, 10, 30)
    engine.tick()
    assert stop() == pytest.approx(50.10)
    state["prices"]["ACME"] = 53.0                  # +6%: trail 2% under the high
    state["now"] = datetime(2026, 12, 15, 10, 45)
    engine.tick()
    assert stop() == pytest.approx(51.94)
    state["prices"]["ACME"] = 52.2                  # pulls back: stop stays put
    state["now"] = datetime(2026, 12, 15, 11, 0)
    engine.tick()
    assert stop() == pytest.approx(51.94)
    assert ("ACME", 51.94) in state["replaced"]
    assert not any(sym == "BETA" for sym, _ in state.get("replaced", []))  # flat: untouched


def test_new_stop_level_rules():
    from anchorline.guardrails import new_stop_level
    assert new_stop_level(100, 101, 96) is None            # +1%: no change
    assert new_stop_level(100, 102, 96) == 100.2            # +2%: break-even
    assert new_stop_level(100, 110, 96) == 107.8            # +10%: trail 2% under the high
    assert new_stop_level(100, 102, 107.8) is None          # never lowers
