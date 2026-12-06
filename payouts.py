"""payouts.py - the real money: every PRL the pools actually paid to the wallet, kept in the history DB.

Sources: HeroMiners (until 2026-11-18, history kept) and Kryptex Pool (from 2026-11-18). Both are synced every
round; rows are keyed by txid, so the two never collide.

The Earnings tile shows an estimate from hashrate, difficulty and price. This shows what actually arrived:
today / 7 days / 30 days / lifetime, in PRL and C$ at the current price, a 14-day bar series, and
actual-vs-estimate so you can see whether a tweak really paid off.

Kryptex payouts also arrive through external.py's pool refresh (payout_sink), and its unpaid-balance readings are
kept in `pool_balance`, so earned() = payouts + balance change gives the real PRL/day without payout-timing lumps.

HeroMiners `get_payments?address=..&time=T` returns a page of payments older than T, so the first sync walks
back through the whole history once; after that one page every refresh is enough.
"""
from __future__ import annotations

import datetime
import threading
import time
import urllib.parse

from external import KX_PAYOUTS_URL, http_get_json, parse_kryptex_payouts, parse_payments

PAGE_URL = "https://pearl.herominers.com/api/get_payments?address={wallet}&time={t}"
REFRESH_S = 30 * 60
RETRY_S = 5 * 60          # a pool that failed this round is retried soon, not in 30 min
MAX_PAGES = 200
MIN_EARN_SPAN_S = 6 * 3600   # need this much balance history before showing an "earning" rate


def local_midnight(now: float) -> float:
    d = datetime.datetime.fromtimestamp(now)
    return d.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


class Payouts:
    def __init__(self, store, get_settings, log, fetch=http_get_json, clock=time.time):
        self.store, self.get_settings, self.log, self.fetch, self.clock = store, get_settings, log, fetch, clock
        self._stop = threading.Event()
        self._thread = None
        self.last_sync = None
        self.last_error = ""
        self.backfilled = False
        self._kx_backfilled = False

    def start(self):
        if not self._thread:
            self._thread = threading.Thread(target=self._loop, name="payouts", daemon=True)
            self._thread.start()

    def stop(self):
        self._stop.set()

    def _loop(self):
        while not self._stop.is_set():
            try:
                self.sync()
            except Exception as e:
                self.last_error = str(e)
                self.log.exception("payout sync failed")
            self._stop.wait(RETRY_S if self.last_error else REFRESH_S)

    def _page(self, wallet: str, before: float) -> list[dict]:
        doc = self.fetch(PAGE_URL.format(wallet=urllib.parse.quote(wallet), t=int(before)), timeout=20)
        return parse_payments(doc if isinstance(doc, list) else (doc or {}).get("payments"))

    def sync(self) -> int:
        """Pull new payouts from every pool; on the first run walk back through the whole history."""
        wallet = self.get_settings().get("wallet")
        if not wallet:
            return 0
        errors, new = [], 0
        for name, fn in (("herominers", self._sync_herominers), ("kryptex", self._sync_kryptex)):
            try:
                new += fn(wallet)
            except Exception as e:
                errors.append(f"{name}: {e}")
        if len(errors) == 2:
            raise RuntimeError("; ".join(errors))
        if errors:
            self.log.warning("payout sync partial failure: %s", "; ".join(errors))
        self.last_sync, self.last_error = self.clock(), "; ".join(errors)
        return new

    def earned(self, window_s: float, now: float):
        """What the pool actually credited over ~window_s: payouts in the span + change in the unpaid balance.
        PPS+ credits every share, so this is real earnings (after the pool fee), independent of payout timing.
        Returns {prl, span_s, prl_day} or None when there isn't MIN_EARN_SPAN_S of balance history yet."""
        b1 = self.store.latest_balance()
        b0 = self.store.balance_at_or_after(now - window_s)
        if not b0 or not b1 or b1["ts"] - b0["ts"] < MIN_EARN_SPAN_S:
            return None
        paid = sum(r["prl"] for r in self.store.payouts(b0["ts"] + 1) if r["ts"] <= b1["ts"])
        prl = paid + b1["prl"] - b0["prl"]
        span = b1["ts"] - b0["ts"]
        return {"prl": prl, "span_s": span, "prl_day": prl / span * 86400}

    def _sync_kryptex(self, wallet: str) -> int:
        """Kryptex pages newest-first via `next`; stop at the first page with nothing new once backfilled."""
        url, new = KX_PAYOUTS_URL.format(wallet=urllib.parse.quote(wallet)), 0
        for _ in range(MAX_PAGES):
            doc = self.fetch(url, timeout=20) or {}
            rows = parse_kryptex_payouts(doc.get("results"))
            added = self.store.add_payouts(rows) if rows else 0
            new += added
            url = doc.get("next")
            if not url or (added == 0 and self._kx_backfilled):
                break
        self._kx_backfilled = True
        return new

    def _sync_herominers(self, wallet: str) -> int:
        new, before = 0, self.clock() + 60
        for _ in range(MAX_PAGES):
            rows = self._page(wallet, before)
            if not rows:
                self.backfilled = True
                break
            added = self.store.add_payouts(rows)
            new += added
            if added == 0 and self.backfilled:
                break                                  # caught up with what we already have
            oldest = min(r["ts"] for r in rows)
            if oldest >= before:
                break
            before = oldest
        return new

    def doc(self, prl_cad=None, est_prl_day=None, pending_prl=None, now=None) -> dict:
        now = self.clock() if now is None else now
        rows = self.store.payouts(now - 31 * 86400)
        st = self.store.payout_stats()
        today0 = local_midnight(now)

        def total(since):
            return sum(r["prl"] for r in rows if r["ts"] >= since)
        days = []
        for i in range(13, -1, -1):
            d0 = today0 - i * 86400
            days.append({"day": datetime.datetime.fromtimestamp(d0).strftime("%a %d"),
                         "prl": round(sum(r["prl"] for r in rows if d0 <= r["ts"] < d0 + 86400), 4)})
        out = {"today_prl": total(today0), "d7_prl": total(now - 7 * 86400), "d30_prl": total(now - 30 * 86400),
               "lifetime_prl": st["total_prl"], "count": st["count"], "first_ts": st["first_ts"], "last_ts": st["last_ts"],
               "pending_prl": pending_prl, "days": days, "last_sync": self.last_sync, "error": self.last_error,
               "backfilled": self.backfilled}
        if prl_cad:
            for k in ("today", "d7", "d30", "lifetime"):
                out[f"{k}_cad"] = out[f"{k}_prl"] * prl_cad
            out["held_cad"] = (st["total_prl"] + (pending_prl or 0)) * prl_cad
        # earned (paid + unpaid-balance change) is exact and doesn't depend on when the pool happens to pay
        e24, e7 = self.earned(86400, now), self.earned(7 * 86400, now)
        out["earned_24h"] = e24
        out["earned_7d"] = e7
        best = e7 or e24
        if est_prl_day and best:
            out["actual_vs_est"] = best["prl_day"] / est_prl_day
            out["actual_basis_h"] = round(best["span_s"] / 3600, 1)
        elif est_prl_day and st["first_ts"] and st["first_ts"] < now - 7 * 86400:
            # no balance history yet: fall back to payouts, which lag and arrive in ~1 PRL lumps
            out["actual_vs_est"] = (out["d7_prl"] / 7) / est_prl_day
            out["actual_basis_h"] = None
        if prl_cad:
            for k in ("earned_24h", "earned_7d"):
                if out[k]:
                    out[k]["cad_day"] = out[k]["prl_day"] * prl_cad
        return out
