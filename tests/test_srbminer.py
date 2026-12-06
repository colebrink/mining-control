"""SrbMinerManager tests: launch arguments, card selection, API merge, live OC via nvidia-smi, adopt, start/stop."""
import copy
import logging
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

from settings import Paths, Settings  # noqa: E402
from srbminer import SrbApi, SrbMinerManager, build_launch, pool_host  # noqa: E402
from store import Store  # noqa: E402
from test_manager import FakeProc  # noqa: E402

# trimmed from a real SRBMiner 3.8.0 API answer (2026-10-24), second card added
DOC = {
    "miner_version": "3.8.0", "mining_time": 825,
    "gpu_devices": [
        {"id": 0, "topology_id": "0000:01:00.0", "model": "nvidia_geforce_rtx_5070", "fan_speed_percent": 75,
         "core_clock": 2947, "memory_clock": 810, "temperature": 69, "asic_power": 175, "off_temperature": 100},
        {"id": 1, "topology_id": "0000:10:00.0", "model": "nvidia_geforce_rtx_3060", "fan_speed_percent": 70,
         "core_clock": 1850, "memory_clock": 810, "temperature": 58, "asic_power": 100, "off_temperature": 100},
    ],
    "algorithms": [{
        "name": "pearlhash",
        "pool": {"pool": "us.pearl.herominers.com:1200", "time_connected": "2026-10-24 14:12:59", "uptime": 822,
                 "difficulty": 2097152.0, "latency": 308},
        "shares": {"total": 12, "accepted": 12, "rejected": 0},
        "hashrate": {"1min": 1.9e14, "gpu": {"gpu0": 1.42e14, "gpu1": 5.0e13, "total": 1.92e14}},
        "gpu_accepted_shares": {"gpu0": 10, "gpu1": 2}, "gpu_rejected_shares": {"gpu0": 0, "gpu1": 0},
        "gpu_compute_errors": {"gpu0": 0, "gpu1": 0},
    }],
}


class FakeSrbApi:
    def __init__(self):
        self.up = True
        self.doc = copy.deepcopy(DOC)
        self.ocs = []

    def get(self, path="/"):
        if not self.up:
            raise ConnectionError("down")
        return copy.deepcopy(self.doc)

    def oc(self, body):
        self.ocs.append(body)
        return {"ok": True, "unsupported": [k for k in ("core_offset_mhz", "mem_offset_mhz", "fan_pct") if k in body]}


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="mc-srb-")
        self.paths = Paths(self.dir)
        self.paths.ensure()
        self.log = logging.getLogger("t")
        self.settings = Settings(self.paths.settings, self.log)
        self.settings.load()

        def cfg(d):
            d["miner"] = "srbminer"
            d["srbminer_dir"] = self.dir
            for pci, lock in (("0000:01:00", 810), ("0000:10:00", 810)):
                d["gpus"][pci]["mem_lock_mhz"] = lock
        self.settings.mutate(cfg)
        open(os.path.join(self.dir, "SRBMiner-MULTI.exe"), "wb").close()
        self.store = Store(self.paths.history_db)
        self.now = 1_790_000_000.0
        self.api = FakeSrbApi()
        self.rows = [
            {"pci": "0000:01:00", "name": "NVIDIA GeForce RTX 5070", "temp_c": 69.0, "fan_pct": 75.0, "power_w": 175.0,
             "power_limit_w": 175.0, "power_min_w": 175.0, "power_max_w": 300.0, "power_default_w": 250.0,
             "core_mhz": 2947.0, "mem_mhz": 810.0, "util_pct": 100.0, "vram_used_mb": 900.0, "vram_total_mb": 12227.0},
            {"pci": "0000:10:00", "name": "NVIDIA GeForce RTX 3060", "temp_c": 58.0, "fan_pct": 70.0, "power_w": 100.0,
             "power_limit_w": 100.0, "power_min_w": 100.0, "power_max_w": 170.0, "power_default_w": 170.0,
             "core_mhz": 1850.0, "mem_mhz": 810.0, "util_pct": 100.0, "vram_used_mb": 300.0, "vram_total_mb": 12288.0},
        ]
        self.pids, self.kills, self.resets = [], [], []
        self.m = SrbMinerManager(self.settings, self.store, self.paths, self.log, api=self.api,
                                 clock=lambda: self.now, sleep=lambda s: None, smi_query=lambda: list(self.rows),
                                 smi_reset=lambda pci, pdef: self.resets.append(pci), popen=self._popen,
                                 find_pids=lambda: list(self.pids), kill=self._kill,
                                 other_pids=lambda image: list(self.others.get(image, [])))
        self.others = {}

    def _popen(self, args, **kw):
        self.launch = (args, kw)
        self.proc = FakeProc(pid=777)
        self.pids = [777]
        return self.proc

    def _kill(self, pid, tree=False):
        self.kills.append(pid)
        self.pids = [p for p in self.pids if p != pid]
        return True

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.dir, ignore_errors=True)


