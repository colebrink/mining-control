import logging
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from guardian import COOLDOWN_S, Guardian  # noqa: E402
from settings import DEFAULTS, validate  # noqa: E402


class FakeManager:
    def __init__(self):
        self.obs = {"desired": "mining", "state": "mining", "process_alive": True, "api_ok": True,
                    "api_fail_since": None, "since": 0.0, "manual_start_ts": 0.0, "pool_connected": True,
                    "gpus": [self.gpu("0000:01:00", 125e12, 200, 200), self.gpu("0000:10:00", 43e12, 100, 100)]}
        self.restarts = []
        self.events = []
        self.faulted = []
        self.stepdowns = []
        self.offsets = {"0000:01:00": 350, "0000:10:00": 225}

    @staticmethod
    def gpu(pci, hr, pw, lim, status="Mining", mining=True, enabled=True):
        return {"pci": pci, "enabled": enabled, "mining": mining, "status": status, "hashrate": hr,
                "power_w": pw, "power_limit_w": lim}

    def observe(self):
        return dict(self.obs, gpus=[dict(g) for g in self.obs["gpus"]])

    def restart(self, reason, source):
        self.restarts.append((reason, source))

    def set_faulted(self, reason):
        self.faulted.append(reason)

    def event(self, level, source, msg):
        self.events.append((level, source, msg))

    def step_down_core_offset(self, pci, step, minimum):
        old = self.offsets[pci]
        new = max(minimum, old - step)
        self.stepdowns.append((pci, old, new))
        if new >= old:
            return None
        self.offsets[pci] = new
        return old, new


