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
import time
import traceback
from datetime import date, datetime, timezone

from sqlalchemy import func, select, update

from . import analyst, broker, config, db, guardrails, learning, mailer, news, report, rules
from .market_time import add_trading_days, hhmm, is_trading_day, now_et, today_et, trading_days

OPEN_STATES = ("submitting", "pending", "open", "closing")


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


def _upd(t: dict, **values) -> None:
    db.execute(update(db.trades).where(db.trades.c.id == t["id"]).values(**values))


def _sold_at_broker(t: dict) -> dict | None:
    """The filled sell order that ended this trade (bracket leg, protective stop or manual)."""
    after = t["entry_time"].isoformat() if t.get("entry_time") else None
    for o in broker.closed_orders(t["symbol"], after):
        for x in [o] + list(o.get("legs") or []):
            if x.get("side") == "sell" and x.get("status") == "filled":
                return x
    return None


def sync_trades(log) -> None:
    held = {p["symbol"]: p for p in broker.positions()}
    for t in open_trades():
        try:
            if t["status"] == "submitting":
                # The order call failed or timed out: did it reach the broker anyway?
                o = broker.order_by_client_id(t["client_order_id"]) if t["client_order_id"] else None
                if o:
                    _upd(t, status="pending", entry_order_id=o["id"])
                    log(f"recovered order for {t['symbol']} by client id")
                else:
                    _upd(t, status="cancelled", exit_reason="order never reached the broker")
                continue
            if t["status"] == "pending":
                o = broker.get_order(t["entry_order_id"])
                filled = float(o.get("filled_qty") or 0)
                if o["status"] == "filled":
                    _upd(t, status="open", entry_price=float(o["filled_avg_price"]),
                         qty=filled, entry_time=_ts(o["filled_at"]))
                    log(f"filled {t['symbol']} x{o['filled_qty']} @ {o['filled_avg_price']}")
                elif o["status"] in ("canceled", "expired", "rejected"):
                    if filled > 0:  # partly filled, rest cancelled: keep what we own
                        _upd(t, status="open", entry_price=float(o["filled_avg_price"]), qty=filled,
                             entry_time=_ts(o.get("filled_at")) or t["entry_time"])
                        log(f"partial fill {t['symbol']} x{filled:g}; rest {o['status']}")
                    else:
                        _upd(t, status="cancelled", exit_reason=f"entry order {o['status']} (not filled)")
                        log(f"entry for {t['symbol']} {o['status']} without a fill")
                continue
            if t["status"] in ("open", "closing") and t["symbol"] not in held:
                sold = None
                if t["status"] == "closing" and t["exit_order_id"]:
                    o = broker.get_order(t["exit_order_id"], nested=False)
                    sold = o if o["status"] == "filled" else None
                sold = sold or _sold_at_broker(t)
                if sold:
                    px = float(sold["filled_avg_price"])
                    is_stop = sold.get("type") in ("stop", "stop_limit", "trailing_stop")
                    kind = t.get("exit_reason") or (
                        "take-profit target hit" if sold.get("type") == "limit"
                        else "gain locked in: raised stop hit" if is_stop and px >= (t["entry_price"] or 0)
                        else "stop-loss hit" if is_stop
                        else "sold")
                    _mark_closed(t, float(sold["filled_avg_price"]), _ts(sold.get("filled_at")), kind, log)
                    db.kv_set(f"vanished:{t['id']}", None)
                else:
                    # Shares gone but no sell found yet (broker lag). Give it a few ticks, then
                    # close the book at the last price so the record does not stay open forever.
                    n = (db.kv_get(f"vanished:{t['id']}") or 0) + 1
                    db.kv_set(f"vanished:{t['id']}", n)
                    if n >= 4:
                        px = broker.last_price(broker.snapshots([t["symbol"]]).get(t["symbol"], {})) \
                            or t["entry_price"]
                        _upd(t, exit_reason="position no longer at broker; exit price estimated")
                        t["exit_reason"] = "position no longer at broker; exit price estimated"
                        _mark_closed(t, px, None, t["exit_reason"], log)
                        guardrails.alert(f"vanished_{t['symbol']}", f"{t['symbol']} disappeared from the "
                                         "broker without a matching sell order; booked at the last price.",
                                         log=log)
                continue
            if t["status"] == "closing" and t["exit_order_id"]:
                o = broker.get_order(t["exit_order_id"], nested=False)
                if o["status"] in ("canceled", "expired", "rejected"):
                    _upd(t, status="open", exit_order_id=None)  # forced exits will try again
        except broker.BrokerError as e:
            log(f"sync {t['symbol']} failed: {e}")


def close_trade(t: dict, reason: str, log) -> None:
    if t["status"] == "pending" and t["entry_order_id"]:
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


