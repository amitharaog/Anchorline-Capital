"""Thin client for Alpaca's *paper* trading and market-data REST APIs."""
from __future__ import annotations

import re
import time
from typing import Any

import requests

from . import config


class BrokerError(RuntimeError):
    pass


def _headers() -> dict[str, str]:
    if not config.ALPACA_KEY_ID or not config.ALPACA_SECRET_KEY:
        raise BrokerError("ALPACA_KEY_ID / ALPACA_SECRET_KEY are not set")
    return {
        "APCA-API-KEY-ID": config.ALPACA_KEY_ID,
        "APCA-API-SECRET-KEY": config.ALPACA_SECRET_KEY,
    }


def _req(method: str, base: str, path: str, **kw) -> Any:
    assert base in (config.ALPACA_TRADING_URL, config.ALPACA_DATA_URL)
    assert "paper-api" in config.ALPACA_TRADING_URL, "live trading is not allowed"
    last = ""
    for attempt in range(4):
        try:
            r = requests.request(method, base + path, headers=_headers(), timeout=30, **kw)
        except requests.RequestException as e:
            # Network blip. Retrying an order is safe: client_order_id makes a repeat a no-op.
            last = f"network error: {e}"
            time.sleep(2 ** attempt)
            continue
        if r.status_code == 429 or r.status_code >= 500:
            last = f"{r.status_code} {r.text[:300]}"
            time.sleep(2 ** attempt)
            continue
        if r.status_code >= 400:
            raise BrokerError(f"{method} {path} -> {r.status_code}: {r.text[:500]}")
        return r.json() if r.text else None
    raise BrokerError(f"{method} {path} failed after retries: {last}")


def trading(method: str, path: str, **kw) -> Any:
    return _req(method, config.ALPACA_TRADING_URL, path, **kw)


def data(path: str, **params) -> Any:
    return _req("GET", config.ALPACA_DATA_URL, path, params=params)


# --- Account / clock --------------------------------------------------------
def account() -> dict:
    return trading("GET", "/v2/account")


def clock() -> dict:
    return trading("GET", "/v2/clock")


def calendar(start: str, end: str) -> list[dict]:
    return trading("GET", "/v2/calendar", params={"start": start, "end": end})


def positions() -> list[dict]:
    return trading("GET", "/v2/positions")


def asset(symbol: str) -> dict | None:
    try:
        return trading("GET", f"/v2/assets/{symbol}")
    except BrokerError:
        return None


# --- Orders -----------------------------------------------------------------
def submit_bracket_buy(symbol: str, qty: int, take_profit: float, stop_loss: float,
                       client_order_id: str, limit_price: float | None = None) -> dict:
    """Bracket buy: entry plus a broker-held take-profit and stop-loss (both GTC), so the
    position stays protected even if this system goes down. With limit_price the entry is a
    marketable limit (caps slippage on a gap or thin book) instead of a market order."""
    body = {
        "symbol": symbol,
        "qty": str(int(qty)),
        "side": "buy",
        "type": "limit" if limit_price else "market",
        "time_in_force": "gtc",
        "order_class": "bracket",
        "take_profit": {"limit_price": f"{take_profit:.2f}"},
        "stop_loss": {"stop_price": f"{stop_loss:.2f}"},
        "client_order_id": client_order_id,
    }
    if limit_price:
        body["limit_price"] = f"{limit_price:.2f}"
    return trading("POST", "/v2/orders", json=body)


def submit_stop_sell(symbol: str, qty: float, stop_price: float) -> dict:
    """Protective stop for a position that has lost its bracket legs."""
    return trading("POST", "/v2/orders", json={
        "symbol": symbol, "qty": str(qty), "side": "sell", "type": "stop",
        "time_in_force": "gtc", "stop_price": f"{stop_price:.2f}"})


def replace_stop(order_id: str, stop_price: float) -> dict:
    """Move a live stop order (a bracket's stop leg or our protective stop) to a new level."""
    return trading("PATCH", f"/v2/orders/{order_id}", json={"stop_price": f"{stop_price:.2f}"})


def order_by_client_id(client_order_id: str) -> dict | None:
    try:
        return trading("GET", "/v2/orders:by_client_order_id",
                       params={"client_order_id": client_order_id, "nested": "true"})
    except BrokerError as e:
        if "404" in str(e):
            return None
        raise


