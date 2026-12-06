"""MinerManager tests with a fake API, fake process and fake nvidia-smi: stop() sequence, adopt, merge, apply."""
import json
import logging
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import gpu as gpumod  # noqa: E402
from miner import MinerError, MinerManager  # noqa: E402
from settings import Paths, Settings  # noqa: E402
from store import Store  # noqa: E402

SAMPLES = os.path.join(os.path.dirname(HERE), "samples")


def load_sample(name):
    with open(os.path.join(SAMPLES, name), encoding="utf-8") as f:
        return json.load(f)


class FakeApi:
    def __init__(self, up=True):
        self.up = up
        self.calls = []
        self.docs = {"/api/snapshot": load_sample("api-snapshot.json"), "/api/gpus": load_sample("api-gpus.json"),
                     "/api/oc": load_sample("api-oc.json"), "/status": load_sample("status.json")}

    def get(self, path):
        self.calls.append(("GET", path))
        if not self.up:
            raise ConnectionError("down")
        return json.loads(json.dumps(self.docs[path]))

    def oc(self, body):
        self.calls.append(("POST /api/oc", body))
        if not self.up:
            raise ConnectionError("down")
        return {"ok": True}


class FakeProc:
    def __init__(self, pid=4242):
        self.pid = pid
        self.alive = True
        self.calls = []

    def poll(self):
        return None if self.alive else 0

    def terminate(self):
        self.calls.append("terminate")
        self.alive = False

    def kill(self):
        self.calls.append("kill")
        self.alive = False

    def wait(self, timeout=None):
        self.calls.append(("wait", timeout))
        return 0


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="mc-mgr-")
        self.paths = Paths(self.dir)
        self.paths.ensure()
        self.log = logging.getLogger("t")
        self.settings = Settings(self.paths.settings, self.log)
        self.settings.load()
        self.store = Store(self.paths.history_db)
        self.now = 1_790_000_000.0
        self.api = FakeApi()
        self.smi_rows = [
            {"pci": "0000:01:00", "name": "NVIDIA GeForce RTX 5070", "temp_c": 45.0, "fan_pct": 30.0, "power_w": 20.0,
             "power_limit_w": 250.0, "power_min_w": 175.0, "power_max_w": 300.0, "power_default_w": 250.0,
             "core_mhz": 210.0, "mem_mhz": 405.0, "util_pct": 0.0, "vram_used_mb": 900.0, "vram_total_mb": 12227.0},
            {"pci": "0000:10:00", "name": "NVIDIA GeForce RTX 3060", "temp_c": 35.0, "fan_pct": 0.0, "power_w": 10.0,
             "power_limit_w": 170.0, "power_min_w": 100.0, "power_max_w": 170.0, "power_default_w": 170.0,
             "core_mhz": 210.0, "mem_mhz": 405.0, "util_pct": 0.0, "vram_used_mb": 300.0, "vram_total_mb": 12288.0},
        ]
        self.resets = []
        self.kills = []
        self.pids = []
        self.sleeps = []
        self.ab_calls = []
        self.m = MinerManager(self.settings, self.store, self.paths, self.log, api=self.api,
                              clock=lambda: self.now, sleep=lambda s: self.sleeps.append(s),
                              smi_query=lambda: list(self.smi_rows),
                              smi_reset=lambda pci, pdef: self.resets.append((pci, pdef)),
                              popen=self._popen, find_pids=lambda: list(self.pids),
                              parent_map=lambda: {}, kill=self._kill, other_pids=lambda image: [])
        self.proc = None

    def _kill(self, pid, tree=False):
        self.kills.append((pid, tree))
        self.pids = [p for p in self.pids if p != pid]
        return True

    def _popen(self, args, **kw):
        if str(args[0]).lower().endswith("msiafterburner.exe"):
            self.ab_calls.append((list(args), kw))
            return FakeProc(pid=9999)
        self.popen_args = (args, kw)
        self.proc = FakeProc()
        self.pids = [self.proc.pid]
        return self.proc

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.dir, ignore_errors=True)


