"""Regression tests for the integration/hardening pass: poll-thread races against restart(), faulted recovery,
double-miner protection in start(), stop() killing the whole bzminer tree, applied_live accuracy, NaN/Infinity
rejection, guardian not blocking /api/state during a restart, and the HTTP handler (real sockets)."""
import http.client
import json
import logging
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

from guardian import Guardian  # noqa: E402
from miner import START_TIMEOUT_S, MinerError, validate_gpu_changes  # noqa: E402
from settings import Paths, SettingsError, validate  # noqa: E402
from test_guardian import FakeManager  # noqa: E402
from test_manager import Base, FakeProc  # noqa: E402

RANGES = {"core_offset": [-1000, 1000], "mem_offset": [-2000, 6000], "power_w": [175, 300]}


class RaceBase(Base):
    """Base with distinct pids per launch and an API hook that can run code in the middle of a poll."""

    def setUp(self):
        super().setUp()
        self.next_pid = 5000
        self.hook = None
        real_get = self.api.get

        def get(path):
            if self.hook and path == "/api/snapshot":
                hook, self.hook = self.hook, None
                hook()
            return real_get(path)
        self.api.get = get

    def _popen(self, args, **kw):
        self.popen_args = (args, kw)
        self.next_pid += 1
        self.proc = FakeProc(self.next_pid)
        self.pids = [self.proc.pid]
        return self.proc


class PollRaceTests(RaceBase):
    def test_restart_during_poll_does_not_fault_the_new_process(self):
        self.api.up = False
        self.m.start()
        old_pid = self.proc.pid
        self.now += START_TIMEOUT_S + 5          # the OLD process is past its start timeout
        self.hook = lambda: self.m.restart("test")  # ...but a restart lands while the poll's GET is in flight
        self.m.poll_once()
        doc = self.m.state_doc(self.now)
        self.assertNotEqual(doc["miner"]["pid"], old_pid)
        self.assertEqual(doc["miner"]["state"], "starting", "stale start_ts must not fault the new process")
        self.assertIsNone(doc["miner"]["last_exit"])

    def test_restart_during_poll_does_not_mark_new_process_mining(self):
        self.m.start()
        old_pid = self.proc.pid

        def swap():
            self.api.up = False   # stop() sees the API down -> no OC posts, no recursion
            self.m.restart("test")
            self.api.up = True    # the poll's own GET then answers (for the OLD process)
        self.hook = swap
        self.m.poll_once()
        doc = self.m.state_doc(self.now)
        self.assertNotEqual(doc["miner"]["pid"], old_pid)
        self.assertEqual(doc["miner"]["state"], "starting")

    def test_faulted_start_recovers_when_api_comes_up(self):
        self.api.up = False
        self.m.start()
        self.now += START_TIMEOUT_S + 1
        self.m.poll_once()
        self.assertEqual(self.m.state_doc()["miner"]["state"], "faulted")
        self.api.up = True
        self.m.poll_once()
        self.assertEqual(self.m.state_doc()["miner"]["state"], "mining")
        self.assertTrue(any("back to mining" in e["message"] for e in self.store.events(10)))

    def test_start_after_fault_clears_the_old_process_first(self):
        self.api.up = False
        self.m.start()
        old_pid = self.proc.pid
        self.now += START_TIMEOUT_S + 1
        self.m.poll_once()
        self.assertEqual(self.m.state_doc()["miner"]["state"], "faulted")
        st = self.m.start()  # must not 409: the faulted tree is stopped and a fresh one launched
        self.assertEqual(st, "starting")
        doc = self.m.state_doc(self.now)
        self.assertNotEqual(doc["miner"]["pid"], old_pid)
        self.assertIn((old_pid, True), self.kills)