class GuardianTests(unittest.TestCase):
    def setUp(self):
        self.now = 10_000.0
        self.settings = validate({})
        self.m = FakeManager()
        self.m.obs["since"] = self.now - 600  # well past the 90 s grace
        self.g = Guardian(self.m, lambda: self.settings, logging.getLogger("t"), clock=lambda: self.now)

    def tick(self, seconds=10):
        self.now += seconds
        return self.g.check()

    def test_healthy_is_watching(self):
        self.assertIsNone(self.tick())
        self.assertEqual(self.g.state, "watching")
        self.assertEqual(self.m.restarts, [])

    def test_disabled_or_not_desired_is_idle(self):
        self.settings["guardian"]["enabled"] = False
        self.m.obs["process_alive"] = False
        self.tick()
        self.assertEqual(self.g.state, "idle")
        self.assertEqual(self.m.restarts, [])
        self.settings["guardian"]["enabled"] = True
        self.m.obs["desired"] = "stopped"
        self.tick()
        self.assertEqual(self.g.state, "idle")
        self.assertEqual(self.m.restarts, [])

    def test_process_gone_restarts(self):
        self.m.obs["process_alive"] = False
        self.m.obs["state"] = "stopped"
        self.assertEqual(self.tick(), "restart")
        self.assertEqual(len(self.m.restarts), 1)
        self.assertIn("process is gone", self.m.restarts[0][0])
        self.assertEqual(self.m.restarts[0][1], "guardian")
        self.assertEqual(self.g.state, "cooldown")
        # cooldown: no second restart within 60 s
        self.tick(10)
        self.assertEqual(len(self.m.restarts), 1)
        self.assertEqual(self.g.state, "cooldown")
        self.m.obs.update(process_alive=True, state="mining")
        self.tick(COOLDOWN_S)
        self.assertEqual(self.g.state, "watching")

    def test_api_unreachable_waits_for_timeout(self):
        self.m.obs["api_ok"] = False
        self.tick()  # starts the timer
        self.tick(30)
        self.assertEqual(self.m.restarts, [])
        self.tick(31)  # 61 s >= api_timeout_restart_s (60)
        self.assertEqual(len(self.m.restarts), 1)
        self.assertIn("API unreachable", self.m.restarts[0][0])

    def test_api_recovery_resets_timer(self):
        self.m.obs["api_ok"] = False
        self.tick()
        self.tick(40)
        self.m.obs["api_ok"] = True
        self.tick(10)
        self.m.obs["api_ok"] = False
        self.tick(10)
        self.tick(30)
        self.assertEqual(self.m.restarts, [])

    def test_fault_status_restarts_and_remembers_pci(self):
        self.m.obs["gpus"][1]["status"] = "GPU fault - not mining"
        self.tick()
        self.assertEqual(len(self.m.restarts), 1)
        self.assertIn("0000:10:00", self.m.restarts[0][0])
        self.assertEqual(self.g.doc()["fault_pcis"], ["0000:10:00"])
        self.assertEqual(self.m.stepdowns, [])  # first time: no step-down

    def test_fault_on_disabled_gpu_ignored(self):
        self.m.obs["gpus"][1]["status"] = "error"
        self.m.obs["gpus"][1]["enabled"] = False
        self.tick()
        self.assertEqual(self.m.restarts, [])

    def test_silent_hang(self):
        g = self.m.obs["gpus"][0]
        g["hashrate"] = 0
        g["power_w"] = 60  # < 0.5 x 200
        self.tick()
        self.tick(60)
        self.assertEqual(self.m.restarts, [])
        self.tick(60)  # 120 s
        self.assertEqual(len(self.m.restarts), 1)
        self.assertIn("silent hang", self.m.restarts[0][0])
        self.assertIn("0000:01:00", self.m.restarts[0][0])

    def test_silent_hang_needs_low_power(self):
        g = self.m.obs["gpus"][0]
        g["hashrate"] = 0
        g["power_w"] = 150  # still drawing power: not a hang by this rule
        for _ in range(20):
            self.tick(10)
        self.assertEqual(self.m.restarts, [])

    def test_silent_hang_ignored_in_start_grace(self):
        self.m.obs["since"] = self.now
        g = self.m.obs["gpus"][0]
        g["hashrate"] = 0
        g["power_w"] = 10
        self.tick(10)
        self.tick(40)  # 50 s after start: still grace, no timer
        self.tick(40)  # 90 s: timer starts now
        self.tick(100)
        self.assertEqual(self.m.restarts, [])
        self.tick(30)
        self.assertEqual(len(self.m.restarts), 1)

    def test_pool_disconnect(self):
        self.m.obs["pool_connected"] = False
        self.tick()
        self.tick(300)
        self.assertEqual(self.m.restarts, [])
        self.tick(300)
        self.assertEqual(len(self.m.restarts), 1)
        self.assertIn("pool disconnected", self.m.restarts[0][0])

    def test_budget_and_gave_up_then_manual_start_resets(self):
        self.settings["guardian"]["max_restarts_per_hour"] = 2
        for i in range(2):
            self.m.obs["process_alive"] = False
            self.tick(COOLDOWN_S + 1)
            self.m.obs["process_alive"] = True
        self.assertEqual(len(self.m.restarts), 2)
        self.m.obs["process_alive"] = False
        self.assertEqual(self.tick(COOLDOWN_S + 1), "gave_up")
        self.assertEqual(len(self.m.restarts), 2)
        self.assertEqual(self.g.state, "gave_up")
        self.assertEqual(len(self.m.faulted), 1)
        self.assertTrue(any(lvl == "error" for lvl, _, _ in self.m.events))
        self.assertEqual(self.g.doc()["restarts_last_hour"], 2)
        # still gave up on the next check
        self.tick(COOLDOWN_S + 1)
        self.assertEqual(self.g.state, "gave_up")
        # manual start resets the budget
        self.m.obs["manual_start_ts"] = self.now
        self.m.obs["process_alive"] = True
        self.tick(5)
        self.assertEqual(self.g.state, "watching")
        self.assertEqual(self.g.doc()["restarts_last_hour"], 0)
        self.m.obs["process_alive"] = False
        self.tick(10)
        self.assertEqual(len(self.m.restarts), 3)

    def test_step_down_on_second_fault_same_pci(self):
        self.m.obs["gpus"][1]["status"] = "GPU fault - not mining"
        self.tick()
        self.assertEqual(len(self.m.restarts), 1)
        self.assertEqual(self.m.stepdowns, [])
        self.tick(COOLDOWN_S + 5)  # fault persists after cooldown
        self.assertEqual(len(self.m.restarts), 2)
        self.assertEqual(self.m.stepdowns, [("0000:10:00", 225, 200)])
        self.assertEqual(self.m.offsets["0000:10:00"], 200)
        self.assertIn("225 -> 200", self.m.events[-1][2])
        self.assertIn("225 -> 200", self.g.doc()["last_action"])

    def test_step_down_respects_min(self):
        self.settings["guardian"]["min_core_offset"] = 220
        self.m.obs["gpus"][1]["status"] = "fault"
        self.tick()
        self.tick(COOLDOWN_S + 5)
        self.assertEqual(self.m.offsets["0000:10:00"], 220)
        self.tick(COOLDOWN_S + 5)
        self.assertEqual(self.m.offsets["0000:10:00"], 220)
        self.assertIn("already at minimum", self.m.events[-1][2])

    def test_starting_state_no_action(self):
        self.m.obs["state"] = "starting"
        self.m.obs["api_ok"] = False
        for _ in range(10):
            self.tick(30)
        self.assertEqual(self.m.restarts, [])
        self.assertEqual(self.g.state, "watching")


if __name__ == "__main__":
    unittest.main()