class LaunchTests(Base):
    def test_both_cards_with_their_own_oc_and_pci_ordered_cuda_ids(self):
        s = self.settings.get()
        args, env, mine, later = build_launch(s, ["0000:10:00", "0000:01:00"], lambda p: 250)
        self.assertEqual(mine, ["0000:01:00", "0000:10:00"])
        self.assertEqual(env, {"CUDA_DEVICE_ORDER": "PCI_BUS_ID", "CUDA_VISIBLE_DEVICES": "0,1"})
        a = " ".join(args)
        self.assertIn("--pool prl-us.kryptex.network:7048", a)   # default pool since 2026-11-18
        self.assertIn(f"--wallet {s['wallet']}", a)
        self.assertIn("--gpu-id 0,1", a)
        self.assertIn("--gpu-mclock0 810,810", a)
        self.assertIn(f"--gpu-coffset0 {s['gpus']['0000:01:00']['core_offset']},{s['gpus']['0000:10:00']['core_offset']}", a)
        self.assertIn("--disable-cpu", args)
        self.assertEqual(later, {})

    def test_pool_algo_picks_the_coin_and_account_logins_skip_the_worker(self):
        args = build_launch(self.settings.get(), ["0000:01:00"], lambda p: 250)[0]
        self.assertIn("--algorithm pearlhash", " ".join(args))
        self.settings.mutate(lambda d: (d["pool"].update(url="stratum+tcp://noid.suprnova.cc:3337", algo="noid"),
                                        d.update(wallet="my.rig")))
        args = build_launch(self.settings.get(), ["0000:01:00"], lambda p: 250)[0]
        a = " ".join(args)
        self.assertIn("--algorithm noid --pool noid.suprnova.cc:3337 --wallet my.rig", a)
        self.assertNotIn("--worker", args)

    def test_a_disabled_card_is_invisible_to_the_miner(self):
        self.settings.mutate(lambda d: d["gpus"]["0000:01:00"].update(enabled=False))
        args, env, mine, _ = build_launch(self.settings.get(), ["0000:01:00", "0000:10:00"], lambda p: 250)
        self.assertEqual(mine, ["0000:10:00"])
        self.assertEqual(env["CUDA_VISIBLE_DEVICES"], "1")       # the 5070 (CUDA 0) cannot be touched
        self.assertIn("--gpu-id 0", " ".join(args))

    def test_mixed_memory_locks_go_through_nvidia_smi_after_launch(self):
        self.settings.mutate(lambda d: d["gpus"]["0000:01:00"].update(mem_lock_mhz=0))
        args, _, _, later = build_launch(self.settings.get(), ["0000:01:00", "0000:10:00"], lambda p: 250)
        self.assertNotIn("--gpu-mclock0", args)
        self.assertIn("--gpu-moffset0", args)
        self.assertEqual(later, {"0000:10:00": 810})

    def test_pool_host(self):
        self.assertEqual(pool_host("stratum+tcp://us.pearl.herominers.com:1200"), ("us.pearl.herominers.com:1200", False))
        self.assertEqual(pool_host("stratum+ssl://x:1"), ("x:1", True))