class MergeTests(Base):
    def test_stopped_merge_uses_nvidia_smi(self):
        self.m.poll_once()
        doc = self.m.state_doc(self.now)
        self.assertEqual(doc["miner"]["state"], "stopped")
        self.assertFalse(doc["miner"]["running"])
        self.assertEqual(len(doc["gpus"]), 2)
        g = doc["gpus"][0]
        self.assertEqual(g["source"], "nvidia-smi")
        self.assertEqual(g["status"], "Idle")
        self.assertEqual(g["hashrate"], 0.0)
        self.assertEqual(g["power_default_w"], 250.0)
        self.assertEqual(g["label"], "RTX 5070")
        self.assertEqual(g["ranges"]["power_w"], [175, 300])
        self.assertEqual(doc["summary"]["power_w"], 30.0)
        self.assertFalse(doc["pool"]["connected"])
        self.assertTrue(os.path.exists(self.paths.ranges))

    def test_adopt_and_running_merge(self):
        self.pids = [17332, 25416, 17748]
        self.assertTrue(self.m.adopt())
        doc = self.m.state_doc(self.now)
        mi = doc["miner"]
        self.assertEqual(mi["state"], "mining")
        self.assertTrue(mi["adopted"])
        self.assertTrue(mi["running"])
        self.assertEqual(mi["pid"], 17332)
        self.assertEqual(mi["uptime_s"], 81926)
        self.assertEqual(mi["version"], "v100.16")
        gpus = {g["pci"]: g for g in doc["gpus"]}
        self.assertEqual(set(gpus), {"0000:01:00", "0000:10:00"})  # AMD iGPU from /api/gpus filtered out
        g = gpus["0000:01:00"]
        self.assertEqual(g["source"], "bzminer")
        self.assertTrue(g["mining"])
        self.assertEqual(g["status"], "Mining")
        self.assertAlmostEqual(g["hashrate"], 125000029307323.7)
        self.assertEqual(g["temp_c"], 66.0)
        self.assertEqual(g["mem_temp_c"], 58.0)
        self.assertEqual(g["temp_limit_c"], 85.0)
        self.assertEqual(g["power_limit_w"], 200.0)
        self.assertEqual(g["power_default_w"], 250.0)
        self.assertEqual(g["power_min_w"], 175.0)
        self.assertEqual(g["fan_rpm"], 2605.0)
        self.assertFalse(g["fan_auto"])
        self.assertEqual(g["core_offset"], 350.0)
        self.assertEqual(g["voltage_mv"], 900)
        self.assertEqual(g["perf_limits"], ["reliable_voltage"])
        self.assertEqual(g["pcie"], {"gen": 4.0, "width": 16.0})
        self.assertEqual(g["ranges"], {"core_offset": [-1000, 1000], "mem_offset": [-2000, 6000], "power_w": [175, 300]})
        self.assertEqual(g["vram_total_mb"], 12227.0)
        g2 = gpus["0000:10:00"]
        self.assertEqual(g2["hotspot_c"], 59.0)
        self.assertEqual(g2["perf_limits"], ["power"])
        self.assertEqual(g2["pcie"]["width"], 1.0)
        self.assertAlmostEqual(doc["summary"]["hashrate"], 168021580976251.2)
        self.assertEqual(doc["summary"]["power_w"], 300.0)
        self.assertTrue(doc["pool"]["connected"])
        self.assertEqual(doc["pool"]["latency_ms"], 79)
        self.assertEqual(doc["pool"]["height"], 119061)
        self.assertEqual(self.m.pool_difficulty(), 9007336695791648.0)
        obs = self.m.observe()
        self.assertEqual(obs["desired"], "mining")
        self.assertTrue(obs["process_alive"])
        self.assertEqual(len(obs["gpus"]), 2)

    def test_adopt_refuses_without_api(self):
        self.pids = [1]
        self.api.up = False
        self.assertFalse(self.m.adopt())
        self.assertEqual(self.m.state_doc()["miner"]["state"], "stopped")

    def test_disabled_gpu_listed_from_inventory(self):
        snap = self.api.docs["/api/snapshot"]
        snap["devices"] = [d for d in snap["devices"] if d["pci_id"] != "0000:10:00"]
        self.settings.mutate(lambda d: d["gpus"]["0000:10:00"].__setitem__("enabled", False))
        self.pids = [1]
        self.m.adopt()
        gpus = {g["pci"]: g for g in self.m.state_doc()["gpus"]}
        g = gpus["0000:10:00"]
        self.assertTrue(g["present"])
        self.assertFalse(g["mining"])
        self.assertEqual(g["status"], "Disabled")
        self.assertEqual(g["temp_c"], 49.0)
        self.assertEqual(g["hotspot_c"], 59.0)

    def test_new_gpu_registered(self):
        self.smi_rows.append(dict(self.smi_rows[1], pci="0000:20:00", name="NVIDIA GeForce RTX 4060"))
        self.m.poll_once()
        s = self.settings.get()
        self.assertIn("0000:20:00", s["gpus"])
        self.assertIsNone(s["gpus"]["0000:20:00"]["power_w"])
        self.assertEqual(s["gpus"]["0000:20:00"]["fan"]["mode"], "auto")
        self.assertEqual(s["gpus"]["0000:20:00"]["label"], "NVIDIA GeForce RTX 4060")