def forced_exits(r: rules.Rules, clk: dict, log) -> None:
    """Time and size exits. Deadline exits start well before the close so that several
    scheduler runs get a chance even if some are late or lost."""
    now = now_et()
    today = now.date().isoformat()
    mtc = guardrails.minutes_to_close(clk)
    late = mtc is not None and mtc <= config.FORCED_EXIT_MIN_BEFORE_CLOSE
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
        elif today >= config.PILOT_END and late and r.close_all_at_pilot_end:
            close_trade(t, "pilot ends today: closing so every trade is completed", log)
        elif t["symbol"] in r.blocked_symbols:
            close_trade(t, "symbol blocked by a rule change", log)
        elif p and float(p["market_value"]) > equity * r.max_position_pct / 100:
            close_trade(t, f"position grew above the {r.max_position_pct}% cap", log)


# --- New entries ---------------------------------------------------------------
def _asset(symbol: str) -> dict:
    k = f"asset2:{symbol}"
    cached = db.kv_get(k)
    if cached is None:
        a = broker.asset(symbol) or {}
        cached = {"ok": bool(a.get("tradable") and a.get("status") == "active"
                             and a.get("exchange") in ("NYSE", "NASDAQ", "ARCA", "AMEX", "BATS")),
                  "name": a.get("name")}
        db.kv_set(k, cached)
    return cached


def _asset_ok(symbol: str) -> bool:
    return _asset(symbol)["ok"]


def _snap_summary(raw: dict) -> dict | None:
    price = broker.last_price(raw)
    prev = (raw.get("prevDailyBar") or {})
    if not price or not prev.get("c"):
        return None
    return {"price": price, "chg_pct": (price / prev["c"] - 1) * 100,
            "dollar_vol": prev["c"] * prev.get("v", 0), "quote_problem": guardrails.quote_problem(raw)}


def find_entries(r: rules.Rules, log) -> None:
    events = news.pending()
    if not events:
        log("no fresh news to evaluate")
        return
    held_syms = {t["symbol"] for t in open_trades()}
    today = today_et()
    traded_today = {t["symbol"] for t in db.rows(select(db.trades.c.symbol).where(
        db.trades.c.entry_trading_day == today, db.trades.c.status != "cancelled"))}
    used_events = guardrails.traded_event_ids()
    cooldown = guardrails.stopped_out_recently()

    cands, per_sym = [], {}
    for e in events:
        if not e["symbols"] or len(e["symbols"]) > 3:
            continue  # market round-ups mention many tickers: not a specific event
        sym = e["symbols"][0]
        if sym in r.blocked_symbols or (r.allowed_symbols and sym not in r.allowed_symbols):
            continue
        if e["id"] in used_events or sym in cooldown:
            continue  # one trade per news event; no re-entry right after a stop-loss
        if per_sym.get(sym, 0) >= 2:
            continue
        per_sym[sym] = per_sym.get(sym, 0) + 1
        e["trust_key"] = learning.key(e["source"], e["publisher"])
        cands.append(e)
    snaps_raw = broker.snapshots(sorted({e["symbols"][0] for e in cands}))
    snaps = {s: v for s, v in ((s, _snap_summary(raw)) for s, raw in snaps_raw.items()) if v}

    def eligible(e: dict) -> bool:
        sym = e["symbols"][0]
        s = snaps.get(sym)
        if not s or s["price"] < r.min_price or s["dollar_vol"] < r.min_avg_dollar_volume:
            return False
        if s["quote_problem"] or abs(s["chg_pct"]) > config.MAX_DAY_MOVE_PCT:
            return False  # stale/wide quote, or a move so big the data or a halt is suspect
        a = _asset(sym)
        return a["ok"] and guardrails.mentions(e, sym, a.get("name"))
    cands = [e for e in cands if eligible(e)][:60]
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
    seen_events = set()
    for p in out.picks:
        e = by_id.get(p.event_id)
        p.confidence = min(max(float(p.confidence), 0.0), 0.95)          # model output is untrusted
        p.expected_move_pct = min(max(float(p.expected_move_pct), -50.0), 50.0)
        blocked = None
        if p.action != "buy":
            blocked = "analyst skipped"
        elif not e or p.symbol.upper() != e["symbols"][0]:
            blocked = "pick did not match a listed news item"
        elif p.event_id in seen_events:
            blocked = "second pick on the same news item"
        elif len((p.reason or "").strip()) < 40:
            blocked = "written reason too short to be checked"
        seen_events.add(p.event_id)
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
        budget = min(equity * r.target_position_pct / 100, config.HARD_MAX_ORDER_USD)
        limit = round(price * (1 + config.ENTRY_LIMIT_SLIPPAGE_PCT / 100), 2)
        qty = math.floor(budget / limit)
        notional = qty * limit  # worst-case fill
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
        reason = (f"{p.reason} [Catalyst: {p.catalyst_type}; analyst confidence {p.confidence:.2f}, "
                  f"after source trust {adj:.2f}; expected move {p.expected_move_pct:+.1f}%; "
                  f"source: {e['publisher'] or e['source']}]")
        sl, tp = round(price * (1 - r.stop_loss_pct / 100), 2), round(price * (1 + r.take_profit_pct / 100), 2)
        # Record first, then send: if we crash in between, the next tick finds the order by its
        # client id instead of leaving an unexplained position at the broker.
        tid = db.insert_row(db.trades, symbol=sym, status="submitting", qty=qty, client_order_id=cid,
                            entry_price=price, entry_time=db.utcnow(), entry_trading_day=today,
                            exit_deadline_day=add_trading_days(today, r.max_hold_trading_days - 1),
                            stop_price=sl, target_price=tp,
                            event_id=e["id"], news_source=e["source"], news_publisher=e["publisher"],
                            news_headline=e["headline"], news_url=e["url"], reason=reason,
                            confidence=p.confidence, expected_move_pct=p.expected_move_pct,
                            benchmark_entry_price=_spy_price())
        try:
            o = broker.submit_bracket_buy(sym, qty, take_profit=tp, stop_loss=sl, client_order_id=cid,
                                          limit_price=limit)
        except Exception as err:  # noqa: BLE001 - any failure: check whether it went through
            try:
                o = broker.order_by_client_id(cid)
            except Exception:
                o = None
            if not o:
                db.execute(update(db.trades).where(db.trades.c.id == tid).values(
                    status="cancelled", exit_reason=f"order rejected: {err}"[:500]))
                db.execute(update(db.decisions).where(db.decisions.c.id == did).values(
                    blocked_by=f"broker: {err}"[:500]))
                log(f"order {sym} failed: {err}")
                continue
        db.execute(update(db.trades).where(db.trades.c.id == tid).values(status="pending", entry_order_id=o["id"]))
        committed += notional
        opened_today += 1
        executed += 1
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
def _maybe_report(today: str, now, trading_day: bool, log) -> None:
    if not (trading_day and _in_pilot(today) and now.time() >= hhmm(config.REPORT_TIME_ET)):
        return
    if db.kv_get(f"report_sent:{today}"):
        return
    tries = db.kv_get(f"report_tries:{today}") or 0
    if tries >= 6:
        return  # stop hammering a broken mailbox; the alert below already says so
    db.kv_set(f"report_tries:{today}", tries + 1)
    if report.send_daily(today, log):
        db.kv_set(f"report_sent:{today}", True)
    elif tries + 1 >= 3:
        guardrails.alert("report_failed", f"Daily report for {today} could not be sent after "
                         f"{tries + 1} tries (check SYSTEM_EMAIL / SYSTEM_EMAIL_PASSWORD).", log=log)


