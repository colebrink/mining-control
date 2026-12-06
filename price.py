"""price.py - Pearl (PRL) price history for the chart panel: GET /api/price?days=1|7|30|90.

Primary source: CoinGecko market_chart for coin id "pearl-2" (https://www.coingecko.com/en/coins/pearl-2). The free API
needs no key but is rate-limited, so every days-range is cached for 10 minutes in memory and persisted to
data/price-cache.json (a restart serves the cache instead of refetching). Fetches happen on demand in the request
thread with a 10 s timeout; /api/state never waits on this.
Fallback: the app's own price samples (store.price_samples, one per 10 min from external.prl_usd) with source "local".
"""
from __future__ import annotations

import copy
import json
import math
import os
import threading
import time

from external import http_get_json
from settings import atomic_write_json

COIN_ID = "pearl-2"
CHART_URL = "https://api.coingecko.com/api/v3/coins/{coin}/market_chart?vs_currency=usd&days={days}"
DAYS = (1, 7, 30, 90)
CACHE_TTL_S = 600            # serve a cached series this long before asking CoinGecko again
STALE_CACHE_OK_S = 6 * 3600  # after a failed refresh, a cached series younger than this beats the local samples
FAIL_BACKOFF_S = 60          # after a failed fetch, do not retry for this long (429s otherwise pile up)
FETCH_TIMEOUT_S = 10.0
MAX_POINTS = 400


# ---- pure helpers (unit-tested) --------------------------------------------------------------------
def parse_market_chart(doc) -> list[list]:
    """CoinGecko market_chart -> [[ts_seconds, usd], ...] ascending; junk entries are dropped."""
    prices = doc.get("prices") if isinstance(doc, dict) else None
    if not isinstance(prices, list):
        raise ValueError("market_chart: 'prices' missing")
    out = []
    for p in prices:
        try:
            ts, usd = float(p[0]) / 1000.0, float(p[1])
        except (TypeError, ValueError, IndexError):
            continue
        if math.isfinite(ts) and math.isfinite(usd) and usd > 0:
            out.append([int(ts), usd])
    out.sort(key=lambda q: q[0])
    return out


def downsample(points: list, limit: int = MAX_POINTS) -> list:
    """Keep at most `limit` points: every k-th point, and always the newest one (the current price stays exact)."""
    n = len(points)
    if n <= limit:
        return list(points)
    k = -(-n // limit)  # ceil(n / limit)
    out = list(points[::k])
    if (n - 1) % k != 0:  # the last point was not on the stride
        if len(out) >= limit:
            out[-1] = points[-1]
        else:
            out.append(points[-1])
    return out


def change_pct(points: list):
    """Percent change first -> last over the series (None when there is no usable pair)."""
    if len(points) < 2:
        return None
    first, last = points[0][1], points[-1][1]
    if not first or first <= 0:
        return None
    return (last / first - 1.0) * 100.0


def _float(v, default=0.0):
    try:
        f = float(v)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


# ---- service ----------------------------------------------------------------------------------------
class PriceService:
    """doc(days, external_doc) returns the /api/price document. record_sample() feeds the local fallback series."""

    def __init__(self, store, cache_path: str, log, clock=time.time, fetch=http_get_json):
        self.store = store
        self.cache_path = cache_path
        self.log = log
        self.clock = clock
        self.fetch = fetch
        self._lock = threading.Lock()        # protects _cache
        self._fetch_lock = threading.Lock()  # one CoinGecko request at a time
        self._cache: dict[int, dict] = {}    # days -> {"fetched": ts, "points": [[ts, usd], ...]}
        self._fail: dict[int, float] = {}    # days -> ts of the last failed fetch
        self._load_cache()

    # ---- persistence
    def _load_cache(self):
        try:
            if not os.path.exists(self.cache_path):
                return
            with open(self.cache_path, "r", encoding="utf-8") as f:
                saved = json.load(f)
            if not isinstance(saved, dict):
                return
            loaded = {}
            for key, entry in saved.items():
                try:
                    days = int(key)
                    points = [[int(p[0]), float(p[1])] for p in entry["points"]]
                    fetched = float(entry["fetched"])
                except (TypeError, ValueError, KeyError, IndexError):
                    continue
                if days in DAYS and points:
                    loaded[days] = {"fetched": fetched, "points": points}
            with self._lock:
                self._cache.update(loaded)
        except Exception as e:
            self.log.warning("price cache unreadable: %s", e)

    def _save_cache(self):
        try:
            with self._lock:
                snap = {str(d): copy.deepcopy(e) for d, e in self._cache.items()}
            atomic_write_json(self.cache_path, snap)
        except Exception as e:
            self.log.warning("price cache write failed: %s", e)

    def _cached(self, days: int):
        with self._lock:
            e = self._cache.get(days)
            return copy.deepcopy(e) if e else None

    # ---- local samples
    def record_sample(self, ts, usd) -> bool:
        """Called by the external refresher (every refresh_min) with the app's own PRL/USD price."""
        try:
            return self.store.add_price_sample(usd, ts=ts)
        except Exception as e:
            self.log.warning("price sample failed: %s", e)
            return False

    # ---- fetching
    def _refresh(self, days: int, now: float):
        """Fetch the series from CoinGecko. Returns (points, fetched_ts) or None on failure/backoff."""
        if now - self._fail.get(days, -1e12) < FAIL_BACKOFF_S:
            return None
        with self._fetch_lock:
            entry = self._cached(days)  # another request may have refreshed while we waited for the lock
            if entry and now - entry["fetched"] < CACHE_TTL_S:
                return entry["points"], entry["fetched"]
            try:
                raw = self.fetch(CHART_URL.format(coin=COIN_ID, days=days), timeout=FETCH_TIMEOUT_S)
                points = downsample(parse_market_chart(raw))
                if not points:
                    raise ValueError("empty price series")
            except Exception as e:
                self._fail[days] = now
                self.log.warning("price chart fetch failed (days=%s): %s", days, e)
                return None
            self._fail.pop(days, None)
            with self._lock:
                self._cache[days] = {"fetched": now, "points": points}
        self._save_cache()
        return points, now

    # ---- document
    def doc(self, days: int, ext: dict | None = None, now=None) -> dict:
        if days not in DAYS:
            raise ValueError(f"days must be one of {', '.join(str(d) for d in DAYS)}")
        now = now if now is not None else self.clock()
        ext = ext or {}
        source = "coingecko"
        entry = self._cached(days)
        if entry and now - entry["fetched"] < CACHE_TTL_S:
            points, updated = entry["points"], entry["fetched"]
        else:
            got = self._refresh(days, now)
            if got is not None:
                points, updated = got
            elif entry and now - entry["fetched"] < STALE_CACHE_OK_S:
                points, updated = entry["points"], entry["fetched"]
            else:
                local = self.store.price_samples(days * 86400, now)
                if local:
                    points, updated, source = downsample(local), local[-1][0], "local"
                elif entry:
                    points, updated = entry["points"], entry["fetched"]
                else:
                    points, updated, source = [], None, "local"
        current = _float(ext.get("prl_usd"))
        if current <= 0 and points:
            current = points[-1][1]
        usd_cad = _float(ext.get("usd_cad"), 1.0) or 1.0
        return {
            "coin": "pearl",
            "currency": "usd",
            "days": days,
            "points": points,
            "usd_cad": usd_cad,
            "current_usd": current,
            "change_pct": change_pct(points),
            "source": source,
            "updated": updated,
        }
