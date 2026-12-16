"""Guardrails: checks that run on every tick, whatever the analyst says.

The analyst (AI or rule-based) only proposes. This module makes sure that what
actually sits in the broker account matches the pilot's rules and our own
records, and stops new buying when something looks wrong. See GUARDRAILS.md
for the failure scenarios each check answers.

Three kinds of guardrail live here:
  * account checks / circuit breakers -> `entry_block()` returns a reason to
    stop *new* entries (exits always keep running);
  * reconciliation -> `reconcile()` repairs drift between the broker and the
    database (orphan or short positions, unprotected positions, stuck orders);
  * entry filters -> small helpers used by `engine.find_entries()`.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update

from . import broker, config, db, mailer, rules
from .market_time import hhmm, now_et, today_et


# --- Alerts -----------------------------------------------------------------
def alert(code: str, message: str, level: str = "warn", log=print) -> None:
    """Record an alert once per code per day; critical ones are also emailed to Karthik."""
    day = today_et()
    log(f"ALERT[{level}] {code}: {message}")
    key = f"alert:{day}:{code}"
    if db.kv_get(key):
        return
    db.kv_set(key, True)
    db.insert_row(db.alerts, trading_day=day, level=level, code=code, message=message)
    if level == "critical":
        mailer.send(config.REPORT_TO, f"[Anchorline pilot ALERT] {code.replace('_', ' ')}",
                    f"{message}\n\nThe system has acted as described above and keeps running. "
                    f"Reply to this address to change the rules (e.g. 'resume trading').\n\n"
                    f"— Anchorline pilot (automated)", kind="alert")


def recent_alerts(days: int = 7) -> list[dict]:
    since = (datetime.now(timezone.utc) - timedelta(days=days))
    return db.rows(select(db.alerts).where(db.alerts.c.created_at >= since)
                   .order_by(db.alerts.c.id.desc()).limit(50))


# --- Broker-side settings ---------------------------------------------------
def configure_broker(log) -> None:
    """Once a day ask Alpaca itself to refuse short sales and margin, so even a bug in
    this code cannot borrow money or go short."""
    k = f"broker_configured:{today_et()}"
    if db.kv_get(k):
        return
    try:
        cfg = broker.configure_account()
        log(f"broker guardrails set: no_shorting={cfg.get('no_shorting')}, "
            f"max_margin_multiplier={cfg.get('max_margin_multiplier')}")
        db.kv_set(k, True)
    except broker.BrokerError as e:
        alert("broker_config_failed", f"Could not set no-shorting/no-margin at the broker: {e}", log=log)


# --- Account checks and circuit breakers -------------------------------------
def _close_dt(clk: dict) -> datetime | None:
    try:
        return datetime.fromisoformat(clk["next_close"])
    except (KeyError, TypeError, ValueError):
        return None


def minutes_to_close(clk: dict) -> float | None:
    c = _close_dt(clk)
    if not c or not clk.get("is_open"):
        return None
    return (c - now_et()).total_seconds() / 60


def entry_block(r: rules.Rules, clk: dict, log) -> str | None:
    """A reason to make no new entries right now, or None. Exits are never blocked."""
    now = now_et()
    today = now.date().isoformat()
    if r.trading_paused:
        return "trading paused by rule"
    if now.time() < hhmm(config.ENTRY_START_ET):
        return f"before the {config.ENTRY_START_ET} ET entry window (opening auction)"
    mtc = minutes_to_close(clk)
    if mtc is not None and mtc < config.NO_ENTRY_MIN_BEFORE_CLOSE:
        return f"less than {config.NO_ENTRY_MIN_BEFORE_CLOSE} min to the close"
    if today == config.PILOT_END and now.time() >= hhmm(config.LAST_DAY_ENTRY_CUTOFF_ET):
        return f"pilot's last day: no entries after {config.LAST_DAY_ENTRY_CUTOFF_ET} ET"
    if halted := db.kv_get(f"halt:{today}"):
        return halted

    acct = broker.account()
    num = str(acct.get("account_number") or "")
    if num and not num.upper().startswith("PA"):
        alert("not_paper_account", f"Account {num[:4]}… does not look like an Alpaca paper account. "
              "The brief forbids live trading: no orders will be placed.", "critical", log)
        return "account is not a paper account"
    if acct.get("status") != "ACTIVE" or acct.get("trading_blocked") or acct.get("account_blocked"):
        alert("account_blocked", f"Broker account status {acct.get('status')}, "
              f"trading_blocked={acct.get('trading_blocked')}", "critical", log)
        return "broker account not active"
    equity, cash = float(acct.get("equity") or 0), float(acct.get("cash") or 0)
    if equity <= 0 or equity > config.STARTING_CAPITAL * 3:
        alert("implausible_equity", f"Equity reads ${equity:,.2f}; refusing to size trades on it.", log=log)
        return "implausible equity reading"
    if cash < 0:
        alert("negative_cash", f"Cash is ${cash:,.2f}: the account has borrowed. New entries stopped; "
              "reconciliation will sell the newest position.", "critical", log)
        return "cash below zero"

    last = float(acct.get("last_equity") or 0)
    if last > 0:
        day_pct = (equity / last - 1) * 100
        if day_pct <= -config.DAILY_LOSS_HALT_PCT:
            msg = (f"daily loss breaker: portfolio {day_pct:+.2f}% today (limit "
                   f"-{config.DAILY_LOSS_HALT_PCT}%); no new entries until tomorrow")
            db.kv_set(f"halt:{today}", msg)
            alert("daily_loss", msg, "critical", log)
            return msg

    floor = db.kv_get("drawdown:floor") or config.STARTING_CAPITAL * (1 - config.DRAWDOWN_PAUSE_PCT / 100)
    if equity < floor:
        # Pause via the rules so it shows everywhere and only a person can lift it (by email).
        r.trading_paused = True
        rules.save(r, changed_by="guardrail",
                   summary=f"Drawdown breaker: equity ${equity:,.0f} below ${floor:,.0f}; new entries paused")
        # If Karthik resumes, trip again only after a further fall.
        db.kv_set("drawdown:floor", round(equity * (1 - config.DRAWDOWN_PAUSE_PCT / 200), 2))
        alert("drawdown", f"Portfolio at ${equity:,.2f}, more than {config.DRAWDOWN_PAUSE_PCT}% below "
              f"the ${config.STARTING_CAPITAL:,.0f} start. New entries are paused until you reply "
              "'resume trading'. Existing positions keep their stops and holding deadlines.",
              "critical", log)
        return "drawdown breaker"
    return None


# --- Reconciliation -------------------------------------------------------------
OPEN_STATES = ("submitting", "pending", "open", "closing")
LIVE_ORDER = ("new", "accepted", "held", "partially_filled", "pending_new", "accepted_for_bidding",
              "pending_replace", "replaced")


def _protected_symbols(orders: list[dict]) -> set[str]:
    """Symbols that have a live sell order (bracket leg, stop or exit) at the broker."""
    out = set()
    for o in orders:
        for x in [o] + list(o.get("legs") or []):
            if x.get("side", "sell") == "sell" and x.get("status") in LIVE_ORDER:
                out.add(x.get("symbol") or o.get("symbol"))
    return out


def reconcile(r: rules.Rules, market_open: bool, log) -> None:
    from .engine import close_trade  # local import: engine imports this module

    trades = db.rows(select(db.trades).where(db.trades.c.status.in_(OPEN_STATES)))
    by_sym: dict[str, list[dict]] = {}
    for t in trades:
        by_sym.setdefault(t["symbol"], []).append(t)
    held = {p["symbol"]: p for p in broker.positions()}
    orders = broker.open_orders()
    protected = _protected_symbols(orders)
    now = datetime.now(timezone.utc)

    # 1. Entries that never filled: cancel after a timeout so a stale order cannot fill hours later
    #    at a price the reason no longer supports.
    for t in trades:
        if t["status"] == "pending" and t["entry_order_id"] and t["entry_time"]:
            et = t["entry_time"] if t["entry_time"].tzinfo else t["entry_time"].replace(tzinfo=timezone.utc)
            if now - et > timedelta(minutes=config.ENTRY_TIMEOUT_MIN):
                broker.cancel_order(t["entry_order_id"])
                log(f"guardrail: cancelled unfilled entry for {t['symbol']} after "
                    f"{config.ENTRY_TIMEOUT_MIN} min")

    for sym, p in held.items():
        qty = float(p["qty"])
        mine = [t for t in by_sym.get(sym, []) if t["status"] != "submitting"]
        # 2. Short positions: the pilot is long-only.
        if qty < 0:
            if market_open:
                broker.close_position(sym)
            alert(f"short_{sym}", f"Found a SHORT position in {sym} ({qty:g} sh). The pilot is long-only; "
                  "it is being bought back.", "critical", log)
            continue
        # 3. Positions with no news-backed trade record (manual trade, lost DB write).
        if not by_sym.get(sym):
            k = f"orphan_seen:{sym}"
            if db.kv_get(k) and market_open:
                broker.close_position(sym)
                db.kv_set(k, None)
                alert(f"orphan_{sym}", f"{sym}: {qty:g} shares at the broker with no recorded news reason. "
                      "Every position must come from a news event, so it was sold.", "warn", log)
            else:
                db.kv_set(k, now.isoformat())  # sell on the next tick if it is still unexplained
                log(f"guardrail: {sym} held with no trade record; will sell next tick if still unexplained")
            continue
        if db.kv_get(f"orphan_seen:{sym}"):
            db.kv_set(f"orphan_seen:{sym}", None)
        # 4. Positions with no live stop at the broker (bracket legs lost, partial fill, manual cancel).
        if sym not in protected and any(t["status"] == "open" for t in mine):
            t = next(t for t in mine if t["status"] == "open")
            price = float(p.get("current_price") or 0)
            stop = t["stop_price"] or price * (1 - r.stop_loss_pct / 100)
            if price and stop >= price * 0.995:
                if market_open:
                    close_trade(t, "stop level already breached while unprotected", log)
                continue
            try:
                broker.submit_stop_sell(sym, qty, round(min(stop, price * 0.995), 2))
                alert(f"unprotected_{sym}", f"{sym} had no stop-loss at the broker; a GTC stop at "
                      f"${stop:.2f} was placed.", "warn", log)
            except broker.BrokerError as e:
                log(f"guardrail: could not place protective stop for {sym}: {e}")
        # 5. Exit orders that died: the trade says 'closing' but the shares are still there.
        for t in mine:
            if t["status"] == "closing" and market_open and sym not in protected:
                log(f"guardrail: retrying exit for {sym}")
                o = broker.close_position(sym)
                db.execute(update(db.trades).where(db.trades.c.id == t["id"])
                           .values(exit_order_id=(o or {}).get("id")))

    # 6. Cash below zero: sell the newest position until the account is back above zero.
    acct = broker.account()
    if float(acct.get("cash") or 0) < 0 and market_open:
        newest = sorted((t for t in trades if t["status"] == "open" and t["symbol"] in held),
                        key=lambda t: t["id"], reverse=True)
        if newest:
            close_trade(newest[0], "cash went below zero: selling the newest position", log)


# --- Lock in gains ---------------------------------------------------------------
def _live_stops(orders: list[dict]) -> dict[str, dict]:
    """symbol -> the live sell-stop order protecting it (bracket leg or our own stop)."""
    out = {}
    for o in orders:
        for x in [o] + list(o.get("legs") or []):
            if x.get("side", "sell") == "sell" and x.get("type") in ("stop", "stop_limit") \
                    and x.get("status") in LIVE_ORDER:
                out[x.get("symbol") or o.get("symbol")] = x
    return out


def new_stop_level(entry: float, high: float, current_stop: float) -> float | None:
    """The raised stop for a position, or None if it should stay where it is.

    up >= LOCK_GAIN_AT_PCT -> stop at entry + buffer (break-even: a winner cannot become a loser)
    up >= TRAIL_FROM_PCT   -> stop TRAIL_PCT below the highest price seen (locks in more)
    Never lowers a stop."""
    gain = (high / entry - 1) * 100
    target = None
    if gain >= config.TRAIL_FROM_PCT:
        target = max(high * (1 - config.TRAIL_PCT / 100), entry * (1 + config.LOCK_GAIN_BUFFER_PCT / 100))
    elif gain >= config.LOCK_GAIN_AT_PCT:
        target = entry * (1 + config.LOCK_GAIN_BUFFER_PCT / 100)
    if target is None or target <= current_stop * 1.001:
        return None
    return round(target, 2)


def lock_in_gains(log) -> None:
    """Raise stop-losses on winning positions. Runs while the market is open."""
    trades = db.rows(select(db.trades).where(db.trades.c.status == "open"))
    if not trades:
        return
    held = {p["symbol"]: p for p in broker.positions()}
    stops = _live_stops(broker.open_orders())
    for t in trades:
        p, o = held.get(t["symbol"]), stops.get(t["symbol"])
        if not p or not o or not t["entry_price"]:
            continue
        price = float(p.get("current_price") or 0)
        k = f"high:{t['id']}"
        high = max(price, float(db.kv_get(k) or 0))
        db.kv_set(k, high)
        current = float(o.get("stop_price") or t["stop_price"] or 0)
        level = new_stop_level(t["entry_price"], high, current)
        if level is None or level >= price * 0.997:
            continue  # nothing to raise, or so close to the price it would sell on noise
        try:
            new = broker.replace_stop(o["id"], level)
        except broker.BrokerError as e:
            log(f"lock-in: could not raise {t['symbol']} stop: {e}")
            continue
        db.execute(update(db.trades).where(db.trades.c.id == t["id"]).values(stop_price=level))
        gain = (price / t["entry_price"] - 1) * 100
        what = "trailing" if (high / t["entry_price"] - 1) * 100 >= config.TRAIL_FROM_PCT else "break-even"
        log(f"lock-in ({what}): {t['symbol']} up {gain:+.1f}%, stop ${current:.2f} -> ${level:.2f}"
            f"{' (order ' + str(new.get('id'))[:8] + ')' if isinstance(new, dict) else ''}")


# --- Entry filters ------------------------------------------------------------
def quote_problem(raw: dict) -> str | None:
    """Reject stale or wide quotes: buying on an old price is buying blind."""
    lt = raw.get("latestTrade") or {}
    if lt.get("t"):
        try:
            ts = datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", lt["t"]).replace("Z", "+00:00"))
            age = (now_et() - ts).total_seconds() / 60
            if age > config.MAX_QUOTE_AGE_MIN:
                return f"last trade {age:.0f} min old"
        except ValueError:
            pass
    q = raw.get("latestQuote") or {}
    ask, bid = float(q.get("ap") or 0), float(q.get("bp") or 0)
    if ask > 0 and bid > 0 and ask >= bid:
        spread = (ask - bid) / ((ask + bid) / 2) * 100
        if spread > config.MAX_SPREAD_PCT:
            return f"bid/ask spread {spread:.1f}%"
    return None


_SUFFIX = re.compile(r"\b(inc|corp|corporation|co|company|ltd|plc|holdings?|group|class [a-z]|common stock|"
                     r"ordinary shares|sa|nv|ag|the|lp|llc|adr|ads|american depositary shares?)\b\.?", re.I)


def mentions(event: dict, symbol: str, company: str | None) -> bool:
    """True if the news item actually names the company (by ticker or name).

    Feeds sometimes tag a story with a ticker it only mentions in passing, so a
    trade must be on the company the story is about. SEC filings are by the
    company itself."""
    if event["source"].startswith("sec:"):
        return True
    text = f"{event['headline']} {event.get('summary') or ''}"
    if re.search(rf"(?<![A-Za-z]){re.escape(symbol)}(?![A-Za-z])", text):
        return True
    if company:
        core = _SUFFIX.sub(" ", company).replace(",", " ").split()
        core = [w for w in core if len(w) > 2][:2]
        if core and core[0].lower() in text.lower():
            return True
    return False


def stopped_out_recently() -> set[str]:
    since = datetime.now(timezone.utc) - timedelta(days=config.STOP_COOLDOWN_DAYS + 2)
    rows = db.rows(select(db.trades.c.symbol, db.trades.c.exit_reason).where(
        db.trades.c.status == "closed", db.trades.c.exit_time >= since))
    return {r["symbol"] for r in rows if "stop-loss" in (r["exit_reason"] or "").lower()
            or "stop level already breached" in (r["exit_reason"] or "").lower()}


def traded_event_ids() -> set[str]:
    return {r["event_id"] for r in db.rows(select(db.trades.c.event_id).where(
        db.trades.c.status != "cancelled")) if r["event_id"]}
