import copy
import logging
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from alerts import Alerts, HOUR_S, POOL_EVERY_S  # noqa: E402
from settings import DEFAULTS  # noqa: E402
from store import Store  # noqa: E402

LOG = logging.getLogger("alerts-test")
LOG.addHandler(logging.NullHandler())
T0 = 1_800_000_000.0
P5070, P3060 = "0000:01:00", "0000:10:00"


def gpu(pci, live, pl=200, off=350, enabled=True):
    return {"pci": pci, "enabled": enabled, "mining": live > 0, "hashrate": live, "live_hashrate": live,
            "power_limit_w": pl, "core_offset": off}


class AlertTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="mc-alerts-")
        self.now = T0
        self.store = Store(os.path.join(self.dir, "h.sqlite"), clock=lambda: self.now)
        self.s = copy.deepcopy(DEFAULTS)
        self.obs = {"desired": "running", "state": "mining", "gpus": [gpu(P5070, 130e12), gpu(P3060, 50e12, 100)]}
        self.ext = {"stale": False, "account": {}}
        self.screen = {"active": True}
        self.texts, self.events = [], []
        self.boot = 0.0
        self.a = self.make()

    def make(self):
        return Alerts(lambda: self.obs, lambda: self.s, self.store, lambda: self.ext, lambda: self.screen,
                      os.path.join(self.dir, "alerts.json"), LOG,
                      lambda lvl, src, msg: self.events.append((lvl, msg)), send=self.texts.append,
                      clock=lambda: self.now, boot_ts=lambda now: self.boot)

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def run_for(self, seconds, step=60):
        end = self.now + seconds
        while self.now < end:
            self.now += step
            self.a.tick()

    def test_rig_down_texts_once_then_when_back(self):
        self.obs["state"] = "faulted"
        self.run_for(14 * 60)
        self.assertEqual(self.texts, [])
        self.run_for(3 * 60)
        self.assertEqual(len(self.texts), 1)
        self.assertIn("hasn't mined", self.texts[0])
        self.run_for(30 * 60)
        self.assertEqual(len(self.texts), 1, "no repeat while still down")
        self.obs["state"] = "mining"
        self.run_for(60)
        self.assertEqual(len(self.texts), 2)
        self.assertIn("back after", self.texts[1])

    def test_no_alert_when_i_stopped_it_or_ai_mode(self):
        self.obs.update(state="stopped", desired="stopped")
        self.run_for(60 * 60)
        self.obs["desired"] = "running"
        self.s["ai"]["active"] = True
        self.run_for(60 * 60)
        self.assertEqual(self.texts, [])

    def test_dead_card_while_rig_mines(self):
        self.obs["gpus"][0] = gpu(P5070, 0)
        self.run_for(16 * 60)
        self.assertEqual(len(self.texts), 1)
        self.assertIn("RTX 5070", self.texts[0])
        self.obs["gpus"][0] = gpu(P5070, 130e12)
        self.run_for(60)
        self.assertIn("hashing again", self.texts[-1])

    def test_disabled_card_is_not_dead(self):
        self.obs["gpus"][0] = gpu(P5070, 0, enabled=False)
        self.run_for(60 * 60)
        self.assertEqual(self.texts, [])

    def test_daily_cap_and_texts_off(self):
        self.s["alerts"]["max_texts_per_day"] = 1
        self.assertTrue(self.a.notify("x", "one"))
        self.assertFalse(self.a.notify("y", "two"))
        self.assertEqual(len(self.texts), 1)
        self.now += 86400 + 1
        self.s["alerts"]["texts"] = False
        self.assertFalse(self.a.notify("z", "three"))
        self.assertEqual(len(self.texts), 1)
        self.assertTrue(any("three" in m for _, m in self.events), "still logged as an event")

    def test_reboot_texted_once_when_mining(self):
        self.boot = T0 - 600
        self.obs["state"] = "starting"
        self.a.tick()
        self.assertEqual(self.texts, [])
        self.obs["state"] = "mining"
        self.run_for(5 * 60)
        self.assertEqual(len(self.texts), 1)
        self.assertIn("restarted", self.texts[0])
        self.a = self.make()                       # server restart: state persisted, no repeat
        self.run_for(5 * 60)
        self.assertEqual(len(self.texts), 1)

    def fill_samples(self, hours, hashrate):
        t = self.now - hours * HOUR_S
        while t <= self.now:
            self.store.sample([], hashrate, 300, True, ts=t)
            t += 10

    def test_pool_far_below_rig_texts_after_three_checks(self):
        self.fill_samples(4, 190e12)
        self.ext["account"] = {"source": "kryptex", "hashrate_6h_ths": 140.0}
        for _ in range(2):
            self.a._last_pool = 0
            self.a.tick()
        self.assertEqual(self.texts, [])
        self.a._last_pool = 0
        self.a.tick()
        self.assertEqual(len(self.texts), 1)
        self.assertIn("Kryptex", self.texts[0])
        self.assertAlmostEqual(self.a.pool_check["ratio"], 140 / 190, places=2)

    def test_pool_check_skipped_when_rig_had_downtime(self):
        self.fill_samples(1, 190e12)                # only 1 h of the 3 h mined
        self.ext["account"] = {"source": "kryptex", "hashrate_6h_ths": 60.0}
        for _ in range(4):
            self.a._last_pool = 0
            self.a.tick()
        self.assertEqual(self.texts, [])
        self.assertIsNone(self.a.pool_check["ratio"])

    def test_slow_card_after_two_slow_hours(self):
        self.s["alerts"]["max_texts_per_day"] = 50
        self.obs["gpus"] = [gpu(P5070, 135e12)]
        self.run_for(26 * HOUR_S)                   # learn the usual speed
        self.assertEqual(self.texts, [])
        self.obs["gpus"] = [gpu(P5070, 124e12)]     # -8%
        self.run_for(HOUR_S + 120)
        self.assertEqual(self.texts, [])
        self.run_for(HOUR_S + 120)
        self.assertEqual(len(self.texts), 1)
        self.assertIn("slow", self.texts[0])
        self.assertIn("reboot", self.texts[0])

    def test_new_settings_start_a_new_baseline(self):
        self.obs["gpus"] = [gpu(P5070, 135e12)]
        self.run_for(26 * HOUR_S)
        self.obs["gpus"] = [gpu(P5070, 120e12, pl=175)]   # lower power limit = different setup, not "slow"
        self.run_for(4 * HOUR_S)
        self.assertEqual(self.texts, [])

    def test_uptime(self):
        self.fill_samples(2, 190e12)
        up = self.store.uptime(self.now - 4 * HOUR_S, 10, self.now)
        self.assertAlmostEqual(up, 0.5, places=2)
        d = self.a.doc()
        self.assertIn("d7", d["uptime"])


if __name__ == "__main__":
    unittest.main()
