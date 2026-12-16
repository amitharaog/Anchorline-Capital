"""Read-only dashboard: three views (Karthik, a client family, Mr Anand)."""
from __future__ import annotations

import json
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import desc, select

from anchorline import config, db, guardrails, metrics, rules
from anchorline.market_time import add_trading_days, ist

app = FastAPI(title="Anchorline Capital pilot")
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
templates.env.filters["ist"] = ist
templates.env.filters["money"] = lambda v: "—" if v is None else f"${v:,.2f}"
templates.env.filters["signed"] = lambda v: "—" if v is None else f"{'+' if v >= 0 else '-'}${abs(v):,.2f}"
templates.env.filters["pct"] = lambda v: "—" if v is None else f"{v:+.2f}%"


def _series(scale: float = 1.0) -> list[dict]:
    pts = [{"t": ist(s["taken_at"]), "v": round(s["equity"] * scale, 2)} for s in metrics.snapshots()]
    if not pts:
        pts = [{"t": "start", "v": config.STARTING_CAPITAL * scale}]
    # Thin long series so the SVG stays light.
    step = max(1, len(pts) // 400)
    return pts[::step] + ([pts[-1]] if (len(pts) - 1) % step else [])


def _common(request: Request, view: str) -> dict:
    return {"request": request, "view": view, "s": metrics.summary(),
            "start": config.STARTING_CAPITAL, "pilot": (config.PILOT_START, config.PILOT_END),
            "min_trades": config.MIN_COMPLETED_TRADES, "families": metrics.families(),
            "rules": rules.current()}


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    return templates.TemplateResponse(request, "home.html", _common(request, "home"))


@app.get("/karthik", response_class=HTMLResponse)
def karthik(request: Request):
    ctx = _common(request, "karthik")
    r = rules.current()
    trades = metrics.all_trades()
    for t in trades:
        if t["status"] in ("open", "pending", "closing") and t["entry_trading_day"]:
            try:
                t["deadline"] = add_trading_days(t["entry_trading_day"], r.max_hold_trading_days - 1)
            except Exception:
                t["deadline"] = t["exit_deadline_day"]
    ctx.update(
        trades=trades,
        series=json.dumps(_series()),
        costs=metrics.daily_costs(),
        rules_text=rules.describe(r),
        rules_history=db.rows(select(db.rules_history).order_by(desc(db.rules_history.c.id)).limit(30)),
        emails=db.rows(select(db.emails).order_by(desc(db.emails.c.received_at)).limit(30)),
        sent=db.rows(select(db.sent_emails).order_by(desc(db.sent_emails.c.sent_at)).limit(20)),
        trust=db.rows(select(db.source_trust).order_by(desc(db.source_trust.c.trust))),
        decisions=db.rows(select(db.decisions).where(db.decisions.c.executed.is_(False))
                          .order_by(desc(db.decisions.c.id)).limit(40)),
        runs=db.rows(select(db.runs).order_by(desc(db.runs.c.id)).limit(12)),
        alerts=guardrails.recent_alerts(),
    )
    return templates.TemplateResponse(request, "karthik.html", ctx)


@app.get("/family", response_class=HTMLResponse)
@app.get("/family/{fid}", response_class=HTMLResponse)
def family(request: Request, fid: str | None = None):
    fams = metrics.families()
    fam = next((f for f in fams if f["id"] == (fid or fams[0]["id"])), None)
    if not fam:
        raise HTTPException(404, "Unknown family")
    share = fam["share_pct"] / 100
    ctx = _common(request, "family")
    ctx.update(fam=fam, share=share, series=json.dumps(_series(share)),
               trades=[t for t in metrics.all_trades() if t["status"] != "cancelled"][:25])
    return templates.TemplateResponse(request, "family.html", ctx)


@app.get("/owner", response_class=HTMLResponse)
def owner(request: Request):
    ctx = _common(request, "owner")
    snap = metrics.latest_snapshot()
    positions = json.loads(snap["positions_json"]) if snap else []
    biggest = max((float(p["market_value"]) for p in positions), default=0.0)
    ctx.update(series=json.dumps(_series()), daily=metrics.daily_equity(),
               largest_pct=(biggest / snap["equity"] * 100) if snap else 0.0,
               cash_pct=(snap["cash"] / snap["equity"] * 100) if snap else 100.0)
    return templates.TemplateResponse(request, "owner.html", ctx)


@app.get("/terminal", response_class=HTMLResponse)
def terminal(request: Request):
    """Live 'trading terminal' view: same data as the other views, refreshed in the browser."""
    return templates.TemplateResponse(request, "terminal.html", {"request": request})


@app.get("/api/terminal")
def api_terminal():
    from collections import Counter
    from datetime import datetime, timedelta, timezone
    from anchorline import llm
    from anchorline.market_time import today_et

    r = rules.current()
    s = metrics.summary()
    snaps = metrics.snapshots()
    snap = snaps[-1] if snaps else None
    today = today_et()
    equity = s["equity"]
    prev = [x for x in snaps if x["trading_day"] and x["trading_day"] < today]
    day_base = prev[-1]["equity"] if prev else config.STARTING_CAPITAL
    positions = json.loads(snap["positions_json"]) if snap and snap["positions_json"] else []
    trades = metrics.all_trades()
    open_tr = {t["symbol"]: t for t in trades if t["status"] in ("open", "pending", "closing", "submitting")}
    pos_out = []
    for p in positions:
        t = open_tr.get(p["symbol"], {})
        mv = float(p["market_value"])
        pos_out.append({"symbol": p["symbol"], "qty": float(p["qty"]), "price": float(p["current_price"]),
                        "entry": t.get("entry_price"), "stop": t.get("stop_price"), "target": t.get("target_price"),
                        "upl": float(p["unrealized_pl"]), "upl_pct": float(p["unrealized_plpc"]) * 100,
                        "weight_pct": mv / equity * 100 if equity else 0,
                        "sell_by": t.get("exit_deadline_day"), "headline": t.get("news_headline")})
    for sym, t in open_tr.items():  # orders not yet filled
        if not any(p["symbol"] == sym for p in pos_out):
            pos_out.append({"symbol": sym, "qty": t["qty"], "price": t["entry_price"], "entry": t["entry_price"],
                            "stop": t["stop_price"], "target": t["target_price"], "upl": 0.0, "upl_pct": 0.0,
                            "weight_pct": (t["qty"] or 0) * (t["entry_price"] or 0) / equity * 100 if equity else 0,
                            "sell_by": t["exit_deadline_day"], "headline": t["news_headline"], "pending": True})

    tape = []
    for t in trades:
        if t["status"] == "cancelled":
            continue
        if t["entry_time"]:
            tape.append({"t": str(t["entry_time"]), "side": "BUY", "symbol": t["symbol"], "qty": t["qty"],
                         "price": t["entry_price"], "pnl": None, "note": t["news_headline"]})
        if t["status"] == "closed" and t["exit_time"]:
            tape.append({"t": str(t["exit_time"]), "side": "SELL", "symbol": t["symbol"], "qty": t["qty"],
                         "price": t["exit_price"], "pnl": t["pnl"], "note": t["exit_reason"]})
    tape.sort(key=lambda x: x["t"], reverse=True)

    since = datetime.now(timezone.utc) - timedelta(hours=24)
    news = db.rows(select(db.news_events).where(db.news_events.c.fetched_at >= since)
                   .order_by(desc(db.news_events.c.published_at)).limit(400))
    trust = {x["source_key"]: x for x in db.rows(select(db.source_trust))}
    by_pub = Counter((n["publisher"] or n["source"]) for n in news)
    sources = [{"name": k, "count": v,
                "trust": next((x["trust"] for key, x in trust.items() if key.endswith("|" + k)), 0.6)}
               for k, v in by_pub.most_common(8)]
    wire = [{"t": str(n["published_at"]), "symbols": json.loads(n["symbols"] or "[]")[:3],
             "source": n["publisher"] or n["source"], "headline": n["headline"], "url": n["url"]}
            for n in news[:40]]

    stats = db.kv_get(f"stats:{today}", {}) or {}
    last = db.one(select(db.runs).order_by(desc(db.runs.c.id)).limit(1))
    log_lines = (last or {}).get("log", "").splitlines()
    market_open = bool(log_lines and "market OPEN" in log_lines[0])
    largest = max((p["weight_pct"] for p in pos_out), default=0.0)
    risk = [
        {"name": "Largest position", "value": largest, "limit": r.max_position_pct, "unit": "%", "kind": "max"},
        {"name": "Cash held", "value": (s["cash"] / equity * 100) if equity else 100, "limit": r.cash_reserve_pct,
         "unit": "%", "kind": "min"},
        {"name": "Today's P&L", "value": (equity / day_base - 1) * 100 if day_base else 0,
         "limit": -config.DAILY_LOSS_HALT_PCT, "unit": "%", "kind": "floor"},
        {"name": "From $100k start", "value": (equity / config.STARTING_CAPITAL - 1) * 100,
         "limit": -config.DRAWDOWN_PAUSE_PCT, "unit": "%", "kind": "floor"},
        {"name": "Open positions", "value": len(pos_out), "limit": r.max_open_positions, "unit": "", "kind": "max"},
        {"name": "AI spend today", "value": llm.spent_today(), "limit": config.LLM_DAILY_BUDGET_USD,
         "unit": "$", "kind": "max"},
    ]
    return JSONResponse(json.loads(json.dumps({
        "as_of": s["as_of"], "equity": equity, "cash": s["cash"], "start": config.STARTING_CAPITAL,
        "day_pnl": equity - day_base, "total_pnl": equity - config.STARTING_CAPITAL,
        "realised_pnl": s["realised_pnl"], "closed": s["closed"], "open": len(pos_out), "win_rate": s["win_rate"],
        "min_trades": config.MIN_COMPLETED_TRADES, "pilot": [config.PILOT_START, config.PILOT_END],
        "market_open": market_open, "last_run": str(last["started_at"]) if last else None,
        "last_run_ok": last["ok"] if last else None, "log": log_lines[-14:],
        "series": [{"t": str(x["taken_at"]), "v": round(x["equity"], 2)} for x in snaps][-600:],
        "positions": pos_out, "tape": tape[:40], "sources": sources, "wire": wire,
        "funnel": [{"stage": "News read", "n": stats.get("reviewed", 0)},
                   {"stage": "Passed filters", "n": stats.get("candidates", 0)},
                   {"stage": "Analyst picks", "n": stats.get("picks", 0)},
                   {"stage": "Orders sent", "n": stats.get("executed", 0)}],
        "risk": risk, "paused": r.trading_paused,
        "alerts": [{"t": str(a["created_at"]), "level": a["level"], "message": a["message"]}
                   for a in guardrails.recent_alerts(days=3)[:8]],
        "trust": sorted(({"name": k.split("|", 1)[-1] or k, "trust": v["trust"], "trades": v["trades"]}
                         for k, v in trust.items()), key=lambda x: -x["trust"])[:8],
    }, default=str)))


@app.get("/api/summary")
def api_summary():
    s = metrics.summary()
    for k in ("best", "worst"):
        if s[k]:
            s[k] = {x: s[k][x] for x in ("symbol", "return_pct", "pnl")}
    return JSONResponse(json.loads(json.dumps(s, default=str)))


@app.get("/api/trades")
def api_trades():
    return JSONResponse(json.loads(json.dumps(metrics.all_trades(), default=str)))


@app.api_route("/tick", methods=["GET", "POST"])
def run_tick(request: Request):
    """One pass of the autonomous loop. Called every 15 minutes by the scheduler.

    Safe to expose: every step is idempotent, and calls closer than 4 minutes
    apart are skipped, so extra calls cannot make the system trade more.
    """
    import os
    import time

    tok = request.headers.get("x-vercel-oidc-token")
    if tok:  # lets the AI Gateway authenticate as this Vercel project
        os.environ["VERCEL_OIDC_TOKEN"] = tok
    now = time.time()
    last = db.kv_get("tick:last_start") or 0
    if now - float(last) < 240 and request.query_params.get("force") != os.environ.get("TICK_FORCE_KEY", "\0"):
        return {"ok": True, "skipped": f"last tick {int(now - float(last))}s ago"}
    db.kv_set("tick:last_start", now)
    from anchorline.engine import tick
    ok = tick()
    last_run = db.one(select(db.runs).order_by(desc(db.runs.c.id)).limit(1))
    return {"ok": ok, "log": (last_run or {}).get("log", "").splitlines()[-40:]}


@app.get("/healthz")
def healthz():
    """Liveness for people and monitors: is the loop actually running, and is anything wrong?"""
    from datetime import datetime, timezone
    last = db.one(select(db.runs).order_by(desc(db.runs.c.id)).limit(1))
    last_ok = db.one(select(db.runs).where(db.runs.c.ok.is_(True)).order_by(desc(db.runs.c.id)).limit(1))
    age = None
    if last_ok and last_ok["started_at"]:
        t = last_ok["started_at"] if last_ok["started_at"].tzinfo else last_ok["started_at"].replace(tzinfo=timezone.utc)
        age = round((datetime.now(timezone.utc) - t).total_seconds() / 60, 1)
    alerts = guardrails.recent_alerts(days=1)
    return {"ok": True, "last_run": str(last["started_at"]) if last else None,
            "last_run_ok": last["ok"] if last else None,
            "minutes_since_last_good_run": age,
            "trading_paused": rules.current().trading_paused,
            "alerts_today": [{"level": a["level"], "code": a["code"], "message": a["message"]} for a in alerts]}
