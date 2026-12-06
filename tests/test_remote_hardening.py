"""Adversarial review of the phone-access code (SPEC-PHONE.md): damaged sessions.json, bounded memory, no PBKDF2 on
malformed PINs, enable/disable races and rollback, no-LAN-IP handling + boot retry, exclusive port binding, socket
timeout on the LAN listener, netsh argument validation, and the handler's shell gate / Host check / settings redaction.
Nothing here touches netsh, the miner or the live server: fake runner, dry-run, 127.0.0.1:<free port>."""
import http.client
import json
import logging
import os
import shutil
import socket
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
import sys  # noqa: E402
sys.path.insert(0, os.path.dirname(HERE))

import remote  # noqa: E402
from remote import (MAX_SESSIONS, NO_LAN_IP_MSG, PHONE_SOCKET_TIMEOUT_S, RATE_LIMIT_MAX_KEYS, RateLimiter,  # noqa: E402
                    RemoteError, RemoteManager, SessionStore, firewall_add_cmd, usable_lan_ip)
from settings import Paths, SettingsError, validate  # noqa: E402
from test_remote import Clock, FakeNetsh, ManagerBase  # noqa: E402


class SessionHardeningTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="mc-sess-h-")
        self.path = os.path.join(self.dir, "sessions.json")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_damaged_entries_never_crash_the_server(self):
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump({"sessions": {"a": {"expires": "abc"}, "b": {"expires": None}, "c": {}, "d": "junk",
                                    "e": {"expires": float("nan")}, "ok": {"expires": 1e12}}}, f)
        st = SessionStore(self.path, hours=1, clock=Clock())
        self.assertEqual(st.count(), 1, "only the well-formed live entry survives")

    def test_session_count_is_capped_oldest_dropped(self):
        clk = Clock()
        st = SessionStore(self.path, hours=720, clock=clk)
        toks = []
        for i in range(MAX_SESSIONS + 5):
            clk.t += 1
            toks.append(st.create(f"10.0.0.{i % 250}"))
        self.assertEqual(st.count(), MAX_SESSIONS)
        for t in toks[:5]:
            self.assertFalse(st.valid(t), "oldest sessions were dropped")
        for t in toks[5:]:
            self.assertTrue(st.valid(t))
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual(len(json.load(f)["sessions"]), MAX_SESSIONS)

    def test_persisted_format_holds_only_digests(self):
        st = SessionStore(self.path, hours=1, clock=Clock())
        tok = st.create("10.0.0.9", "Mozilla/5.0 (Linux; Android 16; SM-S948B)")
        with open(self.path, encoding="utf-8") as f:
            doc = json.load(f)
        self.assertEqual(list(doc), ["sessions"])
        (key, entry), = doc["sessions"].items()
        self.assertEqual(len(key), 64, "sha256 hex digest")
        self.assertNotIn(tok, json.dumps(doc))
        self.assertEqual(set(entry), {"created", "expires", "ip", "ua"})


class RateLimiterBoundTests(unittest.TestCase):
    def test_table_is_bounded_and_keeps_the_worst_offenders(self):
        clk = Clock()
        rl = RateLimiter(clock=clk)
        for _ in range(5):
            rl.record_failure("victim")
        for i in range(3000):  # a LAN client cycling source addresses
            rl.record_failure(f"10.9.{i // 250}.{i % 250}")
        self.assertLessEqual(rl.size(), RATE_LIMIT_MAX_KEYS + 1)
        self.assertTrue(rl.blocked("victim"), "the key with 5 fails is kept over single-fail keys")
        clk.t += 601
        rl.record_failure("x")
        self.assertEqual(rl.size(), 1, "everything aged out is dropped in one sweep")


