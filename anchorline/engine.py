"""The autonomous loop. `tick()` is safe to run every few minutes: every step is
idempotent, so a late or doubled scheduler run does no harm.

Order of work in a tick:
  1. Read the inbox (rule changes from Karthik take effect before trading).
  2. Sync trades with the broker (fills, stop/target exits) and learn from closed ones.
  3. Send the daily report if it is due.
  4. During market hours: forced exits (holding deadline, pilot end, size cap),
     then news -> analyst -> risk checks -> orders.
  5. Snapshot the portfolio for the dashboard.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import traceback
from datetime import date, datetime, timezone

from sqlalchemy import func, select, update

from . import analyst, broker, config, db, learning, mailer, news, report, rules
from .market_time import add_trading_days, hhmm, is_trading_day, now_et, today_et, trading_days

OPEN_STATES = ("pending", "open", "closing")


class Run:
    def __init__(self):
        self.lines: list[str] = []
        self.id = db.insert_row(db.runs, trading_day=today_et())

    def log(self, msg: str) -> None:
        line = f"{datetime.now(timezone.utc).strftime('%H:%M:%S')} {msg}"
        print(line, flush=True)
        self.lines.append(line)

    def finish(self, ok: bool) -> None:
        db.execute(update(db.runs).where(db.runs.c.id == self.id).values(
            finished_at=db.utcnow(), ok=ok, log="\n".join(self.lines)[-20000:]))


# --- Trade bookkeeping --------------------------------------------------------
def open_trades() -> list[dict]:
    return db.rows(select(db.trades).where(db.trades.c.status.in_(OPEN_STATES)))


def completed_count() -> int:
    r = db.one(select(func.count()).select_from(db.trades).where(db.trades.c.status == "closed"))
    return int(list(r.values())[0]) if r else 0


def _spy_price() -> float | None:
    try:
        return broker.last_price(broker.snapshots(["SPY"]).get("SPY", {}))
    except Exception:
        return None


def _mark_closed(t: dict, exit_price: float, exit_time, reason: str, log) -> None:
    entry = t["entry_price"] or exit_price
    qty = t["qty"] or 0
    ret = (exit_price / entry - 1) * 100 if entry else 0.0
    spy = _spy_price()
    bench = ((spy / t["benchmark_entry_price"] - 1) * 100) if spy and t["benchmark_entry_price"] else 0.0
    db.execute(update(db.trades).where(db.trades.c.id == t["id"]).values(
        status="closed", exit_price=exit_price, exit_time=exit_time or db.utcnow(),
        exit_reason=t.get("exit_reason") or reason, pnl=round((exit_price - entry) * qty, 2),
        return_pct=round(ret, 3), benchmark_return_pct=round(bench, 3)))
    log(f"closed {t['symbol']}: {ret:+.2f}% (SPY {bench:+.2f}%) - {t.get('exit_reason') or reason}")


def _ts(s: str | None):
    return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


def sync_trades(log) -> None:
    held = {p["symbol"]: p for p in broker.positions()}
    for t in open_trades():
        try:
            if t["status"] == "pending":
                o = broker.get_order(t["entry_order_id"])
                if o["status"] == "filled":
                    db.execute(update(db.trades).where(db.trades.c.id == t["id"]).values(
                        status="open", entry_price=float(o["filled_avg_price"]),
                        qty=float(o["filled_qty"]), entry_time=_ts(o["filled_at"])))
                    log(f"filled {t['symbol']} x{o['filled_qty']} @ {o['filled_avg_price']}")
                elif o["status"] in ("canceled", "expired", "rejected"):
                    db.execute(update(db.trades).where(db.trades.c.id == t["id"]).values(
                        status="cancelled", exit_reason=f"entry order {o['status']}"))
                continue
            if t["status"] == "open" and t["symbol"] not in held:
                o = broker.get_order(t["entry_order_id"])
                for leg in o.get("legs") or []:
                    if leg["status"] == "filled":
                        kind = "take-profit target hit" if leg["type"] == "limit" else "stop-loss hit"
                        _mark_closed(t, float(leg["filled_avg_price"]), _ts(leg["filled_at"]), kind, log)
                        break
                continue
            if t["status"] == "closing":
                if t["exit_order_id"]:
                    o = broker.get_order(t["exit_order_id"], nested=False)
                    if o["status"] == "filled":
                        _mark_closed(t, float(o["filled_avg_price"]), _ts(o["filled_at"]), "closed", log)
                    elif o["status"] in ("canceled", "expired", "rejected") and t["symbol"] in held:
                        db.execute(update(db.trades).where(db.trades.c.id == t["id"]).values(status="open"))
                elif t["symbol"] not in held:
                    o = broker.get_order(t["entry_order_id"])
                    legs = [l for l in o.get("legs") or [] if l["status"] == "filled"]
                    if legs:
                        _mark_closed(t, float(legs[0]["filled_avg_price"]), _ts(legs[0]["filled_at"]),
                                     "bracket exit", log)
        except broker.BrokerError as e:
            log(f"sync {t['symbol']} failed: {e}")


def close_trade(t: dict, reason: str, log) -> None:
    if t["status"] == "pending":
        broker.cancel_order(t["entry_order_id"])
    o = broker.close_position(t["symbol"])
    db.execute(update(db.trades).where(db.trades.c.id == t["id"]).values(
        status="closing", exit_order_id=(o or {}).get("id"), exit_reason=reason))
    log(f"closing {t['symbol']}: {reason}")


def close_symbol(symbol: str, reason: str, log=print) -> None:
    for t in open_trades():
        if t["symbol"] == symbol and t["status"] in ("open", "pending"):
            close_trade(t, reason, log)


def close_all(reason: str, log=print) -> None:
    for t in open_trades():
        if t["status"] in ("open", "pending"):
            close_trade(t, reason, log)


def forced_exits(r: rules.Rules, log) -> None:
    now = now_et()
    today = now.date().isoformat()
    late = now.time() >= hhmm(config.FORCED_EXIT_ET)
    equity = float(broker.account()["equity"])
    held = {p["symbol"]: p for p in broker.positions()}
    for t in open_trades():
        if t["status"] != "open":
            continue
        deadline = add_trading_days(t["entry_trading_day"], r.max_hold_trading_days - 1)
        p = held.get(t["symbol"])
        if today > deadline or (today == deadline and late):
            close_trade(t, f"holding limit: must be sold within {r.max_hold_trading_days} trading days "
                           f"(deadline {deadline})", log)
        elif today == config.PILOT_END and late and r.close_all_at_pilot_end:
            close_trade(t, "pilot ends today: closing so every trade is completed", log)
        elif t["symbol"] in r.blocked_symbols:
            close_trade(t, "symbol blocked by a rule change", log)
        elif p and float(p["market_value"]) > equity * r.max_position_pct / 100:
            close_trade(t, f"position grew above the {r.max_position_pct}% cap", log)


# --- New entries ---------------------------------------------------------------
def _asset_ok(symbol: str) -> bool:
    k = f"asset:{symbol}"
    cached = db.kv_get(k)
    if cached is None:
        a = broker.asset(symbol) or {}
        cached = bool(a.get("tradable") and a.get("status") == "active"
                      and a.get("exchange") in ("NYSE", "NASDAQ", "ARCA", "AMEX", "BATS"))
        db.kv_set(k, cached)
    return cached


def _snap_summary(raw: dict) -> dict | None:
    price = broker.last_price(raw)
    prev = (raw.get("prevDailyBar") or {})
    if not price or not prev.get("c"):
        return None
    return {"price": price, "chg_pct": (price / prev["c"] - 1) * 100,
            "dollar_vol": prev["c"] * prev.get("v", 0)}


def find_entries(r: rules.Rules, log) -> None:
    events = news.pending()
    if not events:
        log("no fresh news to evaluate")
        return
    held_syms = {t["symbol"] for t in open_trades()}
    today = today_et()
    traded_today = {t["symbol"] for t in db.rows(select(db.trades.c.symbol).where(
        db.trades.c.entry_trading_day == today))}

    cands, per_sym = [], {}
    for e in events:
        if not e["symbols"] or len(e["symbols"]) > 3:
            continue  # market round-ups mention many tickers: not a specific event
        sym = e["symbols"][0]
        if sym in r.blocked_symbols or (r.allowed_symbols and sym not in r.allowed_symbols):
            continue
        if per_sym.get(sym, 0) >= 2:
            continue
        per_sym[sym] = per_sym.get(sym, 0) + 1
        e["trust_key"] = learning.key(e["source"], e["publisher"])
        cands.append(e)
    snaps_raw = broker.snapshots(sorted({e["symbols"][0] for e in cands}))
    snaps = {s: v for s, v in ((s, _snap_summary(raw)) for s, raw in snaps_raw.items()) if v}
    cands = [e for e in cands if (s := snaps.get(e["symbols"][0]))
             and s["price"] >= r.min_price and s["dollar_vol"] >= r.min_avg_dollar_volume
             and _asset_ok(e["symbols"][0])][:60]
    ids_all = [e["id"] for e in events]
    if not cands:
        news.mark_evaluated(ids_all)
        log(f"{len(events)} news items, none passed liquidity/eligibility filters")
        _day_stats(today, reviewed=len(events), candidates=0)
        return

    trust = learning.all_trust()
    acct = broker.account()
    equity = float(acct["equity"])
    held = []
    pos = {p["symbol"]: p for p in broker.positions()}
    for t in open_trades():
        p = pos.get(t["symbol"])
        held.append({**t, "unrealised_pct": float(p["unrealized_plpc"]) * 100 if p else 0.0})
    trading_left = len([d for d in trading_days(date.fromisoformat(today), date.fromisoformat(config.PILOT_END))])
    done = completed_count()
    pace = (f"{done} trades completed so far, {len(held)} open; the committee wants at least "
            f"{config.MIN_COMPLETED_TRADES} completed by {config.PILOT_END} ({trading_left} trading day(s) "
            f"left incl. today). Do not lower your bar to hit the count.")
    out = analyst.analyse(cands, snaps, trust, held, r, pace)
    news.mark_evaluated(ids_all)
    if out is None:
        log("analyst declined this batch")
        return
    log(f"analyst: {out.market_view} | {len(out.picks)} picks, {len(out.exits)} exits")

    by_id = {e["id"]: e for e in cands}
    for x in out.exits:
        if x.symbol in held_syms:
            close_symbol(x.symbol, f"news-driven exit: {x.reason}", log)

    buys = []
    for p in out.picks:
        e = by_id.get(p.event_id)
        blocked = None
        if p.action != "buy":
            blocked = "analyst skipped"
        elif not e or p.symbol.upper() != e["symbols"][0]:
            blocked = "pick did not match a listed news item"
        adj = learning.adjusted_confidence(p.confidence, trust.get(e["trust_key"], 0.6)) if e else 0
        if not blocked and adj < r.min_confidence:
            blocked = f"confidence {adj:.2f} after source trust is below {r.min_confidence}"
        if not blocked and (p.symbol in held_syms or p.symbol in traded_today):
            blocked = "already held or traded today"
        did = db.insert_row(db.decisions, event_id=p.event_id, symbol=p.symbol.upper(), action=p.action,
                            confidence=p.confidence, reason=p.reason, blocked_by=blocked)
        if not blocked:
            buys.append((adj, p, e, did))

    buys.sort(key=lambda x: -x[0])
    reserve = equity * r.cash_reserve_pct / 100
    cash = float(acct["cash"])
    committed = 0.0
    opened_today = len(traded_today)
    executed = 0
    for adj, p, e, did in buys:
        sym = p.symbol.upper()
        stop = None
        if r.trading_paused:
            stop = "trading paused by rule"
        elif opened_today >= r.max_new_trades_per_day:
            stop = f"daily limit of {r.max_new_trades_per_day} new trades reached"
        elif len(open_trades()) >= r.max_open_positions:
            stop = f"{r.max_open_positions} open positions already"
        price = snaps[sym]["price"]
        qty = math.floor(equity * r.target_position_pct / 100 / price)
        notional = qty * price
        if not stop and qty < 1:
            stop = "share price too high for the position cap"
        if not stop and cash - committed - notional * 1.02 < reserve:
            stop = f"would breach the {r.cash_reserve_pct}% cash reserve"
        if not stop and notional > equity * r.max_position_pct / 100:
            stop = "would exceed the position cap"
        if stop:
            db.execute(update(db.decisions).where(db.decisions.c.id == did).values(blocked_by=stop))
            continue
        cid = "al-" + hashlib.sha1(f"{e['id']}|{sym}".encode()).hexdigest()[:20]
        try:
            o = broker.submit_bracket_buy(sym, qty, take_profit=price * (1 + r.take_profit_pct / 100),
                                          stop_loss=price * (1 - r.stop_loss_pct / 100), client_order_id=cid)
        except broker.BrokerError as err:
            db.execute(update(db.decisions).where(db.decisions.c.id == did).values(blocked_by=f"broker: {err}"[:500]))
            log(f"order {sym} failed: {err}")
            continue
        committed += notional
        opened_today += 1
        executed += 1
        reason = (f"{p.reason} [Catalyst: {p.catalyst_type}; analyst confidence {p.confidence:.2f}, "
                  f"after source trust {adj:.2f}; expected move {p.expected_move_pct:+.1f}%]")
        db.insert_row(db.trades, symbol=sym, status="pending", qty=qty, entry_order_id=o["id"],
                      entry_price=price, entry_time=db.utcnow(), entry_trading_day=today,
                      exit_deadline_day=add_trading_days(today, r.max_hold_trading_days - 1),
                      stop_price=round(price * (1 - r.stop_loss_pct / 100), 2),
                      target_price=round(price * (1 + r.take_profit_pct / 100), 2),
                      event_id=e["id"], news_source=e["source"], news_publisher=e["publisher"],
                      news_headline=e["headline"], news_url=e["url"], reason=reason,
                      confidence=p.confidence, expected_move_pct=p.expected_move_pct,
                      benchmark_entry_price=_spy_price())
        db.execute(update(db.decisions).where(db.decisions.c.id == did).values(executed=True))
        held_syms.add(sym)
        log(f"BUY {sym} x{qty} (~${notional:,.0f}) on '{e['headline'][:80]}'")
    _day_stats(today, reviewed=len(events), candidates=len(cands), picks=len(buys),
               executed=executed, market_view=out.market_view)


def _day_stats(day: str, **inc) -> None:
    k = f"stats:{day}"
    s = db.kv_get(k, {}) or {}
    for key, v in inc.items():
        if isinstance(v, (int, float)):
            s[key] = s.get(key, 0) + v
        else:
            s.setdefault("market_views", []).append(v)
    db.kv_set(k, s)


def snapshot() -> None:
    acct = broker.account()
    pos = broker.positions()
    db.insert_row(db.snapshots, trading_day=today_et(), equity=float(acct["equity"]),
                  cash=float(acct["cash"]), positions_value=sum(float(p["market_value"]) for p in pos),
                  positions_json=json.dumps([{k: p[k] for k in ("symbol", "qty", "market_value",
                                              "unrealized_pl", "unrealized_plpc", "current_price")} for p in pos]))


def _in_pilot(day: str) -> bool:
    if os.environ.get("ALLOW_TRADING_OUTSIDE_PILOT") == "1":
        return True
    return config.PILOT_START <= day <= config.PILOT_END


# --- Main ------------------------------------------------------------------
def tick() -> bool:
    run = Run()
    log = run.log
    ok = True
    try:
        r = rules.current()
        clk = broker.clock()
        now = now_et()
        today = now.date().isoformat()
        log(f"tick {now:%Y-%m-%d %H:%M} ET | market {'OPEN' if clk['is_open'] else 'closed'}")

        try:
            mailer.process_inbox(log, close_symbols=lambda s, why: close_symbol(s, why, log),
                                 close_all=lambda why: close_all(why, log))
        except Exception as e:
            log(f"inbox failed: {e}")
        r = rules.current()  # an email may have changed the rules

        sync_trades(log)
        learning.learn_from_closed_trades(log)
        news.ingest(log)

        trading_day = is_trading_day(now.date())
        if trading_day and _in_pilot(today) and now.time() >= hhmm(config.REPORT_TIME_ET) \
                and not db.kv_get(f"report_sent:{today}"):
            if report.send_daily(today, log):
                db.kv_set(f"report_sent:{today}", True)

        if clk["is_open"]:
            forced_exits(r, log)
            in_window = hhmm(config.ENTRY_START_ET) <= now.time() <= hhmm(config.ENTRY_END_ET)
            if in_window and _in_pilot(today) and not r.trading_paused:
                find_entries(r, log)
            elif r.trading_paused:
                log("trading paused by rule; no new entries")
            snapshot()
        elif today >= config.PILOT_END and now.time() >= hhmm("16:30") \
                and not db.kv_get("final_report_sent") and trading_day:
            sync_trades(log)
            learning.learn_from_closed_trades(log)
            if report.send_final(log):
                db.kv_set("final_report_sent", True)
    except Exception:
        ok = False
        log("ERROR " + traceback.format_exc())
    finally:
        run.finish(ok)
    return ok