class StartStopTests(Base):
    def test_start_writes_config_and_launches(self):
        self.api.up = False
        st = self.m.start()
        self.assertEqual(st, "starting")
        args, kw = self.popen_args
        self.assertTrue(args[0].endswith("bzminer.exe"))
        self.assertEqual(args[1], "--config")
        self.assertEqual(args[2], self.paths.bz_config)
        self.assertEqual(kw["cwd"], self.settings.get()["bzminer_dir"])
        with open(self.paths.bz_config, encoding="utf-8") as f:
            cfg = json.load(f)
        self.assertEqual(cfg["http_port"], 4014)
        self.assertEqual(len(cfg["devices"]), 2)
        doc = self.m.state_doc(self.now)
        self.assertEqual(doc["miner"]["state"], "starting")
        self.assertEqual(doc["miner"]["pid"], 4242)
        with self.assertRaises(MinerError) as cm:
            self.m.start()
        self.assertEqual(cm.exception.status, 409)
        # API comes up -> mining
        self.api.up = True
        self.m.poll_once()
        self.assertEqual(self.m.state_doc()["miner"]["state"], "mining")
        self.assertTrue(os.path.exists(self.paths.bzminer_log))

    def test_start_refused_when_no_gpu_enabled(self):
        def off(d):
            for g in d["gpus"].values():
                g["enabled"] = False
        self.settings.mutate(off)
        with self.assertRaises(MinerError) as cm:
            self.m.start()
        self.assertEqual(cm.exception.status, 409)

    def test_start_timeout_marks_faulted(self):
        self.api.up = False
        self.m.start()
        self.now += 30
        self.m.poll_once()
        self.assertEqual(self.m.state_doc()["miner"]["state"], "starting")
        self.now += 31
        self.m.poll_once()
        self.assertEqual(self.m.state_doc()["miner"]["state"], "faulted")

    def test_unexpected_exit_detected(self):
        self.m.start()
        self.m.poll_once()
        self.assertEqual(self.m.state_doc()["miner"]["state"], "mining")
        self.proc.alive = False
        self.api.up = False
        self.pids = []
        self.m.poll_once()
        doc = self.m.state_doc()
        self.assertEqual(doc["miner"]["state"], "stopped")
        self.assertEqual(doc["miner"]["last_exit"]["code"], 0)
        self.assertIn("unexpectedly", doc["miner"]["last_exit"]["reason"])
        self.assertEqual(self.m.observe()["desired"], "mining")  # guardian will restart
        self.assertFalse(self.m.observe()["process_alive"])

    def test_stop_sequence_exact_order(self):
        self.m.start()
        self.m.poll_once()  # mining, GPUs merged with power defaults
        self.api.calls.clear()
        st = self.m.stop()
        self.assertEqual(st, "stopped")
        posts = [c for c in self.api.calls if c[0] == "POST /api/oc"]
        # 1. API OC reset per card the miner owns: offsets 0, fan auto, power default
        self.assertEqual(posts[0][1], {"pci_id": "0000:01:00", "core_offset_mhz": 0, "mem_offset_mhz": 0,
                                       "mem_clock_mhz": 0, "fan_pct": "auto", "power_limit_w": 250})
        self.assertEqual(posts[1][1], {"pci_id": "0000:10:00", "core_offset_mhz": 0, "mem_offset_mhz": 0,
                                       "mem_clock_mhz": 0, "fan_pct": "auto", "power_limit_w": 170})
        self.assertEqual(len(posts), 2)
        self.assertIn(1.5, self.sleeps)
        # 2. terminate then wait 10 s
        self.assertEqual(self.proc.calls[0], "terminate")
        self.assertEqual(self.proc.calls[1], ("wait", 10.0))
        self.assertNotIn("kill", self.proc.calls)
        # 3. nvidia-smi defaults for each present GPU
        self.assertEqual(self.resets, [("0000:01:00", 250.0), ("0000:10:00", 170.0)])
        doc = self.m.state_doc()
        self.assertEqual(doc["miner"]["state"], "stopped")
        self.assertFalse(doc["miner"]["running"])
        self.assertEqual(self.m.observe()["desired"], "stopped")
        self.assertEqual(doc["miner"]["last_exit"]["reason"], "stopped by user")

    def test_stop_resets_only_cards_the_miner_owns(self):
        # a card that is not mining (gaming mode: Afterburner OC on the 5070) must keep its settings
        self.settings.mutate(lambda d: d["gpus"]["0000:01:00"].update(enabled=False))
        self.m.start()
        self.m.poll_once()
        self.api.calls.clear()
        self.m.stop()
        posts = [c[1] for c in self.api.calls if c[0] == "POST /api/oc"]
        self.assertEqual([b["pci_id"] for b in posts], ["0000:10:00"])
        self.assertEqual(self.resets, [("0000:10:00", 170.0)])

    def test_adopt_learns_owned_cards_from_snapshot(self):
        self.pids = [17332, 25416, 17748]
        self.m.adopt()
        owned = {gpumod.normalize_pci(d["pci_id"]) for d in self.api.docs["/api/snapshot"]["devices"]}
        self.assertEqual(self.m._mining_pcis, owned)

    def test_stop_skips_api_when_down_and_kills_if_needed(self):
        self.m.start()
        self.m.poll_once()
        self.api.up = False
        self.api.calls.clear()

        class StubbornProc(FakeProc):
            def wait(self, timeout=None):
                self.calls.append(("wait", timeout))
                if self.alive_after_terminate and "kill" not in self.calls:
                    import subprocess
                    raise subprocess.TimeoutExpired("x", timeout)
                return 0
        sp = StubbornProc()
        sp.alive_after_terminate = True
        self.m._proc = sp
        self.m.stop()
        self.assertEqual([c for c in self.api.calls if c[0].startswith("POST")], [])
        self.assertIn("kill", sp.calls)
        self.assertEqual(len(self.resets), 2)

    def test_adopted_stop_uses_taskkill(self):
        self.pids = [17332, 25416, 17748]
        self.m.adopt()
        self.m.stop()
        self.assertEqual(self.kills[0], (17332, True))
        self.assertEqual(self.m.state_doc()["miner"]["state"], "stopped")

    def test_restart_keeps_desired(self):
        self.m.start()
        self.m.poll_once()
        self.m.restart("test", source="guardian")
        self.assertEqual(self.m.state_doc()["miner"]["state"], "starting")
        self.assertEqual(self.m.observe()["desired"], "mining")


