"""quotes.py - stock / crypto quotes for the bedside watchlist (2026-12-04).

Yahoo Finance's chart + search endpoints, fetched here (server side: they send no CORS headers, so the phone can't
call them directly). Read-only, no key. Cached 30 s per symbol so a few open screens don't hammer Yahoo.
  quotes(["AAPL", "BTC-CAD"]) -> [{symbol, name, price, prev, change_pct, currency, spark: [...], ok}]
  search("apple")             -> [{symbol, name, type, exchange}]
"""
from __future__ import annotations

import json
import re
import threading
import time
import urllib.parse
import urllib.request

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
SYM_RE = re.compile(r"^[A-Za-z0-9.\-=^]{1,20}$")
_cache: dict[str, tuple[float, dict]] = {}
_lock = threading.Lock()
TTL = 30.0


def _get(url: str, timeout: float = 8.0) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _one(sym: str) -> dict:
    now = time.time()
    with _lock:
        hit = _cache.get(sym)
        if hit and now - hit[0] < TTL:
            return hit[1]
    out = {"symbol": sym, "ok": False}
    try:
        d = _get("https://query1.finance.yahoo.com/v8/finance/chart/" + urllib.parse.quote(sym)
                 + "?range=1d&interval=5m&includePrePost=false")
        res = ((d.get("chart") or {}).get("result") or [None])[0]
        if res:
            m = res.get("meta") or {}
            closes = [c for c in (((res.get("indicators") or {}).get("quote") or [{}])[0].get("close") or [])
                      if c is not None]
            price = m.get("regularMarketPrice")
            prev = m.get("chartPreviousClose") or m.get("previousClose")
            if price is not None:
                step = max(1, len(closes) // 60)              # ~60 points is plenty for a sparkline
                out = {"symbol": m.get("symbol") or sym, "ok": True,
                       "name": m.get("shortName") or m.get("longName") or sym,
                       "price": price, "prev": prev,
                       "change_pct": ((price - prev) / prev * 100) if prev else None,
                       "currency": m.get("currency") or "", "type": m.get("instrumentType") or "",
                       "market_time": m.get("regularMarketTime"),
                       "spark": closes[::step][-60:]}
    except Exception as e:                                    # network / unknown symbol: report, don't raise
        out["error"] = str(e)[:120]
    with _lock:
        _cache[sym] = (now, out)
    return out


def quotes(symbols: list[str]) -> list[dict]:
    syms = [s.strip().upper() for s in symbols if s and SYM_RE.match(s.strip())][:20]
    return [_one(s) for s in syms]


def search(q: str) -> list[dict]:
    q = (q or "").strip()[:40]
    if not q:
        return []
    try:
        d = _get("https://query1.finance.yahoo.com/v1/finance/search?quotesCount=8&newsCount=0&q="
                 + urllib.parse.quote(q))
    except Exception:
        return []
    out = []
    for r in d.get("quotes") or []:
        if not r.get("symbol") or r.get("quoteType") not in ("EQUITY", "ETF", "CRYPTOCURRENCY", "INDEX", "MUTUALFUND", "CURRENCY"):
            continue
        out.append({"symbol": r["symbol"], "name": r.get("shortname") or r.get("longname") or r["symbol"],
                    "type": r.get("quoteType"), "exchange": r.get("exchDisp") or r.get("exchange") or ""})
    return out