def closed_orders(symbol: str, after_iso: str | None = None) -> list[dict]:
    params = {"status": "closed", "symbols": symbol, "nested": "true", "limit": 50, "direction": "desc"}
    if after_iso:
        params["after"] = after_iso
    return trading("GET", "/v2/orders", params=params)


def configure_account() -> dict:
    """Broker-side guardrails: no short selling and no margin (buying power = cash)."""
    return trading("PATCH", "/v2/account/configurations",
                   json={"no_shorting": True, "max_margin_multiplier": "1"})


def get_order(order_id: str, nested: bool = True) -> dict:
    return trading("GET", f"/v2/orders/{order_id}", params={"nested": str(nested).lower()})


def open_orders(symbol: str | None = None) -> list[dict]:
    params = {"status": "open", "nested": "true", "limit": 500}
    if symbol:
        params["symbols"] = symbol
    return trading("GET", "/v2/orders", params=params)


LIVE = ("new", "accepted", "held", "partially_filled", "pending_new", "accepted_for_bidding",
        "pending_replace")


def live_orders(symbol: str | None = None) -> list[dict]:
    """Every live order, flattened, INCLUDING bracket stop legs.

    Alpaca's status=open listing leaves out a bracket's stop leg while it is 'held'
    (it only shows the take-profit leg), so this reads recent orders of any status
    and pulls out the live legs."""
    from datetime import datetime, timedelta, timezone
    params = {"status": "all", "nested": "true", "limit": 500, "direction": "desc",
              "after": (datetime.now(timezone.utc) - timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ")}
    if symbol:
        params["symbols"] = symbol
    out, seen = [], set()
    for o in trading("GET", "/v2/orders", params=params) or []:
        for x in [o] + list(o.get("legs") or []):
            if x.get("status") in LIVE and x["id"] not in seen:
                seen.add(x["id"])
                out.append({**x, "symbol": x.get("symbol") or o.get("symbol"), "legs": []})
    return out


def cancel_order(order_id: str) -> None:
    try:
        trading("DELETE", f"/v2/orders/{order_id}")
    except BrokerError as e:
        # 422 = already filled/cancelled; fine.
        if "422" not in str(e):
            raise


def close_position(symbol: str) -> dict | None:
    """Cancel the symbol's live orders (both bracket legs, including a 'held' stop), then
    sell the whole position. Shares reserved by a live stop cannot be sold otherwise."""
    for o in live_orders(symbol):
        cancel_order(o["id"])
    for _ in range(10):
        if not live_orders(symbol):
            break
        time.sleep(1)
    try:
        return trading("DELETE", f"/v2/positions/{symbol}")
    except BrokerError as e:
        if "404" in str(e):
            return None  # no position
        raise


# --- Market data ------------------------------------------------------------
US_TICKER = re.compile(r"^[A-Z]{1,5}(?:\.[A-Z])?$")


def snapshots(symbols: list[str]) -> dict[str, dict]:
    """Latest price data; skips symbols the feed rejects (foreign listings, odd tickers)."""
    symbols = [s for s in symbols if US_TICKER.match(s)]
    out: dict[str, dict] = {}
    for i in range(0, len(symbols), 50):
        chunk = symbols[i:i + 50]
        for _ in range(10):
            if not chunk:
                break
            try:
                out.update(data("/v2/stocks/snapshots", symbols=",".join(chunk), feed="iex") or {})
                break
            except BrokerError as e:
                m = re.search(r"invalid symbol: ([A-Z0-9.\-/]+)", str(e))
                if not m or m.group(1) not in chunk:
                    raise
                chunk = [s for s in chunk if s != m.group(1)]
    return out


def last_price(snap: dict) -> float | None:
    for k, f in (("latestTrade", "p"), ("minuteBar", "c"), ("dailyBar", "c")):
        v = (snap.get(k) or {}).get(f)
        if v:
            return float(v)
    return None


def news(start_iso: str, end_iso: str | None = None, limit: int = 50, max_pages: int = 6) -> list[dict]:
    items: list[dict] = []
    params: dict[str, Any] = {"start": start_iso, "limit": limit, "sort": "desc",
                              "include_content": "false"}
    if end_iso:
        params["end"] = end_iso
    for _ in range(max_pages):
        res = data("/v1beta1/news", **params)
        items.extend(res.get("news", []))
        tok = res.get("next_page_token")
        if not tok:
            break
        params["page_token"] = tok
    return items