class DoubleMinerTests(RaceBase):
    def test_start_adopts_a_running_bzminer_instead_of_launching_a_second(self):
        self.pids = [17332, 25416, 17748]
        self.assertEqual(self.m.start(), "mining")
        self.assertIsNone(self.proc, "Popen must not be called")
        doc = self.m.state_doc(self.now)
        self.assertTrue(doc["miner"]["adopted"])
        self.assertEqual(doc["miner"]["pid"], 17332)
        self.assertEqual(self.m.observe()["desired"], "mining")

    def test_start_kills_orphaned_bzminer_without_api(self):
        self.pids = [300, 301]
        self.api.up = False
        self.assertEqual(self.m.start(), "starting")
        self.assertIn((300, True), self.kills)
        self.assertIn((301, True), self.kills)
        self.assertIsNotNone(self.proc)
        self.assertTrue(any("orphaned" in e["message"] for e in self.store.events(10)))

    def test_stop_kills_every_survivor_even_without_parent_map(self):
        self.pids = [17332, 25416, 17748]
        self.m.adopt()
        self.m.stop()
        killed = {p for p, _ in self.kills}
        self.assertEqual(killed, {17332, 25416, 17748})
        self.assertEqual(self.pids, [])
        self.assertEqual(self.m.state_doc()["miner"]["state"], "stopped")

    def test_stop_of_launched_miner_kills_lingering_worker(self):
        self.m.start()
        self.m.poll_once()
        root = self.proc.pid
        self.pids = [root, root + 1]   # a worker the supervisor spawned
        self.m.stop()
        self.assertIn(root + 1, {p for p, _ in self.kills})
        self.assertEqual(self.pids, [])


class AppliedLiveTests(Base):
    def test_applied_live_lists_only_fields_sent_to_bzminer(self):
        self.pids = [1]
        self.m.adopt()
        res = self.m.apply_gpu("0000:01:00", {"core_offset": 300, "fan": {"mode": "target", "target_c": 65}})
        self.assertEqual(res["applied_live"], ["core_offset"])
        self.assertTrue(res["restart_required"])
        res = self.m.apply_gpu("0000:01:00", {"fan": {"mode": "target", "target_c": 60}})
        self.assertEqual(res["applied_live"], [])


class NanTests(unittest.TestCase):
    def test_gpu_changes_reject_non_finite(self):
        for bad in ({"power_w": float("nan")}, {"core_offset": float("inf")}, {"mem_offset": float("-inf")},
                    {"fan": {"mode": "fixed", "pct": float("nan")}}):
            with self.assertRaises(MinerError, msg=str(bad)):
                validate_gpu_changes(bad, RANGES)

    def test_settings_reject_non_finite_and_non_objects(self):
        with self.assertRaises(SettingsError):
            validate({"guardian": {"stall_seconds": float("nan")}})
        with self.assertRaises(SettingsError):
            validate({"external": {"dev_fee": float("inf")}})
        for bad in ({"safety": None}, {"pool": "stratum+tcp://x"}, {"guardian": []}, {"history": 5},
                    {"external": "x"}):
            with self.assertRaises(SettingsError, msg=str(bad)):
                validate(bad)
        with self.assertRaises(SettingsError):
            validate([1, 2])


class GuardianLockTests(unittest.TestCase):
    def test_doc_does_not_block_while_manager_restarts(self):
        settings = validate({})
        m = FakeManager()
        entered = threading.Event()
        release = threading.Event()

        def slow_restart(reason, source):
            entered.set()
            release.wait(5)
            m.restarts.append((reason, source))
        m.restart = slow_restart
        m.obs["process_alive"] = False
        m.obs["since"] = 0.0
        g = Guardian(m, lambda: settings, logging.getLogger("t"), clock=lambda: 10_000.0)
        t = threading.Thread(target=g.check, daemon=True)
        t.start()
        self.assertTrue(entered.wait(2), "restart never started")
        got = {}
        d = threading.Thread(target=lambda: got.update(g.doc()), daemon=True)
        d.start()
        d.join(1.0)
        release.set()
        t.join(5)
        self.assertFalse(d.is_alive(), "doc() blocked behind the restart")
        self.assertEqual(got.get("state"), "cooldown")
        self.assertEqual(got.get("restarts_last_hour"), 1)
        self.assertEqual(len(m.restarts), 1)

    def test_gave_up_still_marks_faulted_and_logs(self):
        settings = validate({})
        settings["guardian"]["max_restarts_per_hour"] = 0
        m = FakeManager()
        m.obs["process_alive"] = False
        g = Guardian(m, lambda: settings, logging.getLogger("t"), clock=lambda: 10_000.0)
        self.assertEqual(g.check(), "gave_up")
        self.assertEqual(g.state, "gave_up")
        self.assertEqual(len(m.faulted), 1)
        self.assertTrue(any(lvl == "error" for lvl, _, _ in m.events))
        self.assertEqual(m.restarts, [])


