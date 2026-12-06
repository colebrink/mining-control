"""Pearl price chart: store.price_samples, price.py (parsing, downsampling, caching, persistence, local fallback),
the External -> price_sink hook and GET /api/price on the real handler."""
import http.client
import json
import logging
import os
import shutil
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from external import External  # noqa: E402
from price import (CACHE_TTL_S, CHART_URL, COIN_ID, FAIL_BACKOFF_S, FETCH_TIMEOUT_S, MAX_POINTS,  # noqa: E402
                   STALE_CACHE_OK_S, PriceService, change_pct, downsample, parse_market_chart)
from settings import Paths  # noqa: E402
from store import PRICE_RETENTION_DAYS, Store  # noqa: E402

NOW = 1_800_000_000


def market_chart(n, start=NOW - 86400, step=300, base=1.0):
    """A CoinGecko-shaped payload: n points, ms timestamps, price base -> base + 0.5."""
    return {"prices": [[(start + i * step) * 1000, base + 0.5 * i / max(1, n - 1)] for i in range(n)],
            "market_caps": [], "total_volumes": []}


class FakeFetch:
    def __init__(self, doc=None, error=None):
        self.doc = doc
        self.error = error
        self.calls = []

    def __call__(self, url, timeout=None):
        self.calls.append((url, timeout))
        if self.error:
            raise self.error
        return json.loads(json.dumps(self.doc))


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="mc-price-")
        self.now = float(NOW)
        self.store = Store(os.path.join(self.dir, "h.sqlite"), clock=lambda: self.now)
        self.log = logging.getLogger("price-test")
        self.log.addHandler(logging.NullHandler())
        self.cache = os.path.join(self.dir, "price-cache.json")

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def service(self, fetch):
        return PriceService(self.store, self.cache, self.log, clock=lambda: self.now, fetch=fetch)


class StorePriceTests(Base):
    def test_sample_gap_and_window(self):
        self.assertTrue(self.store.add_price_sample(1.1, ts=NOW))
        self.assertFalse(self.store.add_price_sample(1.2, ts=NOW + 300), "second sample inside the 10 min gap")
        self.assertTrue(self.store.add_price_sample(1.3, ts=NOW + 600))
        self.assertFalse(self.store.add_price_sample(0, ts=NOW + 1200))
        self.assertFalse(self.store.add_price_sample("x", ts=NOW + 1200))
        self.assertFalse(self.store.add_price_sample(float("nan"), ts=NOW + 1200))
        self.now = NOW + 700
        self.assertEqual(self.store.price_samples(3600), [[NOW, 1.1], [NOW + 600, 1.3]])
        self.assertEqual(self.store.price_samples(100), [[NOW + 600, 1.3]])

    def test_prune_keeps_120_days(self):
        old = NOW - (PRICE_RETENTION_DAYS + 1) * 86400
        self.assertTrue(self.store.add_price_sample(0.9, ts=old))
        self.assertTrue(self.store.add_price_sample(1.0, ts=NOW - 50 * 86400))
        self.assertTrue(self.store.add_price_sample(1.1, ts=NOW))
        n = self.store.prune(30, force=True)  # 30-day history retention must not touch the 50-day-old price
        self.assertEqual(n, 1)
        self.assertEqual([p[1] for p in self.store.price_samples(400 * 86400)], [1.0, 1.1])