class PinAndTokenTests(unittest.TestCase):
    def test_usable_lan_ip(self):
        for bad in ("127.0.0.1", "169.254.7.7", "0.0.0.0", "224.0.0.1", "", None, "::1", "abc", "192.168.1"):
            self.assertFalse(usable_lan_ip(bad), repr(bad))
        for ok in ("192.168.1.42", "10.0.0.7", "172.16.5.5"):
            self.assertTrue(usable_lan_ip(ok), ok)

    def test_widget_token_is_long_and_random(self):
        toks = {remote.make_widget_token() for _ in range(50)}
        self.assertEqual(len(toks), 50)
        for t in toks:
            self.assertGreaterEqual(len(t), 32, "at least 192 bits, URL-safe")
            self.assertRegex(t, r"^[A-Za-z0-9_-]+$")

    def test_firewall_cmd_rejects_bad_ports(self):
        for bad in (0, -1, 65536, "4101", 4101.0, True, None):
            with self.assertRaises((ValueError, TypeError), msg=repr(bad)):
                firewall_add_cmd(bad)
        self.assertIn("localport=65535", firewall_add_cmd(65535))

    def test_settings_bind_must_be_ipv4(self):
        self.assertEqual(validate({"remote": {"bind": " 192.168.1.9 "}})["remote"]["bind"], "192.168.1.9")
        self.assertEqual(validate({"remote": {"bind": ""}})["remote"]["bind"], "")
        for bad in ("evil.example", "0.0.0.0 && whoami", "::1", "192.168.1", "192.168.1.9:4101"):
            with self.assertRaises(SettingsError, msg=bad):
                validate({"remote": {"bind": bad}})

    def test_port_override_validation(self):
        d = tempfile.mkdtemp(prefix="mc-po-")
        try:
            paths = Paths(d)
            paths.ensure()
            from settings import Settings
            from store import Store
            log = logging.getLogger("po")
            log.addHandler(logging.NullHandler())
            s = Settings(paths.settings, log)
            s.load()
            store = Store(paths.history_db)
            try:
                for bad in (70000, -1, "abc"):
                    with self.assertRaises(ValueError, msg=repr(bad)):
                        RemoteManager(s, store, paths, log, lambda: None, runner=FakeNetsh(),
                                      bind_override="127.0.0.1", port_override=bad, dry_run=True)
                rm = RemoteManager(s, store, paths, log, lambda: None, runner=FakeNetsh(),
                                   bind_override="127.0.0.1", port_override=0, dry_run=True)
                self.assertEqual(rm.bind_address(), ("127.0.0.1", 0))
            finally:
                store.close()
        finally:
            shutil.rmtree(d, ignore_errors=True)


