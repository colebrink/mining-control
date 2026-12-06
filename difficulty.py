"""difficulty.py - Pearl network difficulty: the current value, how it moved, and its history (GET /api/difficulty).

Source: HeroMiners' pool stats (https://pearl.herominers.com/api/stats), checked every 30 min. It carries
  network.difficulty      - the current network difficulty (pool scale, the number HeroMiners shows)
  charts.difficulty       - the last ~24 h, one point per 12 min: [[ts, diff, n], ...]
  charts.difficulty_daily - daily averages for the last 30 days, newest first, no timestamps
Every check stores the current value and the 24 h series; the daily averages only backfill days older than anything
already stored (so the history reaches back 30 days on the first run, then grows from the app's own readings).
PRL per TH/s per day is proportional to 1 / difficulty, so difficulty up X % = the same rig earns 1/(1+X) as much.
"""
from __future__ import annotations

import json
import math
import threading
import time

from external import http_get_json
from price import downsample
from settings import atomic_write_json

STATS_URL = "https://pearl.herominers.com/api/stats"
CHECK_S = 30 * 60
DAY = 86400
CHANGES = {"1d": (DAY, 3600), "7d": (7 * DAY, DAY / 2), "30d": (30 * DAY, DAY)}   # window -> (age, tolerance)


def _num(v):
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def parse_stats(doc: dict, now: float) -> dict:
    """HeroMiners /api/stats -> {current, height, block_time_s, network_hs, intraday:[[ts,d]], daily:[[ts,d]]}."""
    net = doc.get("network") or {}
    charts = doc.get("charts") or {}
    current = _num(net.get("difficulty"))
    if not current or current <= 0:
        raise ValueError("network.difficulty missing")
    intraday = []
    for p in charts.get("difficulty") or []:
        if isinstance(p, list) and len(p) >= 2 and _num(p[0]) and _num(p[1]):
            intraday.append([int(float(p[0])), float(p[1])])
    daily = []
    for i, v in enumerate(charts.get("difficulty_daily") or []):
        if i and _num(v):   # [0] is the last 24 h, which the intraday series already covers
            daily.append([int(now - (i + 0.5) * DAY), float(v)])
    return {"current": current, "height": net.get("height"), "block_time_s": _num(net.get("difficultyTarget")),
            "network_hs": _num(net.get("networkHashps")), "intraday": sorted(intraday), "daily": sorted(daily)}


def value_near(points: list, ts: float, tol: float):
    """Difficulty of the stored point closest to ts, if one lies within tol seconds."""
    best = None
    for t, d in points:
        if abs(t - ts) <= tol and (best is None or abs(t - ts) < abs(best[0] - ts)):
            best = (t, d)
    return best[1] if best else None


class Difficulty:
    def __init__(self, store, cache_path: str, log, fetch=http_get_json, clock=time.time):
        self.store, self.cache_path, self.log, self.fetch, self.clock = store, cache_path, log, fetch, clock
        self._stop = threading.Event()
        self._thread = None
        self.state = {"current": None, "height": None, "block_time_s": None, "network_hs": None, "updated": None,
                      "error": ""}
        try:
            with open(cache_path, encoding="utf-8") as f:
                self.state.update(json.load(f))
        except Exception:
            pass

    def start(self):
        if not self._thread:
            self._thread = threading.Thread(target=self._loop, name="difficulty", daemon=True)
            self._thread.start()

    def stop(self):
        self._stop.set()

    def _loop(self):
        while not self._stop.is_set():
            try:
                self.check()
            except Exception as e:
                self.state["error"] = str(e)
                self.log.warning("difficulty check failed: %s", e)
            self._stop.wait(CHECK_S)

    def check(self) -> dict:
        now = self.clock()
        p = parse_stats(self.fetch(STATS_URL, timeout=20), now)
        stored = self.store.difficulty()
        oldest = stored[0][0] if stored else now
        self.store.add_difficulty([q for q in p["daily"] if q[0] < oldest - DAY / 2])
        self.store.add_difficulty(p["intraday"] + [[int(now), p["current"]]])
        self.state.update({k: p[k] for k in ("current", "height", "block_time_s", "network_hs")},
                          updated=now, error="")
        try:
            atomic_write_json(self.cache_path, self.state)
        except Exception as e:
            self.log.warning("difficulty cache write failed: %s", e)
        return self.state

    def doc(self, now=None) -> dict:
        """Summary for /api/state: current difficulty and its change over 24 h / 7 d / 30 d (percent)."""
        now = now if now is not None else self.clock()
        cur = self.state.get("current")
        pts = self.store.difficulty(now - 31 * DAY)
        change = {}
        for key, (age, tol) in CHANGES.items():
            old = value_near(pts, now - age, tol)
            change[key] = (cur / old - 1) * 100 if cur and old else None
        return dict(self.state, change_pct=change)

    def series(self, days: int, now=None) -> dict:
        """GET /api/difficulty?days=1|7|30|0 (0 = everything stored)."""
        now = now if now is not None else self.clock()
        pts = self.store.difficulty(now - days * DAY if days else 0)
        chg = (pts[-1][1] / pts[0][1] - 1) * 100 if len(pts) >= 2 and pts[0][1] else None
        return {"days": days, "points": downsample(pts), "change_pct": chg, "updated": self.state.get("updated"),
                "first_ts": pts[0][0] if pts else None}