class PureTests(unittest.TestCase):
    def test_parse_market_chart(self):
        pts = parse_market_chart({"prices": [[2000, "1.5"], [1000, 1.0], ["x", 1], [3000, -1], [4000, None], [5000]]})
        self.assertEqual(pts, [[1, 1.0], [2, 1.5]])
        with self.assertRaises(ValueError):
            parse_market_chart({"error": "rate limited"})
        with self.assertRaises(ValueError):
            parse_market_chart([])

    def test_downsample(self):
        pts = [[i, float(i)] for i in range(1000)]
        out = downsample(pts, 400)
        self.assertLessEqual(len(out), 400)
        self.assertEqual(out[0], [0, 0.0])
        self.assertEqual(out[-1], [999, 999.0], "the newest point must survive")
        self.assertEqual([p[0] for p in out], sorted(p[0] for p in out))
        self.assertEqual(downsample(pts[:400], 400), pts[:400])
        self.assertEqual(downsample([], 400), [])
        # n = 800 / k = 2 keeps exactly 400 points; the last one is swapped in, never appended past the limit
        out = downsample([[i, 0.0] for i in range(800)], 400)
        self.assertEqual(len(out), 400)
        self.assertEqual(out[-1][0], 799)
        self.assertEqual(MAX_POINTS, 400)

    def test_change_pct(self):
        self.assertAlmostEqual(change_pct([[1, 1.0], [2, 1.2], [3, 1.1]]), 10.0)
        self.assertIsNone(change_pct([[1, 1.0]]))
        self.assertIsNone(change_pct([[1, 0.0], [2, 1.0]]))
        self.assertIsNone(change_pct([]))


