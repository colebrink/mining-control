"""AI mode tests: pause mining + load the model, resume mining when idle or switched off, never fight the miner."""
import copy
import logging
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import ai as aimod  # noqa: E402
from ai import AIMode  # noqa: E402
from settings import DEFAULTS  # noqa: E402

MODEL = DEFAULTS["ai"]["model"]
NL = chr(10)


class FakeSettings:
    def __init__(self):
        self.d = copy.deepcopy(DEFAULTS)

    def get(self):
        return self.d

    def mutate(self, fn):
        fn(self.d)


class FakeManager:
    def __init__(self, mining=True):
        self.running = mining
        self.desired = "mining" if mining else "stopped"
        self.observe_only = False
        self.calls = []

    def stop(self, source="user"):
        self.calls.append("stop")
        self.running, self.desired = False, "stopped"

    def start(self, source="user"):
        self.calls.append("start")
        self.running, self.desired = True, "mining"


class FakeOllama:
    """Answers the few Ollama / Open WebUI endpoints AIMode uses."""
    def __init__(self, up=True, webui=True):
        self.up, self.webui, self.loaded, self.images = up, webui, False, True
        self.image_busy, self.image_end = False, 0.0
        self.posts = []

    def __call__(self, url, body=None, timeout=5.0):
        if ":7861/" in url:
            if not self.images:
                raise OSError("down")
            if url.endswith("/status"):
                return {"busy": self.image_busy, "last_job_end": self.image_end, "now": 10_000.0}
            return {"ok": True}
        if url.endswith("/health"):
            if not self.webui:
                raise OSError("down")
            return {"status": True}
        if not self.up:
            raise OSError("ollama down")
        if url.endswith("/api/version"):
            return {"version": "0.40.13"}
        if url.endswith("/api/ps"):
            return {"models": [{"name": MODEL, "expires_at": "2026-11-02T13:00:00"}] if self.loaded else []}
        if url.endswith("/api/generate"):
            self.posts.append(body)
            self.loaded = body.get("keep_alive") != 0
            return {"done": True}
        raise AssertionError(url)


class Base(unittest.TestCase):
    def make(self, mining=True, up=True, webui=True):
        self.s = FakeSettings()
        self.s.d.setdefault("gaming", {})["afterburner_exe"] = ""   # never touch the real Afterburner profiles
        self.m = FakeManager(mining)
        self.o = FakeOllama(up, webui)
        self.events, self.spawned = [], []

        def popen(args, **kw):
            self.spawned.append(args)
            if args[-1] == "serve":
                self.o.up = True
            return None
        self.ran = []

        def run(args, **kw):           # nvidia-smi stand-in: never touch the real GPUs in tests
            self.ran.append(args)
            class R:
                stdout = "NVIDIA GeForce RTX 5070, 14001, 14001\nNVIDIA GeForce RTX 3060, 405, 7501\n"
            return R()
        self.ai = AIMode(self.m, self.s, logging.getLogger("t"), lambda lvl, src, msg: self.events.append(msg),
                         http=self.o, popen=popen, sleep=lambda s: None, run=run)

    def on(self):
        self.ai.set_active(True)
        self.ai_thread_join()

    def ai_thread_join(self):
        import threading
        for t in threading.enumerate():
            if t.name == "ai-up":
                t.join(5)