class ManagerHardeningTests(ManagerBase):
    def make(self, **kw):
        kw.setdefault("runner", self.netsh)
        kw.setdefault("bind_override", "127.0.0.1")
        kw.setdefault("port_override", 0)
        kw.setdefault("dry_run", False)
        kw.setdefault("clock", self.clock)
        app = self.server.App(0, self.paths, self.log, no_autostart=True)
        self.addCleanup(app.store.close)
        handler = self.server.make_handler(app)
        rm = RemoteManager(self.settings, self.store, self.paths, self.log, lambda: handler, **kw)
        self.addCleanup(rm.shutdown)
        return rm

    def test_malformed_pin_is_refused_without_hashing(self):
        rm = self.make()
        rm.set_pin("1234")
        with mock.patch.object(remote, "hash_pin", side_effect=AssertionError("PBKDF2 must not run")):
            for bad in ("x" * 100_000, "12", "abcd", None, 1234, "1234 "):
                rm.limiter.reset("10.0.0.4")
                st, doc, cookie = rm.login(bad, "10.0.0.4")
                self.assertEqual(st, 401, repr(bad))
                self.assertIsNone(cookie)
            rm.limiter.reset("10.0.0.4")
            for _ in range(5):
                rm.login("abcd", "10.0.0.4")
        self.assertTrue(rm.limiter.blocked("10.0.0.4"), "malformed attempts still count against the limit")

    def test_no_lan_ip_is_a_clear_error_and_writes_nothing(self):
        with mock.patch.object(remote, "detect_lan_ip", return_value=""):
            rm = self.make(bind_override=None)
            rm.bind_override = None  # ignore any CONTROL_REMOTE_BIND in the environment
            rm.set_pin("1234")
            with self.assertRaises(RemoteError) as cm:
                rm.set_enabled(True)
            self.assertEqual(str(cm.exception), NO_LAN_IP_MSG)
            self.assertFalse(rm.listening)
            self.assertFalse(self.settings.get()["remote"]["enabled"])
            self.assertEqual(self.netsh.calls, [])
            doc = rm.status_doc()
            self.assertEqual(doc["url"], "")
            self.assertEqual(doc["widget_url"], "")
            self.assertEqual(doc["lan_ip"], "")
            self.assertEqual(doc["port"], 0)
            self.assertIn("no LAN IPv4", doc["error"])
            # boot with enabled=True and no network: no listener, a warning event, a retry scheduled
            self.settings.mutate(lambda d: d["remote"].__setitem__("enabled", True))
            rm.BOOT_RETRY_S = 0.05
            rm.boot()
            self.assertFalse(rm.listening)
            self.assertIsNotNone(rm._retry_timer)
            msgs = [e["message"] for e in self.store.events(20)]
            self.assertTrue(any("waiting for the network" in m for m in msgs), msgs)
        # the network comes up: the retry brings the listener up (real detect_lan_ip is patched to loopback-free
        # 127.0.0.1 via the override so no LAN bind happens in the test)
        rm.bind_override = "127.0.0.1"
        deadline = time.time() + 3
        while not rm.listening and time.time() < deadline:
            time.sleep(0.02)
        self.assertTrue(rm.listening, "listener started once an address was available")
        msgs = [e["message"] for e in self.store.events(20)]
        self.assertTrue(any("phone listener started" in m for m in msgs), msgs)
        rm.shutdown()
        self.assertFalse(rm.listening)
        self.assertIsNone(rm._retry_timer)

    def test_boot_retry_gives_up(self):
        with mock.patch.object(remote, "detect_lan_ip", return_value=""):
            rm = self.make(bind_override=None, dry_run=True)
            rm.bind_override = None
            rm.set_pin("1234")
            self.settings.mutate(lambda d: d["remote"].__setitem__("enabled", True))
            rm.BOOT_RETRY_S = 0.01
            rm.BOOT_RETRIES = 2
            rm.boot()
            deadline = time.time() + 3
            while rm._retry_timer is not None and time.time() < deadline:
                time.sleep(0.01)
            self.assertIsNone(rm._retry_timer)
            self.assertFalse(rm.listening)
            msgs = [e["message"] for e in self.store.events(20)]
            self.assertTrue(any("gave up" in m for m in msgs), msgs)

    def test_bind_failure_rolls_enabled_back(self):
        rm = self.make(bind_override="203.0.113.1")  # TEST-NET-3: never a local address -> WSAEADDRNOTAVAIL
        rm.set_pin("1234")
        with self.assertRaises(OSError):
            rm.set_enabled(True)
        self.assertFalse(rm.listening)
        self.assertFalse(self.settings.get()["remote"]["enabled"], "flag rolled back so boot will not retry a dead bind")
        self.assertEqual([c[3] for c in self.netsh.calls], [], "no firewall rule for a listener that is not there")
        msgs = [e["message"] for e in self.store.events(20)]
        self.assertTrue(any("NOT enabled" in m for m in msgs), msgs)

    def test_port_in_use_is_refused_not_silently_shared(self):
        rm = self.make(dry_run=True)
        rm.set_pin("1234")
        rm.set_enabled(True)
        port = rm.bound[1]
        # a plain HTTPServer sets SO_REUSEADDR, which on Windows would normally steal a listening port
        with self.assertRaises(OSError):
            ThreadingHTTPServer(("127.0.0.1", port), self.server.Handler).server_close()
        rm2 = self.make(dry_run=True, port_override=port)
        with self.assertRaises(OSError):
            rm2.start_listener()
        self.assertTrue(rm.listening)
        rm.set_enabled(False)

    def test_phone_handler_has_socket_timeout_loopback_does_not(self):
        rm = self.make(dry_run=True)
        rm.set_pin("1234")
        rm.set_enabled(True)
        try:
            cls = rm._httpd.RequestHandlerClass
            self.assertEqual(cls.timeout, PHONE_SOCKET_TIMEOUT_S)
            self.assertIsNone(self.server.Handler.timeout, "loopback handler unchanged")
            self.assertFalse(type(rm._httpd).allow_reuse_address)
            self.assertTrue(rm._httpd.phone)
        finally:
            rm.set_enabled(False)

    def test_concurrent_toggles_never_disagree(self):
        rm = self.make(dry_run=True)
        rm.set_pin("1234")
        errors = []

        def worker(seed):
            for i in range(12):
                try:
                    rm.set_enabled((i + seed) % 2 == 0)
                except Exception as e:  # pragma: no cover - would be a bug
                    errors.append(e)
        threads = [threading.Thread(target=worker, args=(s,)) for s in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(20)
        self.assertEqual(errors, [])
        self.assertEqual(self.settings.get()["remote"]["enabled"], rm.listening,
                         "settings flag and listener must agree after overlapping toggles")
        rm.set_enabled(False)
        self.assertFalse(rm.listening)

    def test_set_pin_while_enabled_keeps_listener_and_signs_phones_out(self):
        rm = self.make(dry_run=True)
        rm.set_pin("1234")
        rm.set_enabled(True)
        try:
            st, doc, cookie = rm.login("1234", "10.0.0.2")
            self.assertEqual(st, 200)
            tok = cookie.split(";")[0].split("=", 1)[1]
            self.assertTrue(rm.session_ok(f"mc_session={tok}"))
            rm.set_pin("4321")
            self.assertTrue(rm.listening)
            self.assertFalse(rm.session_ok(f"mc_session={tok}"), "new PIN revokes every phone session")
            self.assertEqual(rm.login("1234", "10.0.0.2")[0], 401)
            self.assertEqual(rm.login("4321", "10.0.0.2")[0], 200)
        finally:
            rm.set_enabled(False)


class PhoneHttpHardeningTests(unittest.TestCase):
    """Real Handler on the loopback socket + the phone listener on 127.0.0.1:<free>."""

    @classmethod
    def setUpClass(cls):
        import server
        cls.dir = tempfile.mkdtemp(prefix="mc-phone-h-")
        cls.paths = Paths(cls.dir)
        cls.paths.ensure()
        log = logging.getLogger("phone-h-test")
        log.addHandler(logging.NullHandler())
        cls.app = server.App(0, cls.paths, log, no_autostart=True, remote_bind="127.0.0.1", remote_port=0,
                             no_netsh=True)
        cls.app.remote.runner = FakeNetsh()
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(cls.app))
        cls.httpd.daemon_threads = True
        cls.port = cls.httpd.server_address[1]
        cls.app.port = cls.port
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        cls.thread.start()
        cls.app.remote.set_pin("2468")
        cls.app.remote.set_enabled(True)
        cls.pport = cls.app.remote.bound[1]

    @classmethod
    def tearDownClass(cls):
        cls.app.remote.set_enabled(False)
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.app.store.close()
        shutil.rmtree(cls.dir, ignore_errors=True)

    def setUp(self):
        self.app.remote.limiter.reset("127.0.0.1")

    def req(self, port, method, path, body=None, headers=None, host=None):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        h = {"Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        h.update(headers or {})
        if host is not None:
            h["Host"] = host
            c.putrequest(method, path, skip_host=True)
            for k, v in h.items():
                c.putheader(k, v)
            if data is not None:
                c.putheader("Content-Length", str(len(data)))
            c.endheaders(data)
        else:
            c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        text = r.read().decode("utf-8", "replace")
        try:
            doc = json.loads(text)
        except ValueError:
            doc = text
        hdrs = {k.lower(): v for k, v in r.getheaders()}
        c.close()
        return r.status, doc, hdrs

    def cookie(self):
        st, doc, h = self.req(self.pport, "POST", "/api/login", {"pin": "2468"}, {"X-Control": "1"})
        self.assertEqual(st, 200, doc)
        return h["set-cookie"].split(";")[0]

    def test_shell_gate_covers_every_spelling_of_index(self):
        for p in ("/", "/index.html", "/./index.html", "/index.html/", "/%69ndex.html", "//index.html",
                  "/js/../index.html", "/index.html?x=1"):
            st, doc, h = self.req(self.pport, "GET", p)
            self.assertEqual(st, 302, p)
            self.assertEqual(h.get("location"), "/login", p)
        cookie = self.cookie()
        for p in ("/", "/./index.html"):
            st, doc, h = self.req(self.pport, "GET", p, headers={"Cookie": cookie})
            self.assertEqual(st, 200, p)
            self.assertIn("text/html", h.get("content-type", ""))
        # loopback: never gated
        st, doc, h = self.req(self.port, "GET", "/./index.html")
        self.assertEqual(st, 200)
        # public assets stay public on the phone listener (the login page needs them)
        st, doc, h = self.req(self.pport, "GET", "/login.js")
        self.assertEqual(st, 200)

    def test_phone_post_requires_a_host_that_is_this_machine(self):
        st, doc, h = self.req(self.pport, "POST", "/api/login", {"pin": "2468"}, {"X-Control": "1"},
                              host="evil.example")
        self.assertEqual(st, 403, "DNS-rebinding style Host is refused for mutations")
        self.assertIn("host not allowed", doc["error"])
        st, doc, h = self.req(self.pport, "POST", "/api/login", {"pin": "2468"},
                              {"X-Control": "1", "Origin": "http://evil.example"}, host="evil.example")
        self.assertEqual(st, 403, "matching Origin does not rescue a foreign Host")
        st, doc, h = self.req(self.pport, "POST", "/api/login", {"pin": "2468"}, {"X-Control": "1"}, host="")
        self.assertEqual(st, 403, "empty Host")
        for good in (f"127.0.0.1:{self.pport}", "127.0.0.1", socket.gethostname().lower() + f":{self.pport}",
                     socket.gethostname().upper() + ".local"):
            self.app.remote.limiter.reset("127.0.0.1")
            st, doc, h = self.req(self.pport, "POST", "/api/login", {"pin": "2468"}, {"X-Control": "1"}, host=good)
            self.assertEqual(st, 200, good)
        # reads are not Host-gated (nothing to gain: sessions are cookie-bound to the real host)
        st, doc, h = self.req(self.pport, "GET", "/login", host="evil.example")
        self.assertEqual(st, 200)
        # the loopback listener is unchanged: any Host, no phone rules
        st, doc, h = self.req(self.port, "POST", "/api/guardian", {"enabled": True}, {"X-Control": "1"},
                              host="whatever.example")
        self.assertEqual(st, 200, doc)

    def test_settings_never_expose_the_pin_hash(self):
        st, doc, h = self.req(self.port, "GET", "/api/settings")
        self.assertEqual(st, 200)
        self.assertNotIn("pin_hash", doc["remote"])
        self.assertNotIn("pin_salt", doc["remote"])
        self.assertIn("enabled", doc["remote"])
        st, doc, h = self.req(self.pport, "GET", "/api/settings", headers={"Cookie": self.cookie()})
        self.assertEqual(st, 200)
        self.assertNotIn("pin_hash", doc["remote"])
        self.assertNotIn("pin_salt", doc["remote"])
        # the store on disk still has them (login keeps working)
        r = self.app.settings.get()["remote"]
        self.assertTrue(r["pin_hash"] and r["pin_salt"])
        self.assertTrue(self.app.remote.check_pin("2468"))

    def test_no_secret_in_logs_or_events(self):
        tok = self.app.remote.widget_token()
        st, doc, h = self.req(self.pport, "GET", f"/api/widget?token={tok}")
        self.assertEqual(st, 200)
        self.req(self.pport, "POST", "/api/login", {"pin": "9999"}, {"X-Control": "1"})
        blob = json.dumps(self.app.store.events(50))
        self.assertNotIn(tok, blob)
        self.assertNotIn("9999", blob)
        self.assertNotIn("2468", blob)
        log_path = self.paths.control_log
        if os.path.exists(log_path):
            with open(log_path, encoding="utf-8", errors="replace") as f:
                text = f.read()
            self.assertNotIn(tok, text)
            self.assertNotIn("2468", text)

    def test_status_doc_contract_for_the_ui(self):
        st, doc, h = self.req(self.port, "GET", "/api/remote")
        self.assertEqual(st, 200)
        for k, t in (("enabled", bool), ("url", str), ("lan_ip", str), ("port", int), ("pin_set", bool),
                     ("widget_url", str), ("firewall_rule", bool), ("listening", bool)):
            self.assertIsInstance(doc[k], t, k)
        self.assertNotIn("error", doc)
        self.assertEqual(doc["url"], f"http://127.0.0.1:{self.pport}/")


if __name__ == "__main__":
    unittest.main()