class PriceServiceTests(Base):
    def test_doc_shape_from_coingecko(self):
        fetch = FakeFetch(market_chart(1000))
        svc = self.service(fetch)
        d = svc.doc(1, {"prl_usd": 1.41, "usd_cad": 1.39})
        self.assertEqual(fetch.calls, [(CHART_URL.format(coin=COIN_ID, days=1), FETCH_TIMEOUT_S)])
        self.assertEqual(COIN_ID, "pearl-2")
        self.assertEqual(FETCH_TIMEOUT_S, 10.0)
        for k in ("coin", "currency", "days", "points", "usd_cad", "current_usd", "change_pct", "source", "updated"):
            self.assertIn(k, d)
        self.assertEqual((d["coin"], d["currency"], d["days"], d["source"]), ("pearl", "usd", 1, "coingecko"))
        self.assertLessEqual(len(d["points"]), 400)
        self.assertGreater(len(d["points"]), 200)
        self.assertEqual(d["points"][0], [NOW - 86400, 1.0])
        self.assertEqual(d["points"][-1][0], NOW - 86400 + 999 * 300, "ms -> s and the newest point kept")
        self.assertAlmostEqual(d["points"][-1][1], 1.5)
        self.assertAlmostEqual(d["change_pct"], 50.0)
        self.assertEqual(d["current_usd"], 1.41)
        self.assertEqual(d["usd_cad"], 1.39)
        self.assertEqual(d["updated"], NOW)
        json.dumps(d)  # serialisable

    def test_current_falls_back_to_last_point(self):
        svc = self.service(FakeFetch(market_chart(10)))
        d = svc.doc(7, {})
        self.assertAlmostEqual(d["current_usd"], 1.5)
        self.assertEqual(d["usd_cad"], 1.0)

    def test_cache_ttl_and_per_range(self):
        fetch = FakeFetch(market_chart(50))
        svc = self.service(fetch)
        svc.doc(1, {})
        svc.doc(1, {})
        self.now += CACHE_TTL_S - 1
        svc.doc(1, {})
        self.assertEqual(len(fetch.calls), 1, "one fetch per 10 minutes")
        svc.doc(7, {})
        self.assertEqual(len(fetch.calls), 2, "each days-range has its own cache")
        self.assertTrue(fetch.calls[1][0].endswith("days=7"))
        self.now += 2
        d = svc.doc(1, {})
        self.assertEqual(len(fetch.calls), 3, "refetched after the TTL")
        self.assertEqual(d["updated"], self.now)
        with self.assertRaises(ValueError):
            svc.doc(2, {})

    def test_persisted_cache_survives_restart(self):
        fetch = FakeFetch(market_chart(30))
        self.service(fetch).doc(30, {})
        self.assertTrue(os.path.exists(self.cache))
        with open(self.cache, encoding="utf-8") as f:
            saved = json.load(f)
        self.assertIn("30", saved)
        fetch2 = FakeFetch(error=RuntimeError("should not be called"))
        svc2 = self.service(fetch2)
        self.now += 60
        d = svc2.doc(30, {"prl_usd": 1.0})
        self.assertEqual(fetch2.calls, [])
        self.assertEqual(d["source"], "coingecko")
        self.assertEqual(d["updated"], NOW)
        self.assertEqual(len(d["points"]), 30)

    def test_corrupt_cache_is_ignored(self):
        with open(self.cache, "w", encoding="utf-8") as f:
            f.write("{not json")
        svc = self.service(FakeFetch(market_chart(5)))
        self.assertEqual(svc.doc(1, {})["source"], "coingecko")

    def test_fallback_to_local_samples(self):
        for i in range(5):
            self.store.add_price_sample(1.0 + 0.1 * i, ts=NOW - 3600 + i * 600)
        fetch = FakeFetch(error=OSError("429 Too Many Requests"))
        svc = self.service(fetch)
        d = svc.doc(1, {"prl_usd": 1.5, "usd_cad": 1.4})
        self.assertEqual(d["source"], "local")
        self.assertEqual(len(d["points"]), 5)
        self.assertEqual(d["points"][0], [NOW - 3600, 1.0])
        self.assertEqual(d["updated"], NOW - 3600 + 4 * 600)
        self.assertAlmostEqual(d["change_pct"], 40.0)
        self.assertEqual(d["current_usd"], 1.5)
        # the failure backs off: the next call inside FAIL_BACKOFF_S does not hit CoinGecko again
        svc.doc(1, {})
        self.assertEqual(len(fetch.calls), 1)
        self.now += FAIL_BACKOFF_S + 1
        svc.doc(1, {})
        self.assertEqual(len(fetch.calls), 2)

    def test_fallback_without_any_data(self):
        svc = self.service(FakeFetch(error=OSError("down")))
        d = svc.doc(90, {"prl_usd": 1.2})
        self.assertEqual(d["source"], "local")
        self.assertEqual(d["points"], [])
        self.assertIsNone(d["updated"])
        self.assertIsNone(d["change_pct"])
        self.assertEqual(d["current_usd"], 1.2)

    def test_recent_cache_beats_local_when_fetch_fails(self):
        fetch = FakeFetch(market_chart(20))
        svc = self.service(fetch)
        svc.doc(7, {})
        self.store.add_price_sample(2.0, ts=NOW)
        fetch.error = OSError("down")
        self.now += CACHE_TTL_S + 5
        d = svc.doc(7, {})
        self.assertEqual(d["source"], "coingecko", "a series a few minutes old is better than one local sample")
        self.assertEqual(d["updated"], NOW)
        self.now = NOW + STALE_CACHE_OK_S + 5 + FAIL_BACKOFF_S
        d = svc.doc(7, {})
        self.assertEqual(d["source"], "local", "hours later the local samples win")
        self.assertEqual(d["points"], [[NOW, 2.0]])

    def test_empty_series_counts_as_failure(self):
        svc = self.service(FakeFetch({"prices": []}))
        self.store.add_price_sample(1.0, ts=NOW)
        self.assertEqual(svc.doc(1, {})["source"], "local")

    def test_record_sample(self):
        svc = self.service(FakeFetch(market_chart(3)))
        self.assertTrue(svc.record_sample(NOW, 1.25))
        self.assertFalse(svc.record_sample(NOW + 1, 1.26))
        self.assertEqual(self.store.price_samples(10, now=NOW), [[NOW, 1.25]])