class ApplyTests(Base):
    def test_apply_stopped_saves_only(self):
        self.m.poll_once()
        res = self.m.apply_gpu("0000:01:00", {"power_w": 220, "fan": {"mode": "auto"}})
        self.assertEqual(res["applied_live"], [])
        self.assertFalse(res["restart_required"])
        s = self.settings.get()["gpus"]["0000:01:00"]
        self.assertEqual(s["power_w"], 220)
        self.assertEqual(s["fan"]["mode"], "auto")
        self.assertEqual(s["fan"]["pct"], 75)  # untouched sub-fields kept

    def test_apply_live_posts_oc(self):
        self.pids = [1]
        self.m.adopt()
        self.api.calls.clear()
        res = self.m.apply_gpu("0000:01:00", {"power_w": 225, "core_offset": 300, "fan": {"mode": "fixed", "pct": 80}})
        self.assertEqual(res["applied_live"], ["power_w", "core_offset", "fan"])
        self.assertFalse(res["restart_required"])
        post = [c for c in self.api.calls if c[0] == "POST /api/oc"][0][1]
        self.assertEqual(post, {"pci_id": "0000:01:00", "power_limit_w": 225, "core_offset_mhz": 300, "fan_pct": 80})
        res = self.m.apply_gpu("0000:01:00", {"fan": {"mode": "auto"}})
        post = [c for c in self.api.calls if c[0] == "POST /api/oc"][-1][1]
        self.assertEqual(post, {"pci_id": "0000:01:00", "fan_pct": "auto"})

    def test_apply_enable_and_target_need_restart(self):
        self.pids = [1]
        self.m.adopt()
        res = self.m.apply_gpu("0000:10:00", {"enabled": False})
        self.assertTrue(res["restart_required"])
        self.assertTrue(any("enable/disable" in r for r in res["restart_reasons"]))
        res = self.m.apply_gpu("0000:01:00", {"fan": {"mode": "target", "target_c": 65}})
        self.assertTrue(any("target" in r for r in res["restart_reasons"]))
        self.assertEqual(len(res["restart_reasons"]), 2)
        self.assertTrue(self.m.state_doc()["miner"]["restart_required"])
        # restart:true performs the restart and clears the reasons
        res = self.m.apply_gpu("0000:01:00", {"label": "Main"}, restart=True)
        self.assertFalse(res["restart_required"])
        self.assertEqual(self.m.state_doc()["miner"]["state"], "starting")

    def test_apply_validation_uses_cached_ranges(self):
        self.pids = [1]
        self.m.adopt()
        with self.assertRaises(MinerError):
            self.m.apply_gpu("0000:10:00", {"power_w": 171})
        with self.assertRaises(MinerError) as cm:
            self.m.apply_gpu("0000:99:00", {"power_w": 100})
        self.assertEqual(cm.exception.status, 404)

    def test_apply_live_failure_is_502_but_saved(self):
        self.pids = [1]
        self.m.adopt()
        self.api.up = False
        with self.assertRaises(MinerError) as cm:
            self.m.apply_gpu("0000:01:00", {"core_offset": 300})
        self.assertEqual(cm.exception.status, 502)
        self.assertEqual(self.settings.get()["gpus"]["0000:01:00"]["core_offset"], 300)

    def test_reset_gpu(self):
        self.pids = [1]
        self.m.adopt()
        self.api.calls.clear()
        res = self.m.reset_gpu("0000:01:00")
        post = [c for c in self.api.calls if c[0] == "POST /api/oc"][0][1]
        self.assertEqual(post, {"pci_id": "0000:01:00", "power_limit_w": 250, "core_offset_mhz": 0,
                                "mem_offset_mhz": 0, "mem_clock_mhz": 0, "fan_pct": "auto"})
        s = self.settings.get()["gpus"]["0000:01:00"]
        self.assertIsNone(s["power_w"])
        self.assertEqual(s["core_offset"], 0)
        self.assertEqual(res["settings"]["fan"]["mode"], "auto")

    def test_profile_apply(self):
        self.pids = [1]
        self.m.adopt()
        res = self.m.apply_profile("Quiet")
        self.assertTrue(res["ok"])
        self.assertEqual(self.settings.get()["gpus"]["0000:01:00"]["power_w"], 175)
        self.assertEqual(self.settings.get()["gpus"]["0000:01:00"]["fan"]["mode"], "auto")
        with self.assertRaises(MinerError):
            self.m.apply_profile("Nope")

    def test_step_down(self):
        self.assertEqual(self.m.step_down_core_offset("0000:10:00", 25, 0), (225, 200))
        self.assertEqual(self.settings.get()["gpus"]["0000:10:00"]["core_offset"], 200)
        self.assertIsNone(self.m.step_down_core_offset("0000:10:00", 25, 200))


