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
