"""external.py - HeroMiners account, WhatToMine, BTC price, USD->CAD. Cached, persisted, refreshed in its own thread.

Every fetch has a timeout and failures keep the last good value ("stale, keep last").
"""
from __future__ import annotations

import copy
import json
import os
import threading
import time
import urllib.parse
import urllib.request

from settings import atomic_write_json

WTM_URL = "https://whattomine.com/coins.json"
BTC_URL = ("https://api.coingecko.com/api/v3/simple/price?ids=bitcoin,pearl-2&vs_currencies=usd"
           "&include_24hr_change=true&include_24hr_vol=true&include_last_updated_at=true")
# PRL's real markets (2026-11-21: Kraken + Coinbase USD books, CoinGecko's volume-weighted aggregate of ~10 CEXes).
# WhatToMine's BTC rate tracks a thin SafeTrade PRL/BTC pair (~$6k/day) and read ~5% low, so it's only a fallback.
KRAKEN_URL = "https://api.kraken.com/0/public/Ticker?pair=PEARLUSD"
COINBASE_URL = "https://api.exchange.coinbase.com/products/PEARL-USD/stats"
MARKET_FRESH_S = 30 * 60
FX_URL = "https://api.frankfurter.dev/v1/latest?base=USD&symbols=CAD"
HERO_URL = "https://pearl.herominers.com/api/stats_address?address={wallet}"
# Kryptex Pool (PPS+, since 2026-11-18). Public, no key. Base paths found in pool.kryptex.com's own front-end.
KX_BASE = "https://pool.kryptex.com/prl/api"
KX_BALANCE_URL = KX_BASE + "/v1/miner/balance/{wallet}"
KX_PAYSTATS_URL = KX_BASE + "/v1/miner/payouts/{wallet}/stats"
KX_PAYOUTS_URL = KX_BASE + "/v1/miner/payouts/{wallet}"
KX_WORKERS_URL = KX_BASE + "/v3/miner/workers/{wallet}"


def pool_is_kryptex(settings: dict) -> bool:
    return "kryptex" in str(((settings or {}).get("pool") or {}).get("url", "")).lower()

FALLBACK_HASH_FACTOR = 9.01e15 / 2097152  # pool units -> H/s when the snapshot difficulty is unknown
SAT = 1e-8

EMPTY_ACCOUNT = {"updated": None, "hashrate_1h_ths": 0.0, "hashrate_6h_ths": 0.0, "hashrate_24h_ths": 0.0,
                 "balance_prl": 0.0, "paid_prl": 0.0, "last_share": None, "shares_good": 0, "shares_stale": 0,
                 "shares_invalid": 0, "payments": [], "paid_24h_prl": 0.0, "paid_7d_prl": 0.0}