class AIModeTests(Base):
    def test_on_stops_mining_and_loads_the_model_on_the_gpus(self):
        self.make(mining=True)
        self.on()
        self.assertEqual(self.m.calls, ["stop"])
        self.assertTrue(self.s.d["ai"]["active"])
        self.assertTrue(self.s.d["ai"]["resume_mining"])
        self.assertEqual(self.ai.phase, "ready")
        load = self.o.posts[-1]
        self.assertEqual(load["options"]["num_gpu"], 999)
        self.assertEqual(load["options"]["num_ctx"], 65536)
        self.assertEqual(load["keep_alive"], "30m")

    def test_off_unloads_and_resumes_mining(self):
        self.make(mining=True)
        self.on()
        self.ai.set_active(False)
        self.assertEqual(self.o.posts[-1], {"model": MODEL, "keep_alive": 0})
        self.assertEqual(self.m.calls, ["stop", "start"])
        self.assertFalse(self.s.d["ai"]["active"])
        self.assertEqual(self.ai.phase, "off")

    def test_off_does_not_start_mining_if_it_wasnt_mining_before(self):
        self.make(mining=False)
        self.on()
        self.ai.set_active(False)
        self.assertEqual(self.m.calls, [])

    def test_idle_unload_resumes_mining_after_two_misses(self):
        self.make(mining=True)
        self.on()
        self.o.loaded = False            # Ollama's keep_alive expired
        self.ai.tick()
        self.assertTrue(self.s.d["ai"]["active"])   # one miss isn't enough
        self.ai.tick()
        self.assertFalse(self.s.d["ai"]["active"])
        self.assertEqual(self.m.calls, ["stop", "start"])

    def test_image_generation_unloading_the_model_is_not_idle(self):
        self.make(mining=True)
        self.on()
        self.o.loaded = False            # the image shim unloaded the chat model
        self.o.image_busy = True
        self.ai.tick(); self.ai.tick(); self.ai.tick()
        self.assertTrue(self.s.d["ai"]["active"])
        self.o.image_busy, self.o.image_end = False, 10_000.0 - 60   # finished a minute ago
        self.ai.tick(); self.ai.tick(); self.ai.tick()
        self.assertTrue(self.s.d["ai"]["active"])
        self.assertEqual(self.m.calls, ["stop"])
        self.o.image_end = 10_000.0 - 31 * 60                       # last image 31 min ago: really idle
        self.ai.tick(); self.ai.tick()
        self.assertFalse(self.s.d["ai"]["active"])
        self.assertEqual(self.m.calls, ["stop", "start"])

    def test_a_loaded_model_keeps_ai_mode_on(self):
        self.make(mining=True)
        self.on()
        for _ in range(5):
            self.ai.tick()
        self.assertTrue(self.s.d["ai"]["active"])
        self.assertEqual(self.m.calls, ["stop"])

    def test_starts_ollama_and_webui_when_down(self):
        self.make(mining=False, up=False, webui=False)
        self.s.d["ai"]["webui_bat"] = __file__   # any existing file
        self.on()
        spawned = [a for a in self.spawned if not a[-1].startswith("-Profile")]   # Afterburner stock profile first
        self.assertEqual(spawned[0][-1], "serve")
        self.assertEqual(spawned[1][:2], ["cmd.exe", "/c"])
        self.assertEqual(self.ai.phase, "ready")

    def test_manual_mining_start_ends_ai_mode_and_frees_the_vram(self):
        self.make(mining=True)
        self.on()
        self.m.start()                   # Start pressed by hand
        self.ai.tick()
        self.assertFalse(self.s.d["ai"]["active"])
        self.assertEqual(self.o.posts[-1], {"model": MODEL, "keep_alive": 0})
        self.assertEqual(self.m.calls, ["stop", "start"])   # no second start from AI mode

    def test_load_failure_reports_an_error(self):
        self.make(mining=True)

        def boom(url, body=None, timeout=5.0):
            if url.endswith("/api/generate"):
                raise OSError("out of memory")
            return FakeOllama.__call__(self.o, url, body, timeout)
        self.ai.http = boom
        self.on()
        self.assertEqual(self.ai.phase, "error")
        self.assertIn("out of memory", self.ai.message)

    def test_observe_mode_refuses(self):
        self.make()
        self.m.observe_only = True
        with self.assertRaises(RuntimeError):
            self.ai.set_active(True)

    def test_starts_image_generation_when_its_down(self):
        self.make(mining=False)
        self.o.images = False
        self.s.d["ai"]["comfy_bat"] = __file__
        self.on()
        self.assertTrue(any(a[:2] == ["cmd.exe", "/c"] and a[-1] == __file__ for a in self.spawned))

    def test_no_image_launch_when_not_installed(self):
        self.make(mining=False)
        self.o.images = False
        self.s.d["ai"]["comfy_bat"] = ""
        self.on()
        self.assertFalse(any(a[-1] == "" for a in self.spawned))

    def test_doc_shape(self):
        self.make(mining=False)
        d = self.ai.doc()
        for k in ("active", "phase", "model", "loaded", "idle_min", "webui_port", "phone_port", "resume_mining"):
            self.assertIn(k, d)

    def test_check_interval_constant(self):
        self.assertGreaterEqual(aimod.CHECK_S * aimod.MISSES_TO_RESUME, 20)


class RebootTests(Base):
    def test_reboot_with_ai_on_brings_ollama_and_the_model_back(self):
        self.make(mining=False, up=False)
        self.s.d["ai"]["active"] = True
        self.ai.phase = "ready"          # what __init__ assumes when AI mode was on
        self.ai.start()
        try:
            self.ai_thread_join()
            self.assertIn("serve", [a[-1] for a in self.spawned])
            self.assertTrue(self.o.loaded)
            self.assertEqual(self.ai.phase, "ready")
        finally:
            self.ai.stop()

    def test_service_restart_with_ollama_up_does_not_reload(self):
        self.make(mining=False, up=True)
        self.s.d["ai"]["active"] = True
        self.ai.phase = "ready"
        self.ai.start()
        try:
            self.ai_thread_join()
            self.assertNotIn("serve", [a[-1] for a in self.spawned])
            self.assertEqual(self.o.posts, [])
        finally:
            self.ai.stop()


class StockClockTests(Base):
    def test_on_puts_gpus_at_stock_before_loading(self):
        self.make(mining=True)
        self.s.d.setdefault("gaming", {})["afterburner_exe"] = os.path.abspath(__file__)   # any existing file
        self.on()
        self.assertIn([self.s.d["gaming"]["afterburner_exe"], f"-Profile{aimod.STOCK_PROFILE}"], self.spawned)
        self.assertIn(["nvidia-smi", "-rgc"], self.ran)
        self.assertIn(["nvidia-smi", "-rmc"], self.ran)
        self.assertTrue(any("stock clocks" in e for e in self.events))
        self.assertEqual(self.ai.phase, "ready")

    def test_still_overclocked_is_reported_not_fatal(self):
        self.make(mining=False)

        def run(args, **kw):
            class R:
                stdout = "NVIDIA GeForce RTX 5070, 14501, 14001\n"
            return R()
        self.ai.run = run
        self.assertFalse(self.ai.stock_clocks())
        self.assertTrue(any("still overclocked" in e for e in self.events))
        self.on()
        self.assertEqual(self.ai.phase, "ready")