class MemLockTests(Base):
    def test_lock_is_written_to_config_and_applied_live(self):
        self.pids = [1]
        self.m.adopt()
        self.api.calls.clear()
        res = self.m.apply_gpu("0000:10:00", {"mem_lock_mhz": 810})
        self.assertEqual(res["applied_live"], ["mem_lock_mhz"])
        post = [c for c in self.api.calls if c[0] == "POST /api/oc"][-1][1]
        self.assertEqual(post, {"pci_id": "0000:10:00", "mem_clock_mhz": 810})
        self.assertEqual(self.settings.get()["gpus"]["0000:10:00"]["mem_lock_mhz"], 810)
        from miner import generate_config
        cfg = generate_config({}, self.settings.get())
        dev = {d["pci"]: d for d in cfg["devices"]}
        self.assertEqual(dev["0000:10:00"]["lock_memory_clock"], "810")
        self.assertEqual(dev["0000:01:00"]["lock_memory_clock"], "")

    def test_zero_unlocks(self):
        self.pids = [1]
        self.m.adopt()
        self.m.apply_gpu("0000:10:00", {"mem_lock_mhz": 810})
        self.api.calls.clear()
        self.m.apply_gpu("0000:10:00", {"mem_lock_mhz": 0})
        post = [c for c in self.api.calls if c[0] == "POST /api/oc"][-1][1]
        self.assertEqual(post["mem_clock_mhz"], 0)