def http_get_json(url: str, timeout: float = 20.0):
    req = urllib.request.Request(url, headers={"User-Agent": "MiningControl/1.0", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


# ---- pure parsers (unit-tested) --------------------------------------------------------------------
def parse_payments(payments) -> list[dict]:
    """HeroMiners `payments`: flat array alternating "txhash:amount:fee[:mixin]" and unix ts -> [{ts, prl, txhash, fee_prl}]."""
    out = []
    if not isinstance(payments, list):
        return out
    i = 0
    while i + 1 < len(payments):
        entry, ts = payments[i], payments[i + 1]
        i += 2
        if not isinstance(entry, str):
            continue
        parts = entry.split(":")
        if len(parts) < 2:
            continue
        try:
            amount = int(parts[1]) * SAT
            fee = int(parts[2]) * SAT if len(parts) > 2 and parts[2] else 0.0
            ts_i = int(float(ts))
        except (TypeError, ValueError):
            continue
        out.append({"ts": ts_i, "prl": amount, "txhash": parts[0], "fee_prl": fee})
    out.sort(key=lambda p: p["ts"], reverse=True)
    return out


def hash_factor(pool_difficulty, last_job_difficulty) -> float:
    try:
        pd, lj = float(pool_difficulty), float(last_job_difficulty)
        if pd > 0 and lj > 0:
            return pd / lj
    except (TypeError, ValueError):
        pass
    return FALLBACK_HASH_FACTOR


def _int(v, default=0):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default


def _float(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def account_from_stats(doc: dict, pool_difficulty=None, now=None) -> dict:
    """Build the `external.account` block from a stats_address document."""
    now = now if now is not None else time.time()
    stats = doc.get("stats") or {}
    workers = doc.get("workers") or []
    last_job = None
    for w in workers:
        if isinstance(w, dict) and w.get("lastJobDifficulty"):
            last_job = w["lastJobDifficulty"]
            break
    factor = hash_factor(pool_difficulty, last_job)
    payments = parse_payments(doc.get("payments"))
    paid_24h = _int(stats.get("payments_24h")) * SAT if stats.get("payments_24h") is not None else \
        sum(p["prl"] for p in payments if p["ts"] >= now - 86400)
    paid_7d = _int(stats.get("payments_7d")) * SAT if stats.get("payments_7d") is not None else \
        sum(p["prl"] for p in payments if p["ts"] >= now - 7 * 86400)
    return {
        "updated": now,
        "hashrate_1h_ths": _float(stats.get("hashrate_1h")) * factor / 1e12,
        "hashrate_6h_ths": _float(stats.get("hashrate_6h")) * factor / 1e12,
        "hashrate_24h_ths": _float(stats.get("hashrate_24h")) * factor / 1e12,
        "hash_factor": factor,
        "balance_prl": _int(stats.get("balance")) * SAT,
        "paid_prl": _int(stats.get("paid")) * SAT,
        "last_share": _int(stats.get("lastShare"), None),
        "shares_good": _int(stats.get("shares_good")),
        "shares_stale": _int(stats.get("shares_stale")),
        "shares_invalid": _int(stats.get("shares_invalid")),
        "payments": [{"ts": p["ts"], "prl": p["prl"]} for p in payments[:20]],
        "paid_24h_prl": paid_24h,
        "paid_7d_prl": paid_7d,
    }


def revenue_per_ths_day_usd(block_time, block_reward, nethash, exchange_rate_btc, btc_usd) -> float:
    """(86400/block_time) x block_reward x (1e12/nethash) x exchange_rate x btc_usd."""
    bt, br, nh, xr, btc = map(_float, (block_time, block_reward, nethash, exchange_rate_btc, btc_usd))
    if bt <= 0 or nh <= 0:
        return 0.0
    return (86400.0 / bt) * br * (1e12 / nh) * xr * btc


def market_price(markets: dict, now: float, fallback_usd: float, fallback_change=None) -> dict:
    """PRL/USD = median of the market quotes fetched in the last MARKET_FRESH_S (Kraken, Coinbase, CoinGecko).
    24 h change from CoinGecko's aggregate, else Coinbase's 24 h open. Falls back to WhatToMine x BTC."""
    fresh = {k: v for k, v in (markets or {}).items()
             if isinstance(v, dict) and _float(v.get("usd")) > 0 and now - _float(v.get("ts")) <= MARKET_FRESH_S}
    if not fresh:
        return {"usd": fallback_usd, "source": "whattomine" if fallback_usd > 0 else "none", "sources": {},
                "spread_pct": None, "change_24h_pct": fallback_change}
    quotes = sorted(_float(v["usd"]) for v in fresh.values())
    n = len(quotes)
    usd = quotes[n // 2] if n % 2 else (quotes[n // 2 - 1] + quotes[n // 2]) / 2
    change = None
    for k in ("coingecko", "coinbase"):
        if fresh.get(k, {}).get("change_24h_pct") is not None:
            change = _float(fresh[k]["change_24h_pct"])
            break
    return {"usd": usd, "source": "median of " + ", ".join(sorted(fresh)),
            "sources": {k: round(_float(v["usd"]), 4) for k, v in fresh.items()},
            "spread_pct": (quotes[-1] / quotes[0] - 1) * 100 if n > 1 else 0.0,
            "change_24h_pct": change if change is not None else fallback_change}


def prl_per_ths_day(block_time, block_reward, nethash) -> float:
    bt, br, nh = map(_float, (block_time, block_reward, nethash))
    if bt <= 0 or nh <= 0:
        return 0.0
    return (86400.0 / bt) * br * (1e12 / nh)


def parse_kryptex_payouts(results) -> list[dict]:
    """Kryptex /miner/payouts results -> [{ts, prl, txhash, fee_prl}] (only FINISHED ones with a txid)."""
    out = []
    for r in results or []:
        if not isinstance(r, dict) or not r.get("txid"):
            continue
        if str(r.get("status", "FINISHED")).upper() not in ("FINISHED", "COMPLETED", "PAID", "SUCCESS"):
            continue
        ts = _int(r.get("date"), None)
        if ts is None:
            continue
        if ts > 1e11:          # milliseconds
            ts //= 1000
        prl = _float(r.get("received")) or _float(r.get("amount"))
        out.append({"ts": int(ts), "prl": prl, "txhash": str(r["txid"]), "fee_prl": _float(r.get("fee"))})
    out.sort(key=lambda p: p["ts"], reverse=True)
    return out


def account_from_kryptex(balance: dict, paystats: dict, workers: dict, payouts: list[dict], now=None) -> dict:
    """Build the same `external.account` block from Kryptex documents."""
    now = now if now is not None else time.time()
    ws = [w for w in ((workers or {}).get("results") or []) if isinstance(w, dict)]
    last_share = max((_int(w.get("last_share"), 0) for w in ws), default=0)
    if last_share > 1e11:
        last_share //= 1000

    def hs(key):
        return sum(_float(w.get(key)) for w in ws) / 1e12
    return {
        "updated": now,
        "source": "kryptex",
        "hashrate_1h_ths": hs("avg_hashrate_30m"),
        "hashrate_6h_ths": hs("avg_hashrate_3h"),
        "hashrate_24h_ths": hs("avg_hashrate_24h"),
        "hash_factor": 1.0,
        # unpaid = everything earned but not yet sent (PPS+ credits per share; matures ~100 blocks)
        "balance_prl": _float((balance or {}).get("total")),
        "balance_confirmed_prl": _float((balance or {}).get("confirmed")),
        "balance_unconfirmed_prl": _float((balance or {}).get("unconfirmed")),
        "payout_threshold_prl": _float((balance or {}).get("threshold"), 1.0),
        "paid_prl": _float((paystats or {}).get("paid")),
        "last_share": last_share or None,
        "shares_good": sum(_int(w.get("valid")) for w in ws),
        "shares_stale": sum(_int(w.get("stale")) for w in ws),
        "shares_invalid": sum(_int(w.get("invalid")) for w in ws),
        "workers_online": sum(1 for w in ws if w.get("status") == "online"),
        "latest_agent": next((w.get("latest_agent") for w in ws if w.get("latest_agent")), None),
        "payments": [{"ts": p["ts"], "prl": p["prl"]} for p in payouts[:20]],
        "paid_24h_prl": sum(p["prl"] for p in payouts if p["ts"] >= now - 86400),
        "paid_7d_prl": sum(p["prl"] for p in payouts if p["ts"] >= now - 7 * 86400),
    }


def compute_earnings(ext: dict, basis_hs: float, dev_fee: float) -> dict:
    """basis_hs = average hashrate in H/s (gross); earnings are net of dev fee."""
    basis_ths = max(0.0, _float(basis_hs)) / 1e12 * (1.0 - _float(dev_fee))
    coin = ext.get("coin") or {}
    prl_day = basis_ths * prl_per_ths_day(coin.get("block_time"), coin.get("block_reward"), coin.get("nethash"))
    usd_day = prl_day * _float(ext.get("prl_usd"))
    cad_day = usd_day * _float(ext.get("usd_cad"), 1.0)
    return {"basis_ths": basis_ths, "prl_day": prl_day, "usd_day": usd_day, "cad_day": cad_day,
            "cad_month": cad_day * 365.0 / 12.0, "cad_year": cad_day * 365.0}


# ---- refresher ---------------------------------------------------------------------------------------
class External:
    """Holds the cached external document. refresh() is safe to call from its own thread; doc() never blocks."""

    def __init__(self, get_settings, cache_path: str, log, pool_difficulty_getter=None, clock=time.time,
                 fetch=http_get_json, price_sink=None, payout_sink=None, balance_sink=None):
        self.get_settings = get_settings
        self.cache_path = cache_path
        self.log = log
        self.pool_difficulty_getter = pool_difficulty_getter or (lambda: None)
        self.clock = clock
        self.fetch = fetch
        self.price_sink = price_sink  # callable(ts, prl_usd): fed after every refresh with a fresh price (price.py)
        # Kryptex only: every fetched payout list goes straight into the payouts table (so a failed payouts.py sync
        # can't leave holes), and every unpaid balance reading is kept so payouts.py can work out what was EARNED.
        self.payout_sink = payout_sink    # callable(rows) -> int
        self.balance_sink = balance_sink  # callable(ts, balance_prl)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._wake = threading.Event()
        self._data = {
            "updated": None, "coin": None, "coin_updated": None, "btc_usd": None, "btc_updated": None,
            "usd_cad": None, "fx_updated": None, "account": copy.deepcopy(EMPTY_ACCOUNT), "errors": {},
            "markets": {}, "market_errors": {},
        }
        self._load_cache()

    # ---- persistence
    def _load_cache(self):
        try:
            if os.path.exists(self.cache_path):
                with open(self.cache_path, "r", encoding="utf-8") as f:
                    saved = json.load(f)
                if isinstance(saved, dict):
                    with self._lock:
                        for k in self._data:
                            if k in saved:
                                self._data[k] = saved[k]
        except Exception as e:
            self.log.warning("external cache unreadable: %s", e)

    def _save_cache(self):
        try:
            with self._lock:
                snap = copy.deepcopy(self._data)
            atomic_write_json(self.cache_path, snap)
        except Exception as e:
            self.log.warning("external cache write failed: %s", e)

    # ---- thread
    def start(self):
        if self._thread:
            return
        self._thread = threading.Thread(target=self._loop, name="external", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._wake.set()

    def trigger(self):
        self._wake.set()

    def _loop(self):
        while not self._stop.is_set():
            try:
                self.refresh()
            except Exception:
                self.log.exception("external refresh crashed")
            try:
                mins = int(self.get_settings()["external"]["refresh_min"])
            except Exception:
                mins = 10
            self._wake.wait(max(60, mins * 60))
            self._wake.clear()

    def _sink(self, fn, *args):
        if not fn:
            return
        try:
            fn(*args)
        except Exception as e:
            self.log.warning("external sink %s failed: %s", getattr(fn, "__name__", fn), e)

    # ---- fetching
    def refresh(self):
        s = self.get_settings()
        now = self.clock()
        errors = {}
        try:
            coins = self.fetch(WTM_URL, timeout=20)
            pearl = (coins.get("coins") or {}).get("Pearl")
            if not pearl:
                raise ValueError("coins['Pearl'] missing")
            coin = {k: pearl.get(k) for k in ("nethash", "block_time", "block_reward", "exchange_rate",
                                                 "exchange_rate24", "exchange_rate_vol", "last_block", "difficulty")}
            with self._lock:
                self._data["coin"] = coin
                self._data["coin_updated"] = now
        except Exception as e:
            errors["whattomine"] = str(e)
        markets, market_errors = {}, {}
        try:
            btc = self.fetch(BTC_URL, timeout=20)
            usd = float(btc["bitcoin"]["usd"])
            with self._lock:
                self._data["btc_usd"] = usd
                self._data["btc_updated"] = now
            cg = (btc or {}).get("pearl-2") or {}
            if _float(cg.get("usd")) > 0:
                markets["coingecko"] = {"usd": _float(cg["usd"]), "ts": now,
                                        "change_24h_pct": cg.get("usd_24h_change"), "vol_usd": cg.get("usd_24h_vol")}
        except Exception as e:
            errors["btc"] = str(e)
        try:
            k = (self.fetch(KRAKEN_URL, timeout=20) or {}).get("result") or {}
            t = next(iter(k.values()))
            last = _float(t["c"][0])
            markets["kraken"] = {"usd": last, "ts": now, "vol_usd": _float(t["v"][1]) * _float(t["p"][1])}
            if last <= 0:
                raise ValueError("no last price")
        except Exception as e:
            markets.pop("kraken", None)
            market_errors["kraken"] = str(e)
        try:
            cb = self.fetch(COINBASE_URL, timeout=20) or {}
            last, opn = _float(cb.get("last")), _float(cb.get("open"))
            if last <= 0:
                raise ValueError("no last price")
            markets["coinbase"] = {"usd": last, "ts": now, "vol_usd": _float(cb.get("volume")) * last,
                                   "change_24h_pct": (last / opn - 1) * 100 if opn > 0 else None}
        except Exception as e:
            market_errors["coinbase"] = str(e)
        with self._lock:
            kept = {k: v for k, v in (self._data.get("markets") or {}).items() if k not in markets}
            kept.update(markets)
            self._data["markets"] = kept
            self._data["market_errors"] = market_errors
        try:
            fx = self.fetch(FX_URL, timeout=20)
            cad = float(fx["rates"]["CAD"])
            with self._lock:
                self._data["usd_cad"] = cad
                self._data["fx_updated"] = now
        except Exception as e:
            errors["fx"] = str(e)
        try:
            wallet = s["wallet"]
            w = urllib.parse.quote(wallet)
            if pool_is_kryptex(s):
                bal = self.fetch(KX_BALANCE_URL.format(wallet=w), timeout=20)
                if not isinstance(bal, dict) or "total" not in bal:
                    raise ValueError("unexpected kryptex balance document")
                pst = self.fetch(KX_PAYSTATS_URL.format(wallet=w), timeout=20)
                wrk = self.fetch(KX_WORKERS_URL.format(wallet=w), timeout=20)
                pay = self.fetch(KX_PAYOUTS_URL.format(wallet=w), timeout=20)
                rows = parse_kryptex_payouts((pay or {}).get("results"))
                acct = account_from_kryptex(bal, pst, wrk, rows, now=now)
                self._sink(self.payout_sink, rows)
                self._sink(self.balance_sink, now, acct["balance_prl"])
            else:
                doc = self.fetch(HERO_URL.format(wallet=w), timeout=20)
                if not isinstance(doc, dict) or "stats" not in doc:
                    raise ValueError("unexpected stats_address document")
                acct = account_from_stats(doc, self.pool_difficulty_getter(), now=now)
                acct["source"] = "herominers"
            with self._lock:
                self._data["account"] = acct
        except Exception as e:
            errors["pool"] = str(e)
        with self._lock:
            if len(errors) < 4:
                self._data["updated"] = now
            self._data["errors"] = errors
        if errors:
            self.log.warning("external refresh partial failure: %s", errors)
        self._save_cache()
        # local price series for /api/price: only a price from this round's fresh data (a market, or WTM + BTC)
        if self.price_sink and (markets or ("whattomine" not in errors and "btc" not in errors)):
            try:
                prl_usd = self.doc(now)["prl_usd"]
                if prl_usd > 0:
                    self.price_sink(now, prl_usd)
            except Exception:
                self.log.exception("price sample failed")

    # ---- document
    def doc(self, now=None) -> dict:
        now = now if now is not None else self.clock()
        s = self.get_settings()
        with self._lock:
            d = copy.deepcopy(self._data)
        coin = d.get("coin") or {}
        btc_usd = d.get("btc_usd") or 0.0
        usd_cad = d.get("usd_cad") or float(s["external"]["usd_cad_fallback"])
        xr = _float(coin.get("exchange_rate"))
        xr24 = _float(coin.get("exchange_rate24"))
        price = market_price(d.get("markets") or {}, now, xr * btc_usd,
                             ((xr / xr24) - 1.0) * 100.0 if xr24 > 0 and xr > 0 else None)
        prl_usd = price["usd"]
        refresh_s = int(s["external"]["refresh_min"]) * 60
        updated = d.get("updated")
        stale = updated is None or (now - updated) > 3 * refresh_s or bool(d.get("errors"))
        nethash = _float(coin.get("nethash"))
        acct = d.get("account") or copy.deepcopy(EMPTY_ACCOUNT)
        return {
            "updated": updated,
            "stale": stale,
            "errors": d.get("errors") or {},
            "prl_usd": prl_usd,
            "prl_cad": prl_usd * usd_cad,
            "btc_usd": btc_usd,
            "usd_cad": usd_cad,
            "network_ths": nethash / 1e12,
            "rev_per_ths_day_usd": prl_per_ths_day(coin.get("block_time"), coin.get("block_reward"), nethash) * prl_usd,
            "prl_change_24h_pct": price["change_24h_pct"],
            "price": price,
            "coin": coin,
            "account": acct,
        }
