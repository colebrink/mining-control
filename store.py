"""store.py - SQLite (WAL) history + events.

Tables: gpu_samples, rig_samples, events, price_samples, payouts, difficulty. One connection guarded by a lock (used from several threads).
"""
from __future__ import annotations

import json
import math
import sqlite3
import threading
import time

RANGES = {  # range -> (window seconds, bucket seconds)
    "1h": (3600, 10),
    "6h": (6 * 3600, 60),
    "24h": (24 * 3600, 300),
    "7d": (7 * 86400, 1800),
}

# price_samples: the app's own PRL/USD price (external.prl_usd), one row per 10 min, kept 120 days. It is the
# fallback series for /api/price when CoinGecko is unreachable (price.py).
PRICE_SAMPLE_GAP_S = 600
PRICE_RETENTION_DAYS = 120

SCHEMA = """
CREATE TABLE IF NOT EXISTS gpu_samples(
  ts INTEGER NOT NULL, pci TEXT NOT NULL, hashrate REAL, temp_c REAL, mem_temp_c REAL, power_w REAL,
  fan_pct REAL, core_mhz REAL, core_offset REAL, power_limit_w REAL);
CREATE INDEX IF NOT EXISTS gpu_samples_ts ON gpu_samples(ts);
CREATE TABLE IF NOT EXISTS rig_samples(ts INTEGER NOT NULL, hashrate REAL, power_w REAL, mining INTEGER);
CREATE INDEX IF NOT EXISTS rig_samples_ts ON rig_samples(ts);
CREATE TABLE IF NOT EXISTS events(ts REAL NOT NULL, level TEXT, source TEXT, message TEXT, data TEXT);
CREATE INDEX IF NOT EXISTS events_ts ON events(ts);
CREATE TABLE IF NOT EXISTS price_samples(ts INTEGER NOT NULL, usd REAL NOT NULL);
CREATE INDEX IF NOT EXISTS price_samples_ts ON price_samples(ts);
CREATE TABLE IF NOT EXISTS payouts(txhash TEXT PRIMARY KEY, ts INTEGER NOT NULL, prl REAL NOT NULL, fee_prl REAL);
CREATE INDEX IF NOT EXISTS payouts_ts ON payouts(ts);
CREATE TABLE IF NOT EXISTS difficulty(ts INTEGER PRIMARY KEY, diff REAL NOT NULL);
CREATE TABLE IF NOT EXISTS pool_balance(ts INTEGER PRIMARY KEY, prl REAL NOT NULL);
"""

GPU_SERIES = ("hashrate", "temp_c", "mem_temp_c", "power_w", "fan_pct", "core_mhz")


