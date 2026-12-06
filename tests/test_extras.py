"""Tests for auto-heal (heal.py + Guardian rule 6), the payout tracker (payouts.py) and the fork watcher."""
import base64
import logging
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from forkwatch import ForkWatch, parse_fork_height  # noqa: E402
from heal import SlowdownDetector  # noqa: E402
from payouts import Payouts  # noqa: E402
from store import Store  # noqa: E402

LOG = logging.getLogger("test")
T0 = 1_800_000_000.0


def gpu(live, pci="0000:01:00", power=200, offset=350, mining=True):
    return {"pci": pci, "mining": mining, "live_hashrate": live, "power_limit_w": power, "core_offset": offset,
            "mem_lock_mhz": 0}


class HealTests(unittest.TestCase):
    def run_series(self, det, rate_fn, t_from, t_to, step=10):
        out, t = [], t_from
        while t <= t_to:
            r = det.feed(t, [gpu(rate_fn(t))], 0.07, 10)
            if r[0]:
                out.append((t, r))
            t += step
        return out

    def test_learns_then_heals_a_slow_card(self):
        det = SlowdownDetector()
        hits = self.run_series(det, lambda t: 135e12 if t < T0 + 3600 else 117e12, T0, T0 + 3600 + 900)
        self.assertEqual(len(hits), 1)
        t, (reason, pci) = hits[0]
        self.assertEqual(pci, "0000:01:00")
        self.assertIn("117.0", reason)
        self.assertIn("135.0", reason)
        self.assertGreaterEqual(t, T0 + 3600 + 500)          # slow for nearly all of the 10-minute window

    def test_no_action_before_it_knows_normal(self):
        det = SlowdownDetector()
        self.assertEqual(self.run_series(det, lambda t: 100e12, T0, T0 + 20 * 60), [])

    def test_steady_or_noisy_card_is_left_alone(self):
        det = SlowdownDetector()
        noisy = lambda t: 135e12 * (0.97 if int(t / 10) % 2 else 1.02)  # noqa: E731
        self.assertEqual(self.run_series(det, noisy, T0, T0 + 3 * 3600), [])

    def test_cooldown_and_cap(self):
        det = SlowdownDetector()
        hits = self.run_series(det, lambda t: 135e12 if t < T0 + 3600 else 110e12, T0, T0 + 3600 + 4 * 3600, step=20)
        times = [t for t, _ in hits]
        self.assertLessEqual(len(hits), 3)                   # capped at 3 per 6 h
        self.assertTrue(all(b - a >= 30 * 60 for a, b in zip(times, times[1:])))
        self.assertIn("paused", det.gave_up_note)

    def test_new_settings_relearn(self):
        det = SlowdownDetector()
        self.run_series(det, lambda t: 135e12, T0, T0 + 3600)
        # power changed to 175 W: a lower rate at a new key is not "slow"
        out, t = [], T0 + 3600
        while t < T0 + 3600 + 1800:
            r = det.feed(t, [gpu(125e12, power=175)], 0.07, 10)
            out += [r] if r[0] else []
            t += 10
        self.assertEqual(out, [])


class FakeManager:
    observe_only = False

    def __init__(self, gpus):
        self.gpus, self.events, self.restarts = gpus, [], []

    def observe(self):
        return {"desired": "mining", "state": "mining", "process_alive": True, "api_ok": True, "since": T0 - 3600,
                "manual_start_ts": 0, "pool_connected": True, "gpus": self.gpus}

    def event(self, *a):
        self.events.append(a)

    def restart(self, reason, source):
        self.restarts.append(reason)

    def set_faulted(self, r):
        pass

    def step_down_core_offset(self, *a):
        raise AssertionError("auto-heal must never step the core offset down")