class HttpHandlerTests(unittest.TestCase):
    """The real Handler on a real socket with an App whose threads are never started (no bzminer, no nvidia-smi)."""

    @classmethod
    def setUpClass(cls):
        import server
        cls.dir = tempfile.mkdtemp(prefix="mc-http-")
        cls.paths = Paths(cls.dir)
        cls.paths.ensure()
        log = logging.getLogger("http-test")
        log.addHandler(logging.NullHandler())
        cls.app = server.App(0, cls.paths, log, no_autostart=True)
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

    def req(self, method, path, body=None, headers=None, conn=None, raw_body=None):
        c = conn or http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        h = {"Accept": "application/json"}
        data = None
        if raw_body is not None:
            data = raw_body
            h["Content-Type"] = "application/json"
        elif body is not None:
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        h.update(headers or {})
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        text = r.read().decode("utf-8", "replace")
        try:
            doc = json.loads(text)
        except ValueError:
            doc = text
        return r.status, doc

    def ctl(self, extra=None):
        h = {"X-Control": "1"}
        h.update(extra or {})
        return h

    def test_health_and_state(self):
        st, doc = self.req("GET", "/api/health")
        self.assertEqual(st, 200)
        self.assertTrue(doc["ok"])
        st, doc = self.req("GET", "/api/state")
        self.assertEqual(st, 200)
        for k in ("ts", "miner", "summary", "pool", "gpus", "guardian", "external", "earnings", "events"):
            self.assertIn(k, doc)
        self.assertEqual(doc["miner"]["state"], "stopped")

    def test_post_without_x_control_is_403_and_connection_stays_sane(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        st, doc = self.req("POST", "/api/settings", {"worker": "x" * 200}, conn=conn)
        self.assertEqual(st, 403)
        self.assertFalse(doc["ok"])
        # the unread body must not be parsed as the next request on this keep-alive connection
        st, doc = self.req("GET", "/api/health", conn=conn)
        self.assertEqual(st, 200)
        self.assertTrue(doc["ok"])
        self.assertEqual(self.app.settings.get()["worker"], "my-rig")

    def test_origin_check(self):
        st, _ = self.req("POST", "/api/guardian", {"enabled": True},
                         headers=self.ctl({"Origin": "http://evil.example"}))
        self.assertEqual(st, 403)
        st, _ = self.req("POST", "/api/guardian", {"enabled": True}, headers=self.ctl({"Origin": "null"}))
        self.assertEqual(st, 403)
        st, doc = self.req("POST", "/api/guardian", {"enabled": True},
                           headers=self.ctl({"Origin": f"http://localhost:{self.port}"}))
        self.assertEqual(st, 200)
        self.assertTrue(doc["ok"])
        st, doc = self.req("POST", "/api/guardian", {"enabled": True},
                           headers=self.ctl({"Origin": f"http://127.0.0.1:{self.port}/"}))
        self.assertEqual(st, 200)

    def test_bad_bodies(self):
        st, doc = self.req("POST", "/api/guardian", raw_body=b'{"enabled": NaN}', headers=self.ctl())
        self.assertEqual(st, 400)
        self.assertIn("NaN", doc["error"])
        st, doc = self.req("POST", "/api/settings", raw_body=b'{"guardian": {"stall_seconds": Infinity}}',
                           headers=self.ctl())
        self.assertEqual(st, 400)
        st, doc = self.req("POST", "/api/guardian", raw_body=b"[1,2]", headers=self.ctl())
        self.assertEqual(st, 400)
        st, doc = self.req("POST", "/api/guardian", raw_body=b"{not json", headers=self.ctl())
        self.assertEqual(st, 400)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.putrequest("POST", "/api/guardian")
        conn.putheader("X-Control", "1")
        conn.putheader("Content-Length", "abc")
        conn.endheaders()
        r = conn.getresponse()
        self.assertEqual(r.status, 400)
        r.read()
        conn.close()

    def test_query_params_validated(self):
        st, doc = self.req("GET", "/api/events?limit=abc")
        self.assertEqual(st, 400)
        st, doc = self.req("GET", "/api/log?lines=-5")
        self.assertEqual(st, 200)
        st, doc = self.req("GET", "/api/history?range=2h")
        self.assertEqual(st, 400)
        st, doc = self.req("GET", "/api/events?limit=2")
        self.assertEqual(st, 200)
        self.assertLessEqual(len(doc["events"]), 2)

    def test_static_traversal_rejected(self):
        for p in ("/../settings.json", "/%2e%2e/settings.json", "/..%5csettings.json", "/js/../../server.py",
                  "/c:/windows/win.ini"):
            st, _ = self.req("GET", p)
            self.assertEqual(st, 404, p)
        st, _ = self.req("GET", "/nope.js")
        self.assertEqual(st, 404)
        st, _ = self.req("GET", "/api/nope")
        self.assertEqual(st, 404)

    def test_gpu_path_with_literal_colon_reaches_apply(self):
        st, doc = self.req("POST", "/api/gpu/0000:01:00", {"power_w": 210}, headers=self.ctl())
        self.assertEqual(st, 200, doc)
        self.assertTrue(doc["ok"])
        self.assertEqual(self.app.settings.get()["gpus"]["0000:01:00"]["power_w"], 210)
        st, doc = self.req("POST", "/api/gpu/0000%3A01%3A00", {"power_w": 215}, headers=self.ctl())
        self.assertEqual(st, 200)
        self.assertEqual(self.app.settings.get()["gpus"]["0000:01:00"]["power_w"], 215)
        st, doc = self.req("POST", "/api/gpu/0000:01:00", {"power_w": 5000}, headers=self.ctl())
        self.assertEqual(st, 400)
        st, doc = self.req("POST", "/api/gpu/0000:01:00", {"fan": {"mode": "fixed", "pct": 120}}, headers=self.ctl())
        self.assertEqual(st, 400)
        st, doc = self.req("POST", "/api/gpu/zz:zz", {"power_w": 200}, headers=self.ctl())
        self.assertEqual(st, 404)
        st, doc = self.req("POST", "/api/gpu/0000:01:00/reset/extra", {}, headers=self.ctl())
        self.assertEqual(st, 404)

    def test_profiles_are_normalised(self):
        body = {"name": "Test", "gpus": {"00000000:01:00.0": {"power_w": 180, "enabled": False, "label": "x"}}}
        st, doc = self.req("POST", "/api/profiles", body, headers=self.ctl())
        self.assertEqual(st, 200, doc)
        self.assertEqual(doc["profiles"]["Test"], {"0000:01:00": {"power_w": 180}})
        st, doc = self.req("POST", "/api/profiles", {"name": "Bad", "gpus": {"../x": {"power_w": 180}}},
                           headers=self.ctl())
        self.assertEqual(st, 400)
        st, doc = self.req("POST", "/api/profiles", {"name": "Bad", "gpus": {"0000:01:00": {"enabled": True}}},
                           headers=self.ctl())
        self.assertEqual(st, 400)
        st, doc = self.req("POST", "/api/profiles/delete", {"name": "Quiet"}, headers=self.ctl())
        self.assertEqual(st, 400)
        st, doc = self.req("POST", "/api/profiles/delete", {"name": "Test"}, headers=self.ctl())
        self.assertEqual(st, 200)
        self.assertNotIn("Test", doc["profiles"])

    def test_settings_patch_rejects_unknown_and_bad_shapes(self):
        st, doc = self.req("POST", "/api/settings", {"gpus": {}}, headers=self.ctl())
        self.assertEqual(st, 400)
        st, doc = self.req("POST", "/api/settings", {"safety": None}, headers=self.ctl())
        self.assertEqual(st, 400)
        st, doc = self.req("POST", "/api/settings", {"pool": "x"}, headers=self.ctl())
        self.assertEqual(st, 400)
        st, doc = self.req("POST", "/api/settings", {"guardian": {"stall_seconds": 150}}, headers=self.ctl())
        self.assertEqual(st, 200)
        self.assertEqual(self.app.settings.get()["guardian"]["stall_seconds"], 150)


if __name__ == "__main__":
    unittest.main()