class Store:
    def __init__(self, path: str, clock=time.time):
        self.path = path
        self.clock = clock
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False, timeout=10, isolation_level=None)
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(SCHEMA)
        self._last_prune = 0.0

    def close(self):
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

    # ---- payouts (pool payments to the wallet; never pruned) ------------------------------------
    def add_payouts(self, rows: list[dict]) -> int:
        """Insert {txhash, ts, prl, fee_prl} rows, skipping ones already stored. Returns how many were new."""
        new = 0
        with self._lock:
            for r in rows:
                if not r.get("txhash"):
                    continue
                cur = self._conn.execute("INSERT OR IGNORE INTO payouts(txhash, ts, prl, fee_prl) VALUES (?,?,?,?)",
                                         (r["txhash"], int(r["ts"]), float(r["prl"]), float(r.get("fee_prl") or 0)))
                new += cur.rowcount or 0
        return new

    # ---- pool unpaid balance (Kryptex PPS+; one reading per external refresh, never pruned) -----------
    def add_balance(self, ts: float, prl: float) -> None:
        with self._lock:
            self._conn.execute("INSERT OR REPLACE INTO pool_balance(ts, prl) VALUES (?,?)", (int(ts), float(prl)))

    def balance_at_or_after(self, ts: float):
        """The first balance reading at or after ts -> {ts, prl}, or None."""
        with self._lock:
            r = self._conn.execute("SELECT ts, prl FROM pool_balance WHERE ts >= ? ORDER BY ts LIMIT 1",
                                   (int(ts),)).fetchone()
        return {"ts": r[0], "prl": r[1]} if r else None

    def latest_balance(self):
        with self._lock:
            r = self._conn.execute("SELECT ts, prl FROM pool_balance ORDER BY ts DESC LIMIT 1").fetchone()
        return {"ts": r[0], "prl": r[1]} if r else None

    # ---- network difficulty (difficulty.py; a few dozen rows a day, never pruned) ---------------------
    def add_difficulty(self, points) -> int:
        """Insert [[ts, diff], ...], skipping timestamps already stored. Returns how many were new."""
        new = 0
        with self._lock:
            for ts, diff in points:
                try:
                    ts, diff = int(ts), float(diff)
                except (TypeError, ValueError):
                    continue
                if math.isfinite(diff) and diff > 0:
                    cur = self._conn.execute("INSERT OR IGNORE INTO difficulty(ts, diff) VALUES (?,?)", (ts, diff))
                    new += cur.rowcount or 0
        return new

    def difficulty(self, since_ts: float = 0) -> list[list]:
        """[[ts, diff], ...] ascending from since_ts."""
        with self._lock:
            rows = self._conn.execute("SELECT ts, diff FROM difficulty WHERE ts >= ? ORDER BY ts",
                                      (int(since_ts),)).fetchall()
        return [[int(ts), float(d)] for ts, d in rows]

    def payouts(self, since_ts: float = 0) -> list[dict]:
        with self._lock:
            rows = self._conn.execute("SELECT ts, prl FROM payouts WHERE ts >= ? ORDER BY ts", (int(since_ts),)).fetchall()
        return [{"ts": r[0], "prl": r[1]} for r in rows]

    def payout_stats(self) -> dict:
        with self._lock:
            n, total, first, last = self._conn.execute("SELECT COUNT(*), COALESCE(SUM(prl),0), MIN(ts), MAX(ts) FROM payouts").fetchone()
        return {"count": n, "total_prl": total, "first_ts": first, "last_ts": last}

    # ---- events -------------------------------------------------------------------------------
    def add_event(self, level: str, source: str, message: str, data=None, ts=None) -> dict:
        ev = {"ts": float(ts if ts is not None else self.clock()), "level": level, "source": source,
              "message": str(message)}
        with self._lock:
            self._conn.execute("INSERT INTO events(ts, level, source, message, data) VALUES (?,?,?,?,?)",
                               (ev["ts"], level, source, ev["message"], json.dumps(data) if data is not None else None))
        return ev

    def events(self, limit: int = 200) -> list[dict]:
        limit = max(1, min(int(limit), 5000))
        with self._lock:
            rows = self._conn.execute(
                "SELECT ts, level, source, message, data FROM events ORDER BY ts DESC, rowid DESC LIMIT ?",
                (limit,)).fetchall()
        out = []
        for ts, level, source, message, data in rows:
            ev = {"ts": ts, "level": level, "source": source, "message": message}
            if data:
                try:
                    ev["data"] = json.loads(data)
                except Exception:
                    pass
            out.append(ev)
        return out

    # ---- samples ------------------------------------------------------------------------------
    def sample(self, gpus: list[dict], total_hashrate: float, power_w: float, mining: bool, ts=None) -> None:
        ts = int(ts if ts is not None else self.clock())
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                self._conn.execute("INSERT INTO rig_samples(ts, hashrate, power_w, mining) VALUES (?,?,?,?)",
                                   (ts, float(total_hashrate or 0), float(power_w or 0), 1 if mining else 0))
                for g in gpus:
                    self._conn.execute(
                        "INSERT INTO gpu_samples(ts, pci, hashrate, temp_c, mem_temp_c, power_w, fan_pct, core_mhz,"
                        " core_offset, power_limit_w) VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (ts, g.get("pci"), g.get("hashrate"), g.get("temp_c"), g.get("mem_temp_c"), g.get("power_w"),
                         g.get("fan_pct"), g.get("core_mhz"), g.get("core_offset"), g.get("power_limit_w")))
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def prune(self, retention_days: float, force: bool = False) -> int:
        """Delete rows older than retention; runs at most once an hour unless forced. Returns rows deleted."""
        now = self.clock()
        if not force and now - self._last_prune < 3600:
            return 0
        self._last_prune = now
        cutoff = now - float(retention_days) * 86400
        price_cutoff = now - PRICE_RETENTION_DAYS * 86400
        with self._lock:
            n = 0
            for table in ("gpu_samples", "rig_samples", "events"):
                cur = self._conn.execute(f"DELETE FROM {table} WHERE ts < ?", (cutoff,))
                n += cur.rowcount or 0
            cur = self._conn.execute("DELETE FROM price_samples WHERE ts < ?", (price_cutoff,))
            n += cur.rowcount or 0
        return n

    # ---- price samples (fallback series for /api/price) ------------------------------------------
    def add_price_sample(self, usd, ts=None, min_gap_s: int = PRICE_SAMPLE_GAP_S) -> bool:
        """Record the app's own PRL/USD price. At most one row per min_gap_s (restarts do not duplicate).
        Returns True when a row was written."""
        try:
            usd = float(usd)
        except (TypeError, ValueError):
            return False
        if not math.isfinite(usd) or usd <= 0:
            return False
        ts = int(ts if ts is not None else self.clock())
        with self._lock:
            row = self._conn.execute("SELECT MAX(ts) FROM price_samples").fetchone()
            last = row[0] if row and row[0] is not None else None
            if last is not None and ts - int(last) < min_gap_s:
                return False
            self._conn.execute("INSERT INTO price_samples(ts, usd) VALUES (?,?)", (ts, usd))
        return True

    def price_samples(self, seconds: int, now=None) -> list[list]:
        """[[ts, usd], ...] ascending for the last N seconds."""
        now = now if now is not None else self.clock()
        with self._lock:
            rows = self._conn.execute("SELECT ts, usd FROM price_samples WHERE ts >= ? ORDER BY ts",
                                      (int(now - seconds),)).fetchall()
        return [[int(ts), float(usd)] for ts, usd in rows]

    def avg_rig_hashrate(self, seconds: int = 600, now=None) -> float | None:
        """Average total hashrate over the last N seconds while mining (None if no samples)."""
        now = now if now is not None else self.clock()
        with self._lock:
            row = self._conn.execute("SELECT AVG(hashrate) FROM rig_samples WHERE ts >= ? AND mining = 1",
                                     (int(now - seconds),)).fetchone()
        return float(row[0]) if row and row[0] is not None else None

    def uptime(self, since_ts: float, interval_s: float, now=None) -> float | None:
        """Fraction of [since_ts, now] spent mining with hashrate > 0. Samples are written every interval_s while
        the server runs, so gaps (server down, PC off) count as not mining. None for a window under 10 minutes."""
        now = now if now is not None else self.clock()
        span = now - since_ts
        if span < 600:
            return None
        with self._lock:
            n = self._conn.execute("SELECT COUNT(*) FROM rig_samples WHERE ts >= ? AND ts <= ? AND mining = 1"
                                   " AND hashrate > 0", (int(since_ts), int(now))).fetchone()[0]
        return max(0.0, min(1.0, n * float(interval_s) / span))

    def history(self, rng: str = "1h", now=None) -> dict:
        if rng not in RANGES:
            raise ValueError(f"range must be one of {', '.join(RANGES)}")
        window, step = RANGES[rng]
        now = int(now if now is not None else self.clock())
        end = (now // step) * step
        start = end - window + step
        n = window // step
        t = [start + i * step for i in range(n)]

        def idx(bucket):
            i = (bucket - start) // step
            return i if 0 <= i < n else None

        total = [None] * n
        power = [None] * n
        with self._lock:
            rows = self._conn.execute(
                "SELECT (ts / ?) * ? AS b, AVG(hashrate), AVG(power_w) FROM rig_samples WHERE ts >= ? AND ts < ?"
                " GROUP BY b", (step, step, start, end + step)).fetchall()
            for b, hr, pw in rows:
                i = idx(int(b))
                if i is not None:
                    total[i] = hr
                    power[i] = pw
            grows = self._conn.execute(
                "SELECT pci, (ts / ?) * ? AS b, AVG(hashrate), AVG(temp_c), AVG(mem_temp_c), AVG(power_w),"
                " AVG(fan_pct), AVG(core_mhz) FROM gpu_samples WHERE ts >= ? AND ts < ? GROUP BY pci, b",
                (step, step, start, end + step)).fetchall()
        gpus: dict[str, dict] = {}
        for pci, b, *vals in grows:
            series = gpus.setdefault(pci, {k: [None] * n for k in GPU_SERIES})
            i = idx(int(b))
            if i is None:
                continue
            for k, v in zip(GPU_SERIES, vals):
                series[k][i] = v
        return {"range": rng, "step_s": step, "t": t, "total_hashrate": total, "power_w": power, "gpus": gpus}
