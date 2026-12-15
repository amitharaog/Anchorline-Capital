"""News and filings ingestion.

Sources followed:
  * Alpaca News API (Benzinga feed: company announcements, press-wire releases,
    analyst actions). Free with the paper account; every item has a link.
  * SEC EDGAR "latest filings" feed for 8-K reports (material events filed with
    the regulator: earnings, deals, executive changes, ...).

Each item is stored once in `news_events` with a stable id, so a decision can
always be traced back to the exact story and URL it came from.
"""
from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

import requests
from sqlalchemy import select

from . import broker, config, db

SEC_8K_FEED = ("https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type=8-K"
               "&company=&dateb=&owner=include&start=0&count=100&output=atom")
SEC_TICKERS = "https://www.sec.gov/files/company_tickers.json"

# 8-K item codes worth reading; others (e.g. 9.01 exhibits only) are noise.
SEC_ITEMS = {
    "1.01": "Entry into a material definitive agreement",
    "1.02": "Termination of a material definitive agreement",
    "2.01": "Completion of acquisition or disposition",
    "2.02": "Results of operations (earnings)",
    "2.05": "Exit or restructuring costs",
    "2.06": "Material impairments",
    "3.01": "Delisting notice",
    "4.02": "Non-reliance on previous financial statements",
    "5.02": "Departure/appointment of directors or officers",
    "7.01": "Regulation FD disclosure",
    "8.01": "Other material events",
}


def _store(item: dict) -> bool:
    existing = db.one(select(db.news_events.c.id).where(db.news_events.c.id == item["id"]))
    if existing:
        return False
    db.insert_row(db.news_events, **item)
    return True


def fetch_alpaca(since: datetime) -> int:
    n = 0
    for a in broker.news(since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")):
        symbols = [s.upper() for s in a.get("symbols") or []]
        if not symbols:
            continue
        publisher = (a.get("author") or a.get("source") or "unknown").strip()[:120]
        n += _store({
            "id": f"alpaca:{a['id']}",
            "source": f"alpaca:{a.get('source', 'news')}",
            "publisher": publisher,
            "headline": (a.get("headline") or "").strip(),
            "summary": re.sub(r"<[^>]+>", "", a.get("summary") or "").strip()[:1500],
            "url": a.get("url") or "",
            "symbols": json.dumps(symbols),
            "published_at": datetime.fromisoformat(a["created_at"].replace("Z", "+00:00")),
            "evaluated": False,
        })
    return n


def _cik_to_ticker() -> dict[str, str]:
    cached = db.kv_get("sec:cik_map")
    if cached and cached.get("date") == datetime.now(timezone.utc).date().isoformat():
        return cached["map"]
    r = requests.get(SEC_TICKERS, headers={"User-Agent": config.SEC_USER_AGENT}, timeout=30)
    r.raise_for_status()
    m = {str(v["cik_str"]).zfill(10): v["ticker"].upper() for v in r.json().values()}
    db.kv_set("sec:cik_map", {"date": datetime.now(timezone.utc).date().isoformat(), "map": m})
    return m


def fetch_sec_8k(since: datetime) -> int:
    r = requests.get(SEC_8K_FEED, headers={"User-Agent": config.SEC_USER_AGENT}, timeout=30)
    r.raise_for_status()
    ns = {"a": "http://www.w3.org/2005/Atom"}
    root = ET.fromstring(r.content)
    ciks = _cik_to_ticker()
    n = 0
    for e in root.findall("a:entry", ns):
        title = e.findtext("a:title", default="", namespaces=ns)
        m = re.match(r"\s*8-K(?:/A)?\s*-\s*(.+?)\s*\((\d{10})\)", title)
        if not m:
            continue
        company, cik = m.group(1), m.group(2)
        ticker = ciks.get(cik)
        if not ticker:
            continue
        updated = datetime.fromisoformat(e.findtext("a:updated", default="", namespaces=ns))
        if updated < since:
            continue
        summary_html = e.findtext("a:summary", default="", namespaces=ns)
        items = sorted(set(re.findall(r"Item (\d\.\d\d)", summary_html)))
        meaningful = [i for i in items if i in SEC_ITEMS]
        if not meaningful:
            continue
        link = e.find("a:link", ns)
        url = link.get("href") if link is not None else ""
        acc = e.findtext("a:id", default=url, namespaces=ns)
        desc = "; ".join(f"Item {i}: {SEC_ITEMS[i]}" for i in meaningful)
        n += _store({
            "id": f"sec:{acc}"[:128],
            "source": "sec:8-K",
            "publisher": f"SEC 8-K Item {meaningful[0]}",
            "headline": f"{company} filed an 8-K: {desc}",
            "summary": desc,
            "url": url,
            "symbols": json.dumps([ticker]),
            "published_at": updated.astimezone(timezone.utc),
            "evaluated": False,
        })
    return n


def ingest(log) -> None:
    last = db.kv_get("news:last_fetch")
    since = (datetime.fromisoformat(last) - timedelta(minutes=10)) if last else \
        datetime.now(timezone.utc) - timedelta(hours=18)
    now = datetime.now(timezone.utc)
    for name, fn in (("alpaca", fetch_alpaca), ("sec", fetch_sec_8k)):
        try:
            log(f"news[{name}]: +{fn(since)} new items")
        except Exception as e:  # a broken feed must not stop the run
            log(f"news[{name}] failed: {e}")
    db.kv_set("news:last_fetch", now.isoformat())


def pending(max_age_hours: float = 20, limit: int = 300) -> list[dict]:
    cutoff = datetime.now(timezone.utc) - timedelta(hours=max_age_hours)
    out = db.rows(
        select(db.news_events)
        .where(db.news_events.c.evaluated.is_(False))
        .order_by(db.news_events.c.published_at.desc())
        .limit(limit)
    )
    fresh, stale = [], []
    for r in out:
        pub = r["published_at"]
        if pub is not None and pub.tzinfo is None:
            pub = pub.replace(tzinfo=timezone.utc)
        r["published_at"] = pub
        r["symbols"] = json.loads(r["symbols"] or "[]")
        if pub and pub >= cutoff:
            fresh.append(r)
        else:
            stale.append(r["id"])
    mark_evaluated(stale)  # too old to act on
    return fresh


def mark_evaluated(ids: list[str]) -> None:
    from sqlalchemy import update
    if ids:
        db.execute(update(db.news_events).where(db.news_events.c.id.in_(ids)).values(evaluated=True))