class GuardianHealTests(unittest.TestCase):
    def test_guardian_restarts_a_slow_card_without_stepping_down(self):
        from guardian import Guardian
        from settings import DEFAULTS
        clock = [T0]
        cfg = {"guardian": dict(DEFAULTS["guardian"])}
        m = FakeManager([])
        g = Guardian(m, lambda: cfg, LOG, clock=lambda: clock[0])
        while clock[0] < T0 + 3600 + 900:
            live = 135e12 if clock[0] < T0 + 3600 else 117e12
            m.gpus = [dict(gpu(live), enabled=True, status="Mining", hashrate=live, power_w=200)]
            g.check()
            clock[0] += 10
        self.assertEqual(len(m.restarts), 1)
        self.assertIn("auto-heal", m.restarts[0])
        self.assertIn("normals", g.doc()["heal"])


class PayoutTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.store = Store(os.path.join(self.dir, "h.sqlite"))
        # 25 payouts, one every 8 h, 1.1 PRL each, served 10 per page like HeroMiners
        self.all = [(f"tx{i}", int(T0 - i * 8 * 3600)) for i in range(25)]
        self.calls = 0
        self.kx_pages = {}

    def tearDown(self):
        self.store.close()

    def fetch(self, url, timeout=20):
        if "kryptex" in url:
            return self.kx_pages.get(url, {"count": 0, "next": None, "results": []})
        self.calls += 1
        before = int(url.rsplit("time=", 1)[1])
        page = [p for p in self.all if p[1] < before][:10]
        flat = []
        for tx, ts in page:
            flat += [f"{tx}:110000000:5000", str(ts)]
        return flat

    def test_backfills_everything_then_only_checks_the_first_page(self):
        p = Payouts(self.store, lambda: {"wallet": "prl1test"}, LOG, fetch=self.fetch, clock=lambda: T0 + 10)
        self.assertEqual(p.sync(), 25)
        self.assertEqual(self.store.payout_stats()["count"], 25)
        self.assertAlmostEqual(self.store.payout_stats()["total_prl"], 25 * 1.1, places=6)
        self.calls = 0
        self.assertEqual(p.sync(), 0)
        self.assertEqual(self.calls, 1)
        self.all.insert(0, ("txnew", int(T0 + 5)))
        self.assertEqual(p.sync(), 1)

    def test_kryptex_payouts_are_added_alongside_herominers(self):
        from external import KX_PAYOUTS_URL
        first = KX_PAYOUTS_URL.format(wallet="prl1test")
        self.kx_pages = {
            first: {"next": "https://prl-api.kryptex.network/p2", "results": [
                {"date": str(int(T0 + 3)), "status": "FINISHED", "amount": "1.5", "received": 1.5, "fee": "0.0001", "txid": "kx1"},
                {"date": str(int(T0 + 2)), "status": "PENDING", "amount": "1.0", "txid": "kxpending"}]},
            "https://prl-api.kryptex.network/p2": {"next": None, "results": [
                {"date": str(int(T0 + 1) * 1000), "status": "FINISHED", "received": 2.0, "txid": "kx0"}]},
        }
        p = Payouts(self.store, lambda: {"wallet": "prl1test"}, LOG, fetch=self.fetch, clock=lambda: T0 + 10)
        self.assertEqual(p.sync(), 27)
        st = self.store.payout_stats()
        self.assertEqual(st["count"], 27)
        self.assertAlmostEqual(st["total_prl"], 25 * 1.1 + 3.5, places=6)
        self.assertEqual(p.last_error, "")
        self.assertEqual(p.sync(), 0)

    def test_doc_totals_and_value(self):
        p = Payouts(self.store, lambda: {"wallet": "prl1test"}, LOG, fetch=self.fetch, clock=lambda: T0 + 10)
        p.sync()
        d = p.doc(prl_cad=3.0, est_prl_day=3.3, pending_prl=0.5, now=T0 + 10)
        self.assertAlmostEqual(d["d7_prl"], 21 * 1.1, places=6)       # 7 d / 8 h = 21 payouts
        self.assertAlmostEqual(d["lifetime_prl"], 27.5, places=6)
        self.assertAlmostEqual(d["held_cad"], (27.5 + 0.5) * 3.0, places=6)
        self.assertEqual(len(d["days"]), 14)
        self.assertAlmostEqual(d["actual_vs_est"], (21 * 1.1 / 7) / 3.3, places=6)

    def test_no_wallet_does_nothing(self):
        p = Payouts(self.store, lambda: {"wallet": ""}, LOG, fetch=self.fetch)
        self.assertEqual(p.sync(), 0)
        self.assertEqual(self.calls, 0)

    def test_earned_is_payouts_plus_balance_change(self):
        # balance climbs 0.08 PRL/h; a 1.0 PRL payout at +10 h drops it; reading every hour for 24 h
        p = Payouts(self.store, lambda: {"wallet": ""}, LOG, fetch=self.fetch, clock=lambda: T0)
        start = T0 - 24 * 3600
        bal = 0.2
        for h in range(25):
            ts = start + h * 3600
            if h == 10:
                self.store.add_payouts([{"txhash": "kxpay", "ts": ts - 60, "prl": 1.0}])
                bal -= 1.0
            self.store.add_balance(ts, bal)
            bal += 0.08
        e = p.earned(86400, T0)
        self.assertAlmostEqual(e["prl"], 24 * 0.08, places=6)
        self.assertAlmostEqual(e["prl_day"], 24 * 0.08, places=6)
        d = p.doc(prl_cad=2.0, est_prl_day=2.0, pending_prl=bal, now=T0)
        self.assertAlmostEqual(d["actual_vs_est"], 24 * 0.08 / 2.0, places=6)
        self.assertEqual(d["actual_basis_h"], 24.0)
        self.assertAlmostEqual(d["earned_24h"]["cad_day"], 24 * 0.08 * 2.0, places=6)

    def test_earned_needs_six_hours_of_balance_history(self):
        p = Payouts(self.store, lambda: {"wallet": ""}, LOG, fetch=self.fetch, clock=lambda: T0)
        self.store.add_balance(T0 - 3600, 0.1)
        self.store.add_balance(T0, 0.2)
        self.assertIsNone(p.earned(86400, T0))
        self.assertIsNone(p.doc(est_prl_day=2.0, now=T0)["earned_24h"])

    def test_partial_failure_is_retried_soon(self):
        from payouts import REFRESH_S, RETRY_S

        def fetch(url, timeout=20):
            if "kryptex" in url:
                raise OSError("refused")
            return self.fetch(url, timeout)
        p = Payouts(self.store, lambda: {"wallet": "prl1test"}, LOG, fetch=fetch, clock=lambda: T0 + 10)
        waits = []
        p._stop.wait = lambda s: (waits.append(s), p._stop.set())
        p._loop()
        self.assertIn("kryptex", p.last_error)
        self.assertEqual(waits, [RETRY_S])
        self.assertLess(RETRY_S, REFRESH_S)