class MiningClockTests(Base):
    """After the AI, Afterburner holds the offsets and the miner's own are ignored until a reboot: the mining core
    offsets go back on through Afterburner Profile 4 (2026-11-21: 178 -> 192.5 TH/s)."""
    def setUp(self):
        import tempfile
        self.make(mining=True)
        self.dir = tempfile.mkdtemp()
        os.mkdir(os.path.join(self.dir, "Profiles"))
        self.exe = os.path.join(self.dir, "MSIAfterburner.exe")
        open(self.exe, "w").close()
        self.f5070 = os.path.join(self.dir, "Profiles", "VEN_10DE&DEV_2F04&SUBSYS_417E1458&REV_A1&BUS_1&DEV_0&FN_0.cfg")
        self.f3060 = os.path.join(self.dir, "Profiles", "VEN_10DE&DEV_2487&SUBSYS_13A7196E&REV_A1&BUS_16&DEV_0&FN_0.cfg")
        for f in (self.f5070, self.f3060):
            with open(f, "w") as h:
                h.write(NL.join(["[Profile1]", "Format=2", "CoreClkBoost=250000", "[Profile4]", "Format=2",
                                 "CoreClkBoost=1000", ""]))
        self.s.d["gaming"]["afterburner_exe"] = self.exe
        self.s.d["gpus"] = {"0000:01:00": {"enabled": True, "core_offset": 275},
                            "0000:10:00": {"enabled": True, "core_offset": 225}}

    def read(self, f):
        with open(f) as h:
            return h.read()

    def applied(self):
        return [a for a in self.spawned if a[-1] == f"-Profile{aimod.MINING_PROFILE}"]

    def test_off_restores_the_mining_offsets_through_afterburner(self):
        self.on()
        self.assertTrue(self.s.d["ai"]["clocks_pending"])
        self.ai.set_active(False)
        self.assertEqual(len(self.applied()), 1)
        self.assertIn(NL.join(["[Profile4]", "Format=2", "CoreClkBoost=275000", ""]), self.read(self.f5070))
        self.assertIn(NL.join(["[Profile4]", "Format=2", "CoreClkBoost=225000", ""]), self.read(self.f3060))
        self.assertEqual(self.read(self.f5070).count("[Profile4]"), 1)          # replaced, not duplicated
        self.assertIn("CoreClkBoost=250000", self.read(self.f5070))             # gaming profile untouched
        self.assertFalse(self.s.d["ai"]["clocks_pending"])
        # stock first (for the AI), mining profile after
        order = [a[-1] for a in self.spawned if a[-1].startswith("-Profile")]
        self.assertEqual(order, [f"-Profile{aimod.STOCK_PROFILE}", f"-Profile{aimod.MINING_PROFILE}"])

    def test_manual_start_during_ai_restores_them(self):
        self.on()
        self.m.start()
        self.ai.tick()
        self.assertFalse(self.s.d["ai"]["active"])
        self.assertEqual(len(self.applied()), 1)

    def test_started_later_still_restores_them_once(self):
        self.make(mining=False)
        self.s.d["gaming"]["afterburner_exe"] = self.exe
        self.s.d["gpus"] = {"0000:01:00": {"enabled": True, "core_offset": 275}}
        self.on()
        self.ai.set_active(False)              # wasn't mining: nothing to restore yet
        self.assertEqual(self.applied(), [])
        self.assertTrue(self.s.d["ai"]["clocks_pending"])
        self.ai.tick()
        self.assertEqual(self.applied(), [])   # still not mining
        self.m.start()                         # Start pressed an hour later
        self.ai.tick(); self.ai.tick()
        self.assertEqual(len(self.applied()), 1)
        self.assertNotIn("[Profile4]", self.read(self.f3060))   # the 3060 isn't mining: Afterburner leaves it alone

    def test_failure_warns_once(self):
        self.s.d["ai"]["clocks_pending"] = True
        self.ai.popen = lambda *a, **k: (_ for _ in ()).throw(OSError("access denied"))
        self.ai.tick(); self.ai.tick(); self.ai.tick()
        self.assertEqual(sum("couldn't restore the mining clocks" in e for e in self.events), 1)
        self.assertFalse(self.s.d["ai"]["clocks_pending"])

    def test_no_afterburner_no_harm(self):
        self.s.d["gaming"]["afterburner_exe"] = ""
        self.assertFalse(self.ai.mining_clocks())

    def test_uptime_reads(self):
        self.assertGreater(aimod._uptime_s(), 0)


if __name__ == "__main__":
    unittest.main()