class ManagerTests(Base):
    def test_start_kills_bzminer_launches_srbminer_and_merges_both_cards(self):
        self.others = {"bzminer.exe": [55]}
        self.assertEqual(self.m.start(), "starting")
        self.assertIn(55, self.kills)
        args, kw = self.launch
        self.assertTrue(args[0].endswith("SRBMiner-MULTI.exe"))
        self.assertEqual(kw["env"]["CUDA_VISIBLE_DEVICES"], "0,1")
        self.m.poll_once()
        doc = self.m.state_doc(self.now)
        self.assertEqual(doc["miner"]["state"], "mining")
        self.assertEqual(doc["miner"]["version"], "SRBMiner 3.8.0")
        g5070, g3060 = doc["gpus"]
        self.assertEqual((g5070["status"], g5070["source"], g5070["mem_mhz"]), ("Mining", "srbminer", 810))
        self.assertAlmostEqual(g5070["hashrate"], 1.42e14)
        self.assertAlmostEqual(g5070["live_hashrate"], 1.42e14)
        self.assertEqual(g5070["power_limit_w"], 175.0)
        self.assertEqual(g3060["accepted"], 2)
        self.assertAlmostEqual(doc["summary"]["hashrate"], 1.92e14)
        self.assertEqual(doc["summary"]["accepted"], 12)
        self.assertTrue(doc["pool"]["connected"])
        self.assertIsNone(self.m.pool_difficulty())                  # raw share difficulty is not passed on

    def test_live_rate_is_a_60_second_mean(self):
        self.m.start()
        for i, r in enumerate((1.40e14, 1.44e14, 1.42e14)):
            self.api.doc["algorithms"][0]["hashrate"]["gpu"]["gpu0"] = r
            self.now += 20
            self.m.poll_once()
        g = self.m.state_doc(self.now)["gpus"][0]
        self.assertAlmostEqual(g["live_hashrate"], 1.42e14)
        self.now += 70
        self.api.doc["algorithms"][0]["hashrate"]["gpu"]["gpu0"] = 1.30e14
        self.m.poll_once()
        self.assertAlmostEqual(self.m.state_doc(self.now)["gpus"][0]["live_hashrate"], 1.30e14)

    def test_disabled_card_shows_from_nvidia_smi(self):
        self.api.doc["gpu_devices"] = self.api.doc["gpu_devices"][1:]
        self.settings.mutate(lambda d: d["gpus"]["0000:01:00"].update(enabled=False))
        self.m.start()
        self.m.poll_once()
        g = self.m.state_doc(self.now)["gpus"][0]
        self.assertEqual((g["status"], g["mining"], g["temp_c"]), ("Disabled", False, 69.0))

    def test_live_power_applies_and_offsets_ask_for_a_restart(self):
        self.m.start()
        self.m.poll_once()
        r = self.m.apply_gpu("0000:01:00", {"power_w": 200, "core_offset": 300})
        self.assertEqual(r["applied_live"], ["power_w"])
        self.assertTrue(r["restart_required"])
        self.assertTrue(any("core offset" in x for x in r["restart_reasons"]))

    def test_adopts_a_running_srbminer(self):
        self.pids = [901]
        self.assertTrue(self.m.adopt())
        doc = self.m.state_doc(self.now)
        self.assertEqual(doc["miner"]["pid"], 901)
        self.assertEqual(doc["miner"]["uptime_s"], 825)

    def test_stop_resets_cards_through_nvidia_smi(self):
        self.m.start()
        self.m.poll_once()
        self.assertEqual(self.m.stop(), "stopped")
        self.assertIn("terminate", self.proc.calls)
        self.assertIn("0000:01:00", self.resets)
        self.assertIn("0000:10:00", self.resets)


class SrbApiTests(unittest.TestCase):
    def test_oc_uses_nvidia_smi_for_power_and_memory_lock(self):
        calls = []
        api = SrbApi(1, set_power=lambda p, w: calls.append(("pl", p, w)) or True,
                     lock_mem=lambda p, m: calls.append(("lmc", p, m)) or True)
        r = api.oc({"pci_id": "0000:01:00", "power_limit_w": 175, "mem_clock_mhz": 0, "fan_pct": 70})
        self.assertEqual(calls, [("pl", "0000:01:00", 175), ("lmc", "0000:01:00", 0)])
        self.assertEqual(r["unsupported"], ["fan_pct"])

    def test_a_failed_nvidia_smi_call_becomes_a_restart_item(self):
        api = SrbApi(1, set_power=lambda p, w: False, lock_mem=lambda p, m: True)
        self.assertEqual(api.oc({"pci_id": "x", "power_limit_w": 175})["unsupported"], ["power_limit_w"])


if __name__ == "__main__":
    unittest.main()