PARAMS = """package chaincfg
var MainNetParams = Params{
	Name:                 "mainnet",
	MoEForkHeight:        71935,%s
}

var RegressionNetParams = Params{
	MoEForkHeight: 1,
	Fp8ForkHeight: 1,
}
"""


class ForkTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.events = []
        self.pr = {"state": "open", "merged": False, "updated_at": "2026-10-05T15:59:55Z", "title": "feat(fp8)"}
        self.mainnet_extra = ""

    def fetch(self, url, timeout=20):
        if url.endswith("/pulls/311"):
            return dict(self.pr)
        if "params.go" in url:
            return {"content": base64.b64encode((PARAMS % self.mainnet_extra).encode()).decode()}
        return {"tag_name": "v1.5.3", "published_at": "2026-10-21T12:45:17Z", "body": "security fixes"}

    def watch(self):
        return ForkWatch(os.path.join(self.dir, "fork.json"), LOG, lambda *a: self.events.append(a),
                         fetch=self.fetch, clock=lambda: T0)

    def test_regtest_height_is_not_mainnet(self):
        self.assertIsNone(parse_fork_height(PARAMS % ""))
        self.assertEqual(parse_fork_height(PARAMS % "\n\tFp8ForkHeight:        140000,"), 140000)

    def test_quiet_then_merged_then_scheduled_alerts_once_each(self):
        fw = self.watch()
        self.assertEqual(fw.check()["status"], "quiet")
        self.assertEqual(fw.check()["status"], "quiet")
        self.pr.update(state="closed", merged=True, merged_at="2026-10-30T10:00:00Z")
        self.assertEqual(fw.check()["status"], "merged")
        self.mainnet_extra = "\n\tFp8ForkHeight:        140000,"
        self.assertEqual(fw.check()["status"], "scheduled")
        warns = [e for e in self.events if e[0] == "warn"]
        self.assertEqual(len(warns), 2)
        self.assertIn("MERGED", warns[0][2])
        self.assertIn("140000", warns[1][2])
        d = fw.doc(chain_height=139000, block_time_s=180)
        self.assertEqual(d["blocks_left"], 1000)
        self.assertAlmostEqual(d["eta_ts"], T0 + 180000)

    def test_state_survives_a_restart_without_realerting(self):
        self.pr.update(state="closed", merged=True)
        self.watch().check()
        n = len(self.events)
        fw2 = self.watch()
        self.assertEqual(fw2.doc()["status"], "merged")
        fw2.check()
        self.assertEqual(len(self.events), n)


class DifficultyTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.store = Store(os.path.join(self.dir, "h.sqlite"))
        self.now = [T0]
        self.cur = 3.0e12

    def tearDown(self):
        self.store.close()

    def fetch(self, url, timeout=20):
        now = self.now[0]
        grid = int(now // 720) * 720                              # HeroMiners points sit on a fixed 12-min grid
        intraday = [[grid - 86400 + i * 720, 2.9e12 + i * 1e9, 4] for i in range(120)]
        daily = [2.95e12 - i * 3e10 for i in range(30)]          # newest first, falling 1 % a day going back
        return {"network": {"difficulty": self.cur, "height": 133052, "networkHashps": 9.3e19, "difficultyTarget": 151.1},
                "charts": {"difficulty": intraday, "difficulty_daily": daily}}

    def service(self):
        from difficulty import Difficulty
        return Difficulty(self.store, os.path.join(self.dir, "d.json"), LOG, fetch=self.fetch, clock=lambda: self.now[0])

    def test_parse_skips_todays_daily_average(self):
        from difficulty import parse_stats
        p = parse_stats(self.fetch(""), T0)
        self.assertEqual(p["current"], 3.0e12)
        self.assertEqual(len(p["intraday"]), 120)
        self.assertEqual(len(p["daily"]), 29)
        self.assertEqual(p["daily"][-1][0], int(T0 - 1.5 * 86400))

    def test_first_check_backfills_30_days_then_only_adds_new_readings(self):
        d = self.service()
        d.check()
        n = len(self.store.difficulty())
        self.assertEqual(n, 29 + 120 + 1)
        self.now[0] += 1800
        d.check()                                      # daily averages are older than what is stored: not re-added
        self.assertLess(len(self.store.difficulty()) - n, 12)
        doc = d.doc()
        self.assertEqual(doc["current"], 3.0e12)
        self.assertAlmostEqual(doc["change_pct"]["30d"], (3.0e12 / (2.95e12 - 29 * 3e10) - 1) * 100, places=6)
        self.assertIsNotNone(doc["change_pct"]["1d"])
        self.assertIsNotNone(doc["change_pct"]["7d"])
        s = d.series(1)
        self.assertGreater(len(s["points"]), 100)
        self.assertGreater(s["change_pct"], 0)
        self.assertEqual(len(d.series(0)["points"]), len(self.store.difficulty()))

    def test_failed_fetch_keeps_the_last_good_state(self):
        d = self.service()
        d.check()
        def boom(url, timeout=20):
            raise OSError("offline")
        d.fetch = boom
        with self.assertRaises(OSError):
            d.check()
        self.assertEqual(d.doc()["current"], 3.0e12)
        self.assertEqual(self.service().state["current"], 3.0e12)   # survives a restart via the cache file


if __name__ == "__main__":
    unittest.main()