class GamingTests(Base):
    def setUp(self):
        super().setUp()
        self.ab = os.path.join(self.dir, "MSIAfterburner.exe")
        with open(self.ab, "wb") as f:
            f.write(b"x")
        self.settings.mutate(lambda d: d["gaming"].update(afterburner_exe=self.ab))

    def _mining(self):
        self.m.start()
        self.m.poll_once()

    def _join(self):
        if self.m._ab_thread:
            self.m._ab_thread.join(5)

    def test_on_takes_card_off_mining_and_applies_afterburner(self):
        self._mining()
        res = self.m.set_gaming(True)
        self._join()
        s = self.settings.get()
        self.assertTrue(res["gaming"]["active"])
        self.assertFalse(s["gpus"]["0000:01:00"]["enabled"])
        self.assertTrue(s["gpus"]["0000:10:00"]["enabled"])
        self.assertEqual(self.m.state_doc()["miner"]["state"], "starting")  # restarted with the 3060 only
        self.assertEqual(self.m._mining_pcis, {"0000:10:00"})
        self.assertEqual(len(self.ab_calls), 1)
        self.assertEqual(self.ab_calls[0][0], [self.ab, "-Profile1"])
        self.assertIn(12, self.sleeps)  # waits for the restarted miner before applying
        self.assertEqual(self.m.state_doc()["miner"]["restart_reasons"], [])

    def test_on_when_it_is_the_only_mining_card_stops_the_miner(self):
        self.settings.mutate(lambda d: d["gpus"]["0000:10:00"].update(enabled=False))
        self._mining()
        self.m.set_gaming(True)
        self.assertEqual(self.m.state_doc()["miner"]["state"], "stopped")
        self.assertEqual(len(self.ab_calls), 1)
        self.assertNotIn(12, self.sleeps)  # nothing to wait for

    def test_on_while_stopped_just_applies_afterburner(self):
        self.m.poll_once()
        self.m.set_gaming(True)
        self.assertEqual(self.m.state_doc()["miner"]["state"], "stopped")
        self.assertEqual(len(self.ab_calls), 1)

    def test_off_puts_card_back_and_restarts(self):
        self._mining()
        self.m.set_gaming(True)
        self._join()
        self.m.poll_once()
        res = self.m.set_gaming(False)
        s = self.settings.get()
        self.assertFalse(res["gaming"]["active"])
        self.assertTrue(s["gpus"]["0000:01:00"]["enabled"])
        self.assertEqual(self.m._mining_pcis, {"0000:01:00", "0000:10:00"})
        self.assertEqual(len(self.ab_calls), 1)  # no Afterburner on the way back: bzminer applies its own OC

    def test_off_resets_the_gaming_card_before_it_mines_again(self):
        self._mining()
        self.m.set_gaming(True)
        self._join()
        self.m.poll_once()
        self.api.calls.clear()
        self.m.set_gaming(False)
        resets = [b for kind, b in self.api.calls if kind == "POST /api/oc" and b.get("pci_id") == "0000:01:00"]
        self.assertTrue(resets, "the 5070 must be reset to stock before mining resumes")
        self.assertEqual((resets[0]["core_offset_mhz"], resets[0]["mem_offset_mhz"]), (0, 0))

    def test_off_while_stopped_starts_mining(self):
        self.m.poll_once()
        self.m.set_gaming(True)
        self.m.set_gaming(False)
        self.assertEqual(self.m.state_doc()["miner"]["state"], "starting")

    def test_missing_afterburner_is_reported_not_fatal(self):
        self.settings.mutate(lambda d: d["gaming"].update(afterburner_exe=os.path.join(self.dir, "nope.exe")))
        self.m.poll_once()
        res = self.m.set_gaming(True)
        self.assertTrue(res["gaming"]["active"])
        self.assertFalse(res["gaming"]["afterburner_found"])
        self.assertEqual(self.ab_calls, [])
        self.assertTrue(any("not found" in e["message"] for e in self.store.events(10)))

    def test_reassert_pushes_only_owned_cards(self):
        self.settings.mutate(lambda d: d["gpus"]["0000:01:00"].update(enabled=False))
        self._mining()
        self.api.calls.clear()
        self.m._reassert_mining_oc()
        posts = [c[1] for c in self.api.calls if c[0] == "POST /api/oc"]
        g = self.settings.get()["gpus"]["0000:10:00"]
        self.assertEqual(posts, [{"pci_id": "0000:10:00", "core_offset_mhz": g["core_offset"],
                                  "mem_offset_mhz": g["mem_offset"], "power_limit_w": g["power_w"],
                                  "fan_pct": g["fan"]["pct"]}])

    def test_settings_validation(self):
        from settings import validate, SettingsError
        with self.assertRaises(SettingsError):
            validate({"gaming": {"afterburner_profile": 6}})
        self.assertEqual(validate({})["gaming"]["afterburner_profile"], 1)


if __name__ == "__main__":
    unittest.main()