def tick() -> bool:
    """One pass. Each phase is isolated: a failure in news or email cannot stop exits."""
    if not db.try_lock("tick", ttl_s=290):
        print("another tick is running; skipped", flush=True)
        return True
    started = time.monotonic()
    run = Run()
    log = run.log
    ok = True

    def phase(name, fn, on_error=None):
        nonlocal ok
        try:
            return fn()
        except Exception:
            ok = False
            log(f"ERROR in {name}: " + traceback.format_exc()[-1500:])
            return on_error

    try:
        r = rules.current()
        clk = broker.clock()
        now = now_et()
        today = now.date().isoformat()
        log(f"tick {now:%Y-%m-%d %H:%M} ET | market {'OPEN' if clk['is_open'] else 'closed'}")

        phase("broker settings", lambda: guardrails.configure_broker(log))
        phase("inbox", lambda: mailer.process_inbox(
            log, close_symbols=lambda s, why: close_symbol(s, why, log),
            close_all=lambda why: close_all(why, log)))
        r = rules.current()  # an email may have changed the rules

        phase("sync", lambda: sync_trades(log))
        phase("reconcile", lambda: guardrails.reconcile(r, clk["is_open"], log))
        phase("learning", lambda: learning.learn_from_closed_trades(log))
        trading_day = is_trading_day(now.date())
        phase("report", lambda: _maybe_report(today, now, trading_day, log))
        phase("news", lambda: news.ingest(log))

        if clk["is_open"]:
            phase("forced exits", lambda: forced_exits(r, clk, log))
            phase("lock in gains", lambda: guardrails.lock_in_gains(log))
            r = rules.current()  # a breaker may pause trading
            block = None if _in_pilot(today) else "outside the pilot window"
            block = block or phase("entry checks", lambda: guardrails.entry_block(r, clk, log),
                                   on_error="entry checks failed")
            if not block and time.monotonic() - started > config.TICK_TIME_BUDGET_S - 140:
                block = "tick running long; leaving entries to the next run"
            if block:
                log(f"no new entries: {block}")
            else:
                phase("entries", lambda: find_entries(r, log))
            phase("snapshot", snapshot)
        elif today >= config.PILOT_END and now.time() >= hhmm("16:30") \
                and not db.kv_get("final_report_sent") and trading_day:
            if report.send_final(log):
                db.kv_set("final_report_sent", True)
    except Exception:
        ok = False
        log("ERROR " + traceback.format_exc())
    finally:
        run.finish(ok)
        db.release_lock("tick")
    return ok
