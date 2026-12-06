"""ScreenBoost tests: lock while the screen is off, release when it comes on, stay out of the way otherwise."""
import copy
import logging
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from screenboost import ScreenBoost  # noqa: E402
from settings import DEFAULTS  # noqa: E402

PCI = "0000:01:00"


class FakeApi:
    def __init__(self):
        self.ocs = []

    def oc(self, body):
        self.ocs.append(body)
        return {"ok": True, "unsupported": []}


class FakeManager:
    def __init__(self):
        self.api = FakeApi()
        self.running = True
        self.mining = True
        self.observe_only = False

    def state_doc(self, now=None):
        return {"gpus": [{"pci": PCI, "mining": self.mining}]}


class Base(unittest.TestCase):
    def setUp(self):
        self.s = copy.deepcopy(DEFAULTS)
        self.s["miner"] = "srbminer"
        self.s["gpus"][PCI]["mem_lock_mhz"] = 0
        self.m = FakeManager()
        self.display, self.mem = True, 14026
        self.now = 1000.0
        self.events = []
        self.b = ScreenBoost(self.m, lambda: self.s, logging.getLogger("t"),
                             lambda level, src, msg: self.events.append(msg),
                             query=lambda pci: (self.display, self.mem), clock=lambda: self.now)

    def step(self, secs=5):
        self.now += secs
        self.b.tick()

    def locks(self):
        return [o["mem_clock_mhz"] for o in self.m.api.ocs]


class ScreenBoostTests(Base):
    def test_locks_after_the_delay_and_releases_when_the_screen_comes_on(self):
        self.step()
        self.display = False
        self.step()                     # off just now: wait
        self.step(10)
        self.assertEqual(self.locks(), [])
        self.step(15)                   # off 25 s > 20 s
        self.assertEqual(self.locks(), [810])
        self.assertTrue(self.b.doc()["active"])
        self.mem = 810
        self.step()
        self.assertEqual(self.locks(), [810])   # holds, no repeats
        self.display = True
        self.step()
        self.assertEqual(self.locks(), [810, 0])
        self.assertFalse(self.b.active)

    def test_unknown_display_state_counts_as_on(self):
        self.display = False
        self.step(); self.step(30)
        self.display = None
        self.step()
        self.assertEqual(self.locks(), [810, 0])

    def test_reapplies_when_a_restart_dropped_the_lock(self):
        self.display = False
        self.step(); self.step(30)
        self.mem = 14026                # miner restarted, card reset
        self.step()
        self.assertEqual(self.locks(), [810, 810])

    def test_bzminer_gaming_and_saved_locks_are_left_alone(self):
        self.display = False
        for tweak in (lambda: self.s.update(miner="bzminer"),
                      lambda: self.s["gaming"].update(active=True),
                      lambda: self.s["gpus"][PCI].update(mem_lock_mhz=7001),
                      lambda: self.s["screen_boost"].update(enabled=False)):
            self.setUp()
            self.display = False
            tweak()
            self.step(); self.step(30)
            self.assertEqual(self.locks(), [])

    def test_releases_if_the_card_stops_mining(self):
        self.display = False
        self.step(); self.step(30)
        self.m.mining = False
        self.step()
        self.assertEqual(self.locks(), [810, 0])


if __name__ == "__main__":
    unittest.main()