class ExternalSinkTests(Base):
    def _external(self, fetch):
        settings = {"wallet": "w", "external": {"refresh_min": 10, "usd_cad_fallback": 1.41, "dev_fee": 0.01}}
        self.sink_calls = []
        return External(lambda: settings, os.path.join(self.dir, "ext.json"), self.log, clock=lambda: self.now,
                        fetch=fetch, price_sink=lambda ts, usd: self.sink_calls.append((ts, usd)))

    def test_sink_fed_with_fresh_price(self):
        def fetch(url, timeout=20):
            if "whattomine" in url:
                return {"coins": {"Pearl": {"nethash": 5e19, "block_time": "151", "block_reward": 2300,
                                            "exchange_rate": 2e-05, "exchange_rate24": 1.5e-05}}}
            if "coingecko" in url:
                return {"bitcoin": {"usd": 80000}}
            if "frankfurter" in url:
                return {"rates": {"CAD": 1.4}}
            raise OSError("herominers down")
        ext = self._external(fetch)
        ext.refresh()
        self.assertEqual(len(self.sink_calls), 1)
        self.assertEqual(self.sink_calls[0][0], self.now)
        self.assertAlmostEqual(self.sink_calls[0][1], 2e-05 * 80000)

    def test_kryptex_refresh_feeds_payouts_and_balance(self):
        settings = {"wallet": "w", "pool": {"url": "stratum+tcp://prl-us.kryptex.network:7048"},
                    "external": {"refresh_min": 10, "usd_cad_fallback": 1.41, "dev_fee": 0.05}}
        pays, bals = [], []

        def fetch(url, timeout=20):
            if "/balance/" in url:
                return {"total": 0.75, "confirmed": 0.5, "unconfirmed": 0.25, "threshold": 1.0}
            if url.endswith("/stats"):
                return {"paid": 2.0}
            if "/workers/" in url:
                return {"results": []}
            if "/payouts/" in url:
                return {"next": None, "results": [{"date": "1000", "status": "FINISHED", "received": 1.0, "txid": "t1"}]}
            raise OSError("down")
        ext = External(lambda: settings, os.path.join(self.dir, "ext.json"), self.log, clock=lambda: self.now,
                       fetch=fetch, payout_sink=pays.append, balance_sink=lambda ts, b: bals.append((ts, b)))
        ext.refresh()
        self.assertEqual([r["txhash"] for r in pays[0]], ["t1"])
        self.assertEqual(bals, [(self.now, 0.75)])

    def test_sink_skipped_when_price_is_stale(self):
        def fetch(url, timeout=20):
            if "frankfurter" in url:
                return {"rates": {"CAD": 1.4}}
            raise OSError("down")
        ext = self._external(fetch)
        ext.refresh()
        self.assertEqual(self.sink_calls, [], "no fresh WTM/BTC data this round -> no sample")


class PriceEndpointTests(unittest.TestCase):
    """GET /api/price on the real handler (App threads never started; CoinGecko replaced by a fake)."""

    @classmethod
    def setUpClass(cls):
        import server
        cls.dir = tempfile.mkdtemp(prefix="mc-price-http-")
        cls.paths = Paths(cls.dir)
        cls.paths.ensure()
        log = logging.getLogger("price-http-test")
        log.addHandler(logging.NullHandler())
        cls.app = server.App(0, cls.paths, log, no_autostart=True)
        cls.fetch = FakeFetch(market_chart(600))
        cls.app.price.fetch = cls.fetch
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(cls.app))
        cls.httpd.daemon_threads = True
        cls.port = cls.httpd.server_address[1]
        cls.app.port = cls.port
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.app.store.close()
        shutil.rmtree(cls.dir, ignore_errors=True)

    def get(self, path):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            c.request("GET", path, headers={"Accept": "application/json"})
            r = c.getresponse()
            return r.status, json.loads(r.read().decode("utf-8"))
        finally:
            c.close()

    def test_price_endpoint(self):
        st, doc = self.get("/api/price?days=7")
        self.assertEqual(st, 200)
        self.assertEqual(doc["days"], 7)
        self.assertEqual(doc["source"], "coingecko")
        self.assertLessEqual(len(doc["points"]), 400)
        self.assertTrue(self.fetch.calls[0][0].endswith("days=7"))
        self.assertEqual(self.fetch.calls[0][1], 10.0)
        st, doc = self.get("/api/price")
        self.assertEqual(st, 200)
        self.assertEqual(doc["days"], 1)
        self.assertTrue(os.path.exists(self.paths.price_cache))
        for bad in ("2", "x", "-1", "365"):
            st, doc = self.get(f"/api/price?days={bad}")
            self.assertEqual(st, 400, bad)
            self.assertFalse(doc["ok"])
        # /api/state must not have grown a dependency on the price fetch
        st, doc = self.get("/api/state")
        self.assertEqual(st, 200)
        self.assertNotIn("price", doc)


if __name__ == "__main__":
    unittest.main()
