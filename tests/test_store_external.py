import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from external import (FALLBACK_HASH_FACTOR, account_from_stats, compute_earnings, hash_factor, parse_payments,  # noqa: E402
                      revenue_per_ths_day_usd)
from store import Store  # noqa: E402

SAMPLES = os.path.join(os.path.dirname(HERE), "samples")


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="mc-store-")
        self.now = 1_800_000_000.0
        self.store = Store(os.path.join(self.dir, "h.sqlite"), clock=lambda: self.now)

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_events(self):
        self.store.add_event("info", "system", "one")
        self.now += 1
        self.store.add_event("warn", "guardian", "two", {"pci": "x"})
        ev = self.store.events(10)
        self.assertEqual([e["message"] for e in ev], ["two", "one"])
        self.assertEqual(ev[0]["data"], {"pci": "x"})
        self.assertEqual(len(self.store.events(1)), 1)

    def test_history_buckets(self):
        base = int(self.now) - 600
        for i in range(60):  # 10 s samples over 10 minutes
            ts = base + i * 10
            self.store.sample([{"pci": "0000:01:00", "hashrate": 100.0 + i, "temp_c": 60, "mem_temp_c": None,
                                "power_w": 200, "fan_pct": 75, "core_mhz": 2900, "core_offset": 350,
                                "power_limit_w": 200}], 100.0 + i, 300.0, True, ts=ts)
        h = self.store.history("1h")
        self.assertEqual(h["step_s"], 10)
        self.assertEqual(len(h["t"]), 360)
        self.assertEqual(len(h["total_hashrate"]), 360)
        self.assertEqual(h["t"][-1], (int(self.now) // 10) * 10)
        self.assertIsNone(h["total_hashrate"][0])  # gap -> null
        filled = [v for v in h["total_hashrate"] if v is not None]
        self.assertEqual(len(filled), 60)
        self.assertEqual(filled[0], 100.0)
        g = h["gpus"]["0000:01:00"]
        self.assertEqual(len(g["hashrate"]), 360)
        self.assertEqual([v for v in g["temp_c"] if v is not None][:1], [60.0])
        self.assertTrue(all(v is None for v in g["mem_temp_c"]))
        h6 = self.store.history("6h")
        self.assertEqual(h6["step_s"], 60)
        self.assertEqual(len(h6["t"]), 360)
        vals = [v for v in h6["total_hashrate"] if v is not None]
        self.assertEqual(len(vals), 10)  # 10 minutes -> 10 one-minute buckets, each the AVG of 6 samples
        self.assertAlmostEqual(vals[0], sum(100.0 + i for i in range(6)) / 6)
        self.assertEqual(len(self.store.history("24h")["t"]), 288)
        self.assertEqual(len(self.store.history("7d")["t"]), 336)
        with self.assertRaises(ValueError):
            self.store.history("2h")
        self.assertAlmostEqual(self.store.avg_rig_hashrate(600), sum(100.0 + i for i in range(60)) / 60)

    def test_prune(self):
        self.store.sample([], 1, 1, True, ts=int(self.now) - 40 * 86400)
        self.store.sample([], 1, 1, True, ts=int(self.now))
        self.store.add_event("info", "x", "old", ts=self.now - 40 * 86400)
        n = self.store.prune(30, force=True)
        self.assertEqual(n, 2)
        self.assertEqual(len(self.store.events()), 0)


class ExternalParseTests(unittest.TestCase):
    def test_parse_payments(self):
        p = parse_payments(["aa:150000000:50000", "1790000000", "bb:120000000:65202:0", 1789990000, "junk"])
        self.assertEqual(len(p), 2)
        self.assertEqual(p[0], {"ts": 1790000000, "prl": 1.5, "txhash": "aa", "fee_prl": 0.00050000})
        self.assertEqual(p[1]["ts"], 1789990000)
        self.assertEqual(parse_payments(None), [])

    def test_hash_factor(self):
        self.assertAlmostEqual(hash_factor(9007336695791648.0, 2097152), 9007336695791648.0 / 2097152)
        self.assertEqual(hash_factor(None, 2097152), FALLBACK_HASH_FACTOR)
        self.assertEqual(hash_factor(0, 0), FALLBACK_HASH_FACTOR)

    @unittest.skipUnless(os.path.exists(os.path.join(SAMPLES, "herominers-stats_address.json")), "sample missing")
    def test_account_from_sample(self):
        with open(os.path.join(SAMPLES, "herominers-stats_address.json"), encoding="utf-8") as f:
            doc = json.load(f)
        acct = account_from_stats(doc, pool_difficulty=9007336695791648.0, now=1790397500)
        self.assertAlmostEqual(acct["balance_prl"], 0.84759836)
        self.assertAlmostEqual(acct["paid_prl"], 42.42496536)
        self.assertEqual(acct["shares_good"], 15471)
        self.assertEqual(acct["shares_stale"], 118)
        self.assertEqual(acct["shares_invalid"], 5)
        self.assertEqual(acct["last_share"], 1790397312)
        self.assertEqual(len(acct["payments"]), 10)
        self.assertEqual(acct["payments"][0], {"ts": 1790381142, "prl": 1.19917455})
        self.assertAlmostEqual(acct["paid_24h_prl"], 4.11158519)
        self.assertAlmostEqual(acct["paid_7d_prl"], 17.79580568)
        # 37225 units x (9.007e15 / 2097152) ~= 1.6e14 H/s = ~160 TH/s
        self.assertAlmostEqual(acct["hashrate_1h_ths"], 37225 * (9007336695791648.0 / 2097152) / 1e12, places=3)
        self.assertGreater(acct["hashrate_24h_ths"], 100)
        self.assertLess(acct["hashrate_24h_ths"], 300)

    def test_revenue_and_earnings(self):
        rev = revenue_per_ths_day_usd("152.0", 2307.2997358813113, 53546563295007269736, 1.2512257543729446e-05, 100000)
        # (86400/152) * 2307.3 * (1e12/5.3547e19) * 1.2512e-5 * 1e5
        self.assertAlmostEqual(rev, (86400 / 152.0) * 2307.2997358813113 * (1e12 / 53546563295007269736)
                               * 1.2512257543729446e-05 * 100000)
        ext = {"coin": {"block_time": "152.0", "block_reward": 2307.3, "nethash": 5.3546563295e19},
               "prl_usd": 1.25, "usd_cad": 1.4}
        e = compute_earnings(ext, 168e12, 0.01)
        self.assertAlmostEqual(e["basis_ths"], 168 * 0.99)
        self.assertAlmostEqual(e["prl_day"], e["basis_ths"] * (86400 / 152.0) * 2307.3 * (1e12 / 5.3546563295e19))
        self.assertAlmostEqual(e["usd_day"], e["prl_day"] * 1.25)
        self.assertAlmostEqual(e["cad_day"], e["usd_day"] * 1.4)
        self.assertAlmostEqual(e["cad_year"], e["cad_day"] * 365)
        self.assertEqual(compute_earnings({}, 0, 0.01)["prl_day"], 0.0)


if __name__ == "__main__":
    unittest.main()


class KryptexAccountTests(unittest.TestCase):
    def test_market_price_median_and_fallback(self):
        from external import MARKET_FRESH_S, market_price
        now = 1_800_000_000.0
        m = {"kraken": {"usd": 1.80, "ts": now}, "coinbase": {"usd": 1.805, "ts": now, "change_24h_pct": -10.0},
             "coingecko": {"usd": 1.79, "ts": now, "change_24h_pct": -7.2}}
        p = market_price(m, now, 1.70, -3.0)
        self.assertAlmostEqual(p["usd"], 1.80)
        self.assertEqual(p["change_24h_pct"], -7.2)                       # CoinGecko's aggregate first
        self.assertAlmostEqual(p["spread_pct"], (1.805 / 1.79 - 1) * 100)
        self.assertIn("kraken", p["source"])
        m["coingecko"]["ts"] = now - MARKET_FRESH_S - 1                     # stale quotes are ignored
        p = market_price(m, now, 1.70)
        self.assertAlmostEqual(p["usd"], (1.80 + 1.805) / 2)
        self.assertEqual(p["change_24h_pct"], -10.0)
        p = market_price({}, now, 1.70, -3.0)
        self.assertEqual((p["usd"], p["source"], p["change_24h_pct"]), (1.70, "whattomine", -3.0))

    def test_refresh_uses_exchange_prices(self):
        import logging
        from external import External
        s = {"wallet": "w", "pool": {"url": "x"}, "external": {"refresh_min": 10, "usd_cad_fallback": 1.4, "dev_fee": 0.05}}

        def fetch(url, timeout=20):
            if "whattomine" in url:
                return {"coins": {"Pearl": {"nethash": 9.5e19, "block_time": "190", "block_reward": 2152,
                                            "exchange_rate": 3.0e-05, "exchange_rate24": 3.1e-05}}}
            if "coingecko" in url:
                return {"bitcoin": {"usd": 58000}, "pearl-2": {"usd": 1.79, "usd_24h_change": -7.0, "usd_24h_vol": 4e7}}
            if "kraken" in url:
                return {"error": [], "result": {"PEARLUSD": {"c": ["1.80", "1"], "v": ["1", "1000"], "p": ["1.8", "1.8"], "o": "1.9"}}}
            if "coinbase" in url:
                return {"last": "1.805", "open": "2.0", "volume": "1000"}
            if "frankfurter" in url:
                return {"rates": {"CAD": 1.43}}
            raise OSError("pool down")
        log = logging.getLogger("x")
        tmp, now = tempfile.mkdtemp(prefix="mc-ext-"), 1_800_000_000.0
        self.addCleanup(shutil.rmtree, tmp, True)
        ext = External(lambda: s, os.path.join(tmp, "ext.json"), log, clock=lambda: now, fetch=fetch)
        ext.refresh()
        d = ext.doc(now)
        self.assertAlmostEqual(d["prl_usd"], 1.80)
        self.assertAlmostEqual(d["prl_cad"], 1.80 * 1.43)
        self.assertEqual(d["prl_change_24h_pct"], -7.0)
        self.assertEqual(set(d["price"]["sources"]), {"kraken", "coinbase", "coingecko"})

    def test_account_from_kryptex(self):
        from external import account_from_kryptex, parse_kryptex_payouts
        pays = parse_kryptex_payouts([{"date": "1000", "status": "FINISHED", "received": 1.25, "txid": "a"},
                                      {"date": "900", "status": "FAILED", "received": 9, "txid": "b"}])
        a = account_from_kryptex({"total": 0.4, "confirmed": 0.1, "unconfirmed": 0.3, "threshold": 1.0},
                                 {"paid": 1.25, "unpaid": 0.4},
                                 {"results": [{"status": "online", "valid": 11, "stale": 1, "invalid": 0,
                                               "last_share": 1795028211475, "avg_hashrate_30m": "185000000000000",
                                               "avg_hashrate_3h": "0", "avg_hashrate_24h": "0"}]},
                                 pays, now=1000 + 60)
        self.assertAlmostEqual(a["balance_prl"], 0.4)
        self.assertAlmostEqual(a["paid_prl"], 1.25)
        self.assertEqual(a["shares_good"], 11)
        self.assertEqual(a["last_share"], 1795028211)
        self.assertAlmostEqual(a["hashrate_1h_ths"], 185.0)
        self.assertEqual(len(a["payments"]), 1)
        self.assertAlmostEqual(a["paid_24h_prl"], 1.25)
