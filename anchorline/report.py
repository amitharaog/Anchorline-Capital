"""The evening email to Karthik, sent before the US open (and a final one after
the pilot's last close)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from . import broker, config, db, mailer, metrics, rules
from .market_time import add_trading_days, ist, previous_trading_day


def _aware(dt):
    if dt is not None and dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _usd(v: float) -> str:
    return f"{'+' if v >= 0 else '-'}${abs(v):,.2f}"


def _trade_line(t: dict) -> str:
    s = f"  • {t['symbol']} — {t['qty']:g} sh @ ${t['entry_price']:.2f}"
    if t["status"] == "closed":
        s += (f" → sold @ ${t['exit_price']:.2f}: {t['return_pct']:+.2f}% (${t['pnl']:+,.2f}); "
              f"S&P 500 {t['benchmark_return_pct']:+.2f}% over the same period. Exit: {t['exit_reason']}")
    s += f"\n    Why: {t['reason']}\n    News: {t['news_headline']} — {t['news_url']}"
    return s


def _body(today: str, since: datetime, final: bool = False) -> tuple[str, str]:
    acct = broker.account()
    equity, cash = float(acct["equity"]), float(acct["cash"])
    trades = metrics.all_trades()
    opened = [t for t in trades if _aware(t["entry_time"]) and _aware(t["entry_time"]) >= since
              and t["status"] != "cancelled"]
    closed = [t for t in trades if t["status"] == "closed" and _aware(t["exit_time"]) and _aware(t["exit_time"]) >= since]
    n_bought = len(opened)
    closed_ids = {t["id"] for t in closed}
    opened = [t for t in opened if t["id"] not in closed_ids]  # round trips are listed under SOLD
    still_open = [t for t in trades if t["status"] in ("open", "pending", "closing")]
    r = rules.current()
    prev_day = previous_trading_day(today)
    stats = db.kv_get(f"stats:{prev_day}", {}) or {}
    n_done = len([t for t in trades if t["status"] == "closed"])

    out = []
    title = "Final pilot report" if final else f"Daily report — {datetime.fromisoformat(today):%a %d %b} (before US open)"
    out.append(f"Anchorline Capital — news-driven pilot\n{title}\n")
    out.append(f"PORTFOLIO: ${equity:,.2f} ({(equity / config.STARTING_CAPITAL - 1) * 100:+.2f}% since start); "
               f"cash ${cash:,.2f} ({cash / equity * 100:.0f}%). Completed trades: {n_done} "
               f"(committee minimum {config.MIN_COMPLETED_TRADES}).\n")

    if opened:
        out.append(f"BOUGHT since last report and still held ({len(opened)}):")
        out += [_trade_line(t) for t in opened]
    if closed:
        out.append(f"\nSOLD since last report ({len(closed)}):")
        out += [_trade_line(t) for t in closed]
    if not opened and not closed:
        reviewed = stats.get("reviewed", 0)
        views = stats.get("market_views") or []
        why = (f"The system reviewed {reviewed} news items and {stats.get('candidates', 0)} eligible "
               f"candidates, but none met the bar for a well-founded trade.") if reviewed else \
              "No fresh, tradeable company news reached the system in the trading window."
        if views:
            why += f" Analyst view: {views[-1]}"
        if r.trading_paused:
            why = "Trading is paused under the current rules. " + why
        out.append(f"NO TRADES since the last report. {why}")

    if still_open:
        out.append(f"\nOPEN POSITIONS ({len(still_open)}):")
        for t in still_open:
            deadline = add_trading_days(t["entry_trading_day"], r.max_hold_trading_days - 1)
            out.append(f"  • {t['symbol']} — bought {t['entry_trading_day']}, must be sold by close on {deadline}; "
                       f"stop ${t['stop_price']}, target ${t['target_price']}. {t['news_headline'][:100]}")

    mails = [m for m in db.rows(select(db.emails)) if _aware(m["received_at"]) >= since]
    if mails:
        out.append("\nEMAILS RECEIVED:")
        for m in mails:
            out.append(f"  • From {m['sender']}: \"{m['subject']}\" → {m['action_summary']}")

    changes = [c for c in db.rows(select(db.rules_history)) if _aware(c["created_at"]) >= since
               and c["changed_by"] != "system"]
    out.append("\nRULES IN FORCE" + (" (changed since last report)" if changes else "") + ":\n" + rules.describe(r))

    movers = sorted(db.rows(select(db.source_trust)), key=lambda x: x["trust"])
    if movers:
        out.append("\nSOURCE TRUST (learned from closed trades): " + "; ".join(
            f"{m['source_key']} {m['trust']:.2f} ({m['trades']} trades)" for m in (movers if len(movers) <= 6 else movers[:3] + movers[-3:])))

    costs = {c["day"]: c for c in metrics.daily_costs()}
    c = costs.get(prev_day) or costs.get(today)
    if c:
        out.append(f"\nCOST OF RUNNING ({c['day']}): ${c['total_usd']:.2f} "
                   f"(AI ${c['llm_usd']:.2f} over {c['calls']} calls, infrastructure ${c['infra_usd']:.2f}).")
    alerts = [a for a in db.rows(select(db.alerts)) if _aware(a["created_at"]) >= since]
    runs = [x for x in db.rows(select(db.runs.c.ok, db.runs.c.started_at)) if _aware(x["started_at"]) >= since]
    out.append(f"\nSYSTEM HEALTH: {len(runs)} scheduled runs since the last report, "
               f"{len([x for x in runs if not x['ok']])} with errors.")
    if alerts:
        out.append("GUARDRAIL ALERTS:")
        out += [f"  • [{a['level']}] {a['message']}" for a in alerts[:15]]
    if not final:
        out.append(f"\nTODAY: the system reads news from the open and buys from {config.ENTRY_START_ET} ET "
                   f"until {config.NO_ENTRY_MIN_BEFORE_CLOSE} min before the close; positions due today are "
                   f"sold from {config.FORCED_EXIT_MIN_BEFORE_CLOSE} min before the close.")
    if config.DASHBOARD_URL:
        out.append(f"\nDashboard: {config.DASHBOARD_URL}")
    out.append("\nPaper trading only — no real money. Not investment advice.\n— Anchorline pilot (automated)")
    subject = (f"Anchorline pilot — {'FINAL report' if final else 'daily report ' + today}: "
               f"${equity:,.0f} ({(equity / config.STARTING_CAPITAL - 1) * 100:+.2f}%), "
               f"{n_bought} bought / {len(closed)} sold")
    return subject, "\n".join(out)


def _since() -> datetime:
    last = db.kv_get("report:last_at")
    return datetime.fromisoformat(last) if last else datetime.now(timezone.utc) - timedelta(hours=24)


def send_daily(today: str, log) -> bool:
    subject, body = _body(today, _since())
    ok = mailer.send(config.REPORT_TO, subject, body, kind="daily_report")
    log(f"daily report {'sent' if ok else 'FAILED'} to {config.REPORT_TO} ({ist(datetime.now(timezone.utc))})")
    if ok:
        db.kv_set("report:last_at", datetime.now(timezone.utc).isoformat())
    return ok


def send_final(log) -> bool:
    start = datetime.fromisoformat(config.PILOT_START).replace(tzinfo=timezone.utc)
    subject, body = _body(config.PILOT_END, start, final=True)
    ok = mailer.send(config.REPORT_TO, subject, body, kind="final_report")
    log(f"final report {'sent' if ok else 'FAILED'}")
    return ok
