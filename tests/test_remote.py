"""Phone access (SPEC-PHONE.md): PIN hash/verify, rate limit, sessions, widget doc, firewall command builder,
RemoteManager with a fake netsh runner, and the real handler on a phone listener bound to 127.0.0.1:<free port>."""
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

import remote  # noqa: E402
from remote import (COOKIE_NAME, FIREWALL_RULE, RateLimiter, RemoteManager, SessionStore, firewall_add_cmd,  # noqa: E402
                    firewall_add_ok, firewall_delete_cmd, firewall_delete_ok, firewall_rule_present, hash_pin,
                    make_salt, parse_cookies, valid_pin, verify_pin, widget_doc)
from settings import Paths, Settings, validate  # noqa: E402
from store import Store  # noqa: E402


class Clock:
    def __init__(self, t=1_790_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


class PinTests(unittest.TestCase):
    def test_valid_pin_format(self):
        for ok in ("1234", "12345678", "0000"):
            self.assertTrue(valid_pin(ok), ok)
        for bad in ("123", "123456789", "12a4", "", None, 1234, "12 34"):
            self.assertFalse(valid_pin(bad), repr(bad))

    def test_hash_verify_roundtrip(self):
        salt = make_salt()
        h = hash_pin("4321", salt)
        self.assertEqual(len(h), 64)
        self.assertNotEqual(h, hash_pin("4321", make_salt()), "per-install salt must change the hash")
        self.assertTrue(verify_pin("4321", salt, h))
        self.assertFalse(verify_pin("4320", salt, h))
        self.assertFalse(verify_pin("", salt, h))
        self.assertFalse(verify_pin(None, salt, h))
        self.assertFalse(verify_pin("4321", "", h), "unset salt never verifies")
        self.assertFalse(verify_pin("4321", salt, ""), "unset hash never verifies")
        self.assertFalse(verify_pin("4321", "zz", h), "malformed salt never verifies")

    def test_settings_block_defaults_and_validation(self):
        d = validate({})
        self.assertEqual(d["remote"], {"enabled": False, "port": 4101, "bind": "", "pin_hash": "", "pin_salt": "",
                                       "session_hours": 720, "widget_token": ""})
        d = validate({"remote": {"enabled": 1, "port": 5000.0, "bind": " 192.168.1.9 ", "session_hours": 24}})
        self.assertIs(d["remote"]["enabled"], True)
        self.assertEqual(d["remote"]["port"], 5000)
        self.assertEqual(d["remote"]["bind"], "192.168.1.9")
        with self.assertRaises(Exception):
            validate({"remote": {"port": 70000}})
        with self.assertRaises(Exception):
            validate({"remote": {"session_hours": 0}})


class RateLimitTests(unittest.TestCase):
    def test_five_failures_then_block_until_window_passes(self):
        clk = Clock()
        rl = RateLimiter(clock=clk)
        for i in range(4):
            rl.record_failure("1.2.3.4")
            self.assertFalse(rl.blocked("1.2.3.4"), i)
        rl.record_failure("1.2.3.4")
        self.assertTrue(rl.blocked("1.2.3.4"))
        self.assertGreater(rl.retry_after("1.2.3.4"), 0)
        self.assertLessEqual(rl.retry_after("1.2.3.4"), 601)
        self.assertFalse(rl.blocked("5.6.7.8"), "per client IP")
        clk.t += 599
        self.assertTrue(rl.blocked("1.2.3.4"))
        clk.t += 2
        self.assertFalse(rl.blocked("1.2.3.4"), "oldest failure aged out")

    def test_reset_clears(self):
        rl = RateLimiter(clock=Clock())
        for _ in range(5):
            rl.record_failure("a")
        self.assertTrue(rl.blocked("a"))
        rl.reset("a")
        self.assertFalse(rl.blocked("a"))


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="mc-sess-")
        self.path = os.path.join(self.dir, "sessions.json")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_parse_cookies(self):
        self.assertEqual(parse_cookies(None), {})
        self.assertEqual(parse_cookies("a=1; mc_session=abc; b=\"q\""), {"a": "1", "mc_session": "abc", "b": "q"})
        self.assertEqual(parse_cookies("junk"), {})

    def test_create_valid_expire_persist_revoke(self):
        clk = Clock()
        st = SessionStore(self.path, hours=2, clock=clk)
        tok = st.create("10.0.0.5", "ua")
        self.assertTrue(st.valid(tok))
        self.assertFalse(st.valid(tok + "x"))
        self.assertFalse(st.valid(None))
        self.assertFalse(st.valid(""))
        # only the hash is persisted
        with open(self.path, encoding="utf-8") as f:
            raw = f.read()
        self.assertNotIn(tok, raw)
        self.assertIn("expires", raw)
        # survives a "restart"
        st2 = SessionStore(self.path, hours=2, clock=clk)
        self.assertTrue(st2.valid(tok))
        self.assertEqual(st2.count(), 1)
        # expiry
        clk.t += 2 * 3600 + 1
        self.assertFalse(st2.valid(tok))
        self.assertEqual(st2.count(), 0)
        # revoke
        t3 = st2.create("ip")
        self.assertTrue(st2.revoke(t3))
        self.assertFalse(st2.valid(t3))
        self.assertFalse(st2.revoke(t3))
        st3 = SessionStore(self.path, hours=2, clock=clk)
        self.assertEqual(st3.count(), 0)

    def test_cookie_headers(self):
        st = SessionStore(None, hours=720, clock=Clock())
        h = st.cookie_header("tok")
        self.assertTrue(h.startswith(f"{COOKIE_NAME}=tok;"))
        for part in ("HttpOnly", "SameSite=Lax", "Path=/", f"Max-Age={720 * 3600}"):
            self.assertIn(part, h)
        self.assertIn("Max-Age=0", SessionStore.clear_cookie_header())

    def test_corrupt_file_starts_empty(self):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("{not json")
        st = SessionStore(self.path, hours=1, clock=Clock())
        self.assertEqual(st.count(), 0)


class WidgetDocTests(unittest.TestCase):
    def test_shape_from_state(self):
        state = {"ts": 1790000000.7, "miner": {"state": "mining"}, "summary": {"hashrate": 1.3e14},
                 "external": {"prl_usd": 0.01234567, "account": {"balance_prl": 12.345678}},
                 "earnings": {"cad_day": 3.14159}, "guardian": {"state": "watching"},
                 "gpus": [{"label": "RTX 5070", "hashrate": 8.0e13, "temp_c": 61.4, "power_w": 199.6, "fan_pct": 75},
                          {"label": "", "name": "NVIDIA GeForce RTX 3060", "hashrate": None, "temp_c": None}]}
        doc = widget_doc(state)
        self.assertEqual(set(doc), {"ts", "state", "hashrate_ths", "cad_day", "prl_usd", "balance_prl", "guardian",
                                    "gpus"})
        self.assertEqual(doc["ts"], 1790000000)
        self.assertEqual(doc["state"], "mining")
        self.assertEqual(doc["hashrate_ths"], 130.0)
        self.assertEqual(doc["cad_day"], 3.14)
        self.assertEqual(doc["prl_usd"], 0.0123)
        self.assertEqual(doc["balance_prl"], 12.3457)
        self.assertEqual(doc["guardian"], "watching")
        self.assertEqual(doc["gpus"][0], {"label": "RTX 5070", "hashrate_ths": 80.0, "temp_c": 61.0, "power_w": 200.0,
                                          "fan_pct": 75.0})
        self.assertEqual(doc["gpus"][1]["label"], "NVIDIA GeForce RTX 3060")
        self.assertEqual(doc["gpus"][1]["hashrate_ths"], 0.0)
        json.dumps(doc, allow_nan=False)

    def test_empty_state(self):
        doc = widget_doc({})
        self.assertEqual(doc["state"], "unknown")
        self.assertEqual(doc["gpus"], [])
        self.assertEqual(doc["hashrate_ths"], 0.0)
        self.assertEqual(widget_doc({"summary": {"hashrate": float("nan")}})["hashrate_ths"], 0.0)


class FirewallTests(unittest.TestCase):
    def test_commands(self):
        cmd = firewall_add_cmd(4101)
        self.assertEqual(cmd[:5], ["netsh", "advfirewall", "firewall", "add", "rule"])
        self.assertIn(f"name={FIREWALL_RULE}", cmd)
        self.assertEqual(FIREWALL_RULE, "Mining Control (phone)")
        for part in ("dir=in", "action=allow", "protocol=TCP", "localport=4101", "profile=private"):
            self.assertIn(part, cmd)
        d = firewall_delete_cmd()
        self.assertEqual(d[:5], ["netsh", "advfirewall", "firewall", "delete", "rule"])
        self.assertIn(f"name={FIREWALL_RULE}", d)

    def test_result_parsing(self):
        self.assertTrue(firewall_add_ok(0, "Ok."))
        self.assertTrue(firewall_add_ok(1, "A rule with the specified name already exists."))
        self.assertFalse(firewall_add_ok(1, "The requested operation requires elevation (Run as administrator)."))
        self.assertTrue(firewall_delete_ok(0, "Deleted 1 rule(s).\nOk."))
        self.assertTrue(firewall_delete_ok(1, "No rules match the specified criteria."))
        self.assertFalse(firewall_delete_ok(1, "requires elevation"))
        self.assertTrue(firewall_rule_present("\nRule Name:   Mining Control (phone)\n---\nEnabled: Yes\n"))
        self.assertFalse(firewall_rule_present("\nNo rules match the specified criteria.\n"))
        self.assertFalse(firewall_rule_present(""))


class FakeNetsh:
    def __init__(self):
        self.calls = []
        self.present = False

    def __call__(self, cmd):
        self.calls.append(cmd)
        if cmd[3] == "add":
            if self.present:
                return 1, "A rule with the specified name already exists."
            self.present = True
            return 0, "Ok."
        if cmd[3] == "delete":
            if not self.present:
                return 1, "No rules match the specified criteria."
            self.present = False
            return 0, "Deleted 1 rule(s).\nOk."
        if cmd[3] == "show":
            return (0, f"\nRule Name: {FIREWALL_RULE}\nEnabled: Yes\n") if self.present else (1, "No rules match the specified criteria.")
        raise AssertionError(cmd)


class ManagerBase(unittest.TestCase):
    def setUp(self):
        import server
        self.server = server
        self.dir = tempfile.mkdtemp(prefix="mc-remote-")
        self.paths = Paths(self.dir)
        self.paths.ensure()
        self.log = logging.getLogger("remote-test")
        self.log.addHandler(logging.NullHandler())
        self.settings = Settings(self.paths.settings, self.log)
        self.settings.load()
        self.store = Store(self.paths.history_db)
        self.clock = Clock()
        self.netsh = FakeNetsh()

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.dir, ignore_errors=True)


class RemoteManagerTests(ManagerBase):
    def make(self, **kw):
        kw.setdefault("runner", self.netsh)
        kw.setdefault("bind_override", "127.0.0.1")
        kw.setdefault("port_override", 0)
        kw.setdefault("dry_run", False)
        kw.setdefault("clock", self.clock)
        app = self.server.App(0, self.paths, self.log, no_autostart=True)
        self.addCleanup(app.store.close)
        handler = self.server.make_handler(app)
        return RemoteManager(self.settings, self.store, self.paths, self.log, lambda: handler, **kw)

    def test_enable_refuses_without_pin(self):
        rm = self.make()
        with self.assertRaises(ValueError):
            rm.set_enabled(True)
        self.assertFalse(rm.listening)
        self.assertEqual(self.netsh.calls, [])
        self.assertFalse(self.settings.get()["remote"]["enabled"])

    def test_set_pin_never_stores_pin_and_enable_disable_cycle(self):
        rm = self.make()
        rm.set_pin("2468")
        with open(self.paths.settings, encoding="utf-8") as f:
            raw = f.read()
        self.assertNotIn("2468", raw)
        r = self.settings.get()["remote"]
        self.assertTrue(r["pin_hash"] and r["pin_salt"] and r["widget_token"])
        self.assertTrue(rm.check_pin("2468"))
        self.assertFalse(rm.check_pin("2469"))
        try:
            doc = rm.set_enabled(True)
            self.assertTrue(rm.listening)
            self.assertTrue(doc["enabled"] and doc["listening"] and doc["pin_set"] and doc["firewall_rule"])
            self.assertEqual(doc["lan_ip"], "127.0.0.1")
            self.assertTrue(doc["url"].startswith("http://127.0.0.1:"))
            self.assertIn("?token=" + r["widget_token"], doc["widget_url"])
            self.assertEqual(self.netsh.calls[0][3], "add")
            self.assertIn(f"localport={rm.bound[1]}", self.netsh.calls[0])
            self.assertTrue(self.settings.get()["remote"]["enabled"])
            # idempotent start
            self.assertEqual(rm.start_listener(), rm.bound)
        finally:
            doc = rm.set_enabled(False)
        self.assertFalse(rm.listening)
        self.assertFalse(doc["enabled"])
        self.assertIn("delete", [c[3] for c in self.netsh.calls])
        self.assertFalse(self.netsh.present)
        self.assertFalse(doc["firewall_rule"])
        msgs = [e["message"] for e in self.store.events(20)]
        self.assertTrue(any("phone access enabled" in m for m in msgs))
        self.assertTrue(any("phone access disabled" in m for m in msgs))
        self.assertTrue(any("PIN set" in m for m in msgs))

    def test_dry_run_never_calls_netsh(self):
        rm = self.make(dry_run=True)
        rm.set_pin("1234")
        try:
            rm.set_enabled(True)
        finally:
            rm.set_enabled(False)
        self.assertEqual(self.netsh.calls, [])
        self.assertEqual(rm.status_doc()["netsh"], "dry-run")

    def test_env_override_and_boot(self):
        old = dict(os.environ)
        os.environ["CONTROL_REMOTE_BIND"] = "127.0.0.1"
        os.environ["CONTROL_REMOTE_PORT"] = "0"
        os.environ["CONTROL_NO_NETSH"] = "1"
        try:
            app = self.server.App(0, self.paths, self.log, no_autostart=True)
            self.addCleanup(app.store.close)
            rm = RemoteManager(self.settings, self.store, self.paths, self.log,
                               lambda: self.server.make_handler(app), runner=self.netsh)
            self.assertEqual(rm.bind_address(), ("127.0.0.1", 0))
            self.assertTrue(rm.dry_run)
            rm.boot()
            self.assertFalse(rm.listening, "not enabled -> boot does nothing")
            rm.set_pin("1234")
            self.settings.mutate(lambda d: d["remote"].__setitem__("enabled", True))
            rm.boot()
            self.assertTrue(rm.listening, "enabled at boot -> listener starts")
            rm.shutdown()
            self.assertFalse(rm.listening)
        finally:
            os.environ.clear()
            os.environ.update(old)

    def test_login_flow_and_rate_limit(self):
        rm = self.make()
        st, doc, cookie = rm.login("1234", "10.0.0.2")
        self.assertEqual(st, 503, "no PIN set yet")
        rm.set_pin("1234")
        for i in range(5):
            st, doc, cookie = rm.login("0000", "10.0.0.2")
            self.assertEqual(st, 401)
            self.assertIsNone(cookie)
        st, doc, cookie = rm.login("1234", "10.0.0.2")
        self.assertEqual(st, 429, "right PIN is still refused while rate limited")
        self.assertGreater(doc["retry_after"], 0)
        st, doc, cookie = rm.login("1234", "10.0.0.3")
        self.assertEqual(st, 200, "other IPs are not affected")
        self.assertIn(COOKIE_NAME + "=", cookie)
        tok = cookie.split(";")[0].split("=", 1)[1]
        self.assertTrue(rm.session_ok(f"{COOKIE_NAME}={tok}"))
        self.assertFalse(rm.session_ok(f"{COOKIE_NAME}=nope"))
        self.assertFalse(rm.session_ok(None))
        self.assertTrue(rm.logout(f"{COOKIE_NAME}={tok}"))
        self.assertFalse(rm.session_ok(f"{COOKIE_NAME}={tok}"))
        fails = [e for e in self.store.events(20) if "login failed" in e["message"]]
        self.assertEqual(len(fails), 5)
        self.assertEqual(fails[0]["level"], "warn")
        rm.set_pin("5678")
        st, _, cookie = rm.login("1234", "10.0.0.3")
        self.assertEqual(st, 401, "old PIN no longer works")

    def test_regenerate_token(self):
        rm = self.make()
        rm.set_pin("1234")
        t1 = rm.widget_token()
        t2 = rm.regenerate_widget_token()
        self.assertNotEqual(t1, t2)
        self.assertEqual(rm.widget_token(), t2)
        self.assertTrue(remote.token_matches(t2, t2))
        self.assertFalse(remote.token_matches(t1, t2))
        self.assertFalse(remote.token_matches("", ""))
        self.assertFalse(remote.token_matches(None, t2))

    def test_lan_ip_detection_returns_ipv4(self):
        ip = remote.detect_lan_ip()
        parts = ip.split(".")
        self.assertEqual(len(parts), 4)
        self.assertTrue(all(p.isdigit() and 0 <= int(p) <= 255 for p in parts))


class PhoneListenerHttpTests(unittest.TestCase):
    """Real Handler on two real sockets: loopback (no PIN) and the phone listener bound to 127.0.0.1:<free>."""

    @classmethod
    def setUpClass(cls):
        import server
        cls.dir = tempfile.mkdtemp(prefix="mc-phone-http-")
        cls.paths = Paths(cls.dir)
        cls.paths.ensure()
        log = logging.getLogger("phone-http-test")
        log.addHandler(logging.NullHandler())
        cls.netsh = FakeNetsh()
        cls.app = server.App(0, cls.paths, log, no_autostart=True, remote_bind="127.0.0.1", remote_port=0,
                             no_netsh=True)
        cls.app.remote.runner = cls.netsh
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(cls.app))
        cls.httpd.daemon_threads = True
        cls.port = cls.httpd.server_address[1]
        cls.app.port = cls.port
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        cls.thread.start()
        cls.app.remote.set_pin("1357")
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

    def req(self, port, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        h = {"Accept": "application/json"}
        data = None
        if body is not None:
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
        hdrs = {k.lower(): v for k, v in r.getheaders()}
        c.close()
        return r.status, doc, hdrs

    def login(self, pin="1357"):
        st, doc, h = self.req(self.pport, "POST", "/api/login", {"pin": pin}, {"X-Control": "1"})
        cookie = h.get("set-cookie", "").split(";")[0]
        return st, doc, cookie

    def test_phone_requires_session(self):
        st, doc, h = self.req(self.pport, "GET", "/")
        self.assertEqual(st, 302)
        self.assertEqual(h.get("location"), "/login")
        st, doc, h = self.req(self.pport, "GET", "/index.html")
        self.assertEqual(st, 302)
        st, doc, h = self.req(self.pport, "GET", "/login")
        self.assertEqual(st, 200)
        self.assertIn("text/html", h.get("content-type", ""))
        self.assertIn("pin", str(doc).lower())
        for p in ("/api/state", "/api/health", "/api/settings", "/api/remote", "/api/events"):
            st, doc, h = self.req(self.pport, "GET", p)
            self.assertEqual(st, 401, p)
            self.assertFalse(doc["ok"])
        st, doc, h = self.req(self.pport, "POST", "/api/guardian", {"enabled": True}, {"X-Control": "1"})
        self.assertEqual(st, 401)
        st, doc, h = self.req(self.pport, "GET", "/styles.css")
        self.assertIn(st, (200, 404), "static assets are not gated (login page needs them)")

    def test_login_wrong_pin_then_rate_limit_then_right_pin(self):
        for i in range(5):
            st, doc, cookie = self.login("0000")
            self.assertEqual(st, 401, i)
            self.assertEqual(cookie, "")
        st, doc, h = self.req(self.pport, "POST", "/api/login", {"pin": "1357"}, {"X-Control": "1"})
        self.assertEqual(st, 429)
        self.assertIn("retry-after", h)
        self.app.remote.limiter.reset("127.0.0.1")
        st, doc, cookie = self.login()
        self.assertEqual(st, 200, doc)
        self.assertTrue(doc["ok"])
        self.assertTrue(cookie.startswith(COOKIE_NAME + "="))
        st, doc, h = self.req(self.pport, "GET", "/api/state", headers={"Cookie": cookie})
        self.assertEqual(st, 200)
        self.assertIn("gpus", doc)
        st, doc, h = self.req(self.pport, "GET", "/", headers={"Cookie": cookie})
        self.assertEqual(st, 200, "app shell with a session")
        st, doc, h = self.req(self.pport, "GET", "/login", headers={"Cookie": cookie})
        self.assertEqual(st, 302, "login page redirects home when already logged in")
        # logout kills the session
        st, doc, h = self.req(self.pport, "POST", "/api/logout", {}, {"X-Control": "1", "Cookie": cookie})
        self.assertEqual(st, 200)
        self.assertIn("Max-Age=0", h.get("set-cookie", ""))
        st, doc, h = self.req(self.pport, "GET", "/api/state", headers={"Cookie": cookie})
        self.assertEqual(st, 401)

    def test_login_needs_x_control_and_matching_origin(self):
        st, doc, h = self.req(self.pport, "POST", "/api/login", {"pin": "1357"})
        self.assertEqual(st, 403)
        st, doc, h = self.req(self.pport, "POST", "/api/login", {"pin": "1357"},
                              {"X-Control": "1", "Origin": "http://evil.example"})
        self.assertEqual(st, 403)
        st, doc, h = self.req(self.pport, "POST", "/api/login", {"pin": "1357"},
                              {"X-Control": "1", "Origin": f"http://127.0.0.1:{self.pport}"})
        self.assertEqual(st, 200, doc)
        cookie = h["set-cookie"].split(";")[0]
        # a mutating request with the session: X-Control + Origin==Host
        st, doc, h = self.req(self.pport, "POST", "/api/guardian", {"enabled": True},
                              {"X-Control": "1", "Cookie": cookie, "Origin": f"http://127.0.0.1:{self.pport}"})
        self.assertEqual(st, 200, doc)
        st, doc, h = self.req(self.pport, "POST", "/api/guardian", {"enabled": True},
                              {"X-Control": "1", "Cookie": cookie, "Origin": f"http://127.0.0.1:{self.port}"})
        self.assertEqual(st, 403, "origin must match the phone listener's host:port, not the loopback one")
        st, doc, h = self.req(self.pport, "POST", "/api/guardian", {"enabled": True}, {"Cookie": cookie})
        self.assertEqual(st, 403, "X-Control still required on the phone listener")
        # phone access settings cannot be changed from the phone
        st, doc, h = self.req(self.pport, "POST", "/api/remote", {"pin": "9999"}, {"X-Control": "1", "Cookie": cookie})
        self.assertEqual(st, 403)
        self.assertTrue(self.app.remote.check_pin("1357"))
        st, doc, h = self.req(self.pport, "GET", "/api/remote", headers={"Cookie": cookie})
        self.assertEqual(st, 200, "reading the status from the phone is fine")

    def test_widget_token(self):
        tok = self.app.remote.widget_token()
        self.assertTrue(tok)
        st, doc, h = self.req(self.pport, "GET", "/api/widget")
        self.assertEqual(st, 401)
        st, doc, h = self.req(self.pport, "GET", "/api/widget?token=nope")
        self.assertEqual(st, 401)
        st, doc, h = self.req(self.pport, "GET", f"/api/widget?token={tok}")
        self.assertEqual(st, 200)
        for k in ("ts", "state", "hashrate_ths", "cad_day", "prl_usd", "balance_prl", "guardian", "gpus"):
            self.assertIn(k, doc)
        self.assertEqual(doc["state"], "stopped")
        self.assertIsInstance(doc["gpus"], list)
        # regenerating invalidates the old token
        self.app.remote.regenerate_widget_token()
        st, doc, h = self.req(self.pport, "GET", f"/api/widget?token={tok}")
        self.assertEqual(st, 401)
        st, doc, h = self.req(self.pport, "GET", f"/api/widget?token={self.app.remote.widget_token()}")
        self.assertEqual(st, 200)
        # also on the loopback listener (for a Tailscale proxy of 4100), still token-gated
        st, doc, h = self.req(self.port, "GET", f"/api/widget?token={self.app.remote.widget_token()}")
        self.assertEqual(st, 200)
        self.assertIn("hashrate_ths", doc)
        st, doc, h = self.req(self.port, "GET", "/api/widget?token=nope")
        self.assertEqual(st, 401)

    def test_loopback_unchanged_and_remote_api(self):
        st, doc, h = self.req(self.port, "GET", "/api/state")
        self.assertEqual(st, 200, "no PIN on loopback")
        st, doc, h = self.req(self.port, "GET", "/login")
        self.assertEqual(st, 302)
        st, doc, h = self.req(self.port, "POST", "/api/login", {"pin": "1357"}, {"X-Control": "1"})
        self.assertEqual(st, 404)
        st, doc, h = self.req(self.port, "GET", "/api/remote")
        self.assertEqual(st, 200)
        for k in ("enabled", "url", "lan_ip", "pin_set", "widget_url", "firewall_rule", "listening"):
            self.assertIn(k, doc)
        self.assertTrue(doc["enabled"] and doc["listening"] and doc["pin_set"])
        self.assertEqual(doc["url"], f"http://127.0.0.1:{self.pport}/")
        self.assertIn("/api/widget?token=", doc["widget_url"])
        # validation of POST /api/remote
        st, doc, h = self.req(self.port, "POST", "/api/remote", {"pin": "12"}, {"X-Control": "1"})
        self.assertEqual(st, 400)
        st, doc, h = self.req(self.port, "POST", "/api/remote", {"enabled": "yes"}, {"X-Control": "1"})
        self.assertEqual(st, 400)
        st, doc, h = self.req(self.port, "POST", "/api/remote", {"bogus": 1}, {"X-Control": "1"})
        self.assertEqual(st, 400)
        st, doc, h = self.req(self.port, "POST", "/api/remote", {}, {"X-Control": "1"})
        self.assertEqual(st, 400)
        st, doc, h = self.req(self.port, "POST", "/api/remote", {"regenerate_widget_token": True}, {"X-Control": "1"})
        self.assertEqual(st, 200)
        self.assertTrue(doc["ok"])
        # disable + enable round trip through HTTP (fake netsh is wired, dry_run on)
        st, doc, h = self.req(self.port, "POST", "/api/remote", {"enabled": False}, {"X-Control": "1"})
        self.assertEqual(st, 200)
        self.assertFalse(doc["listening"])
        st, doc, h = self.req(self.port, "POST", "/api/remote", {"enabled": True}, {"X-Control": "1"})
        self.assertEqual(st, 200)
        self.assertTrue(doc["listening"])
        type(self).pport = self.app.remote.bound[1]

    def test_enable_without_pin_is_400(self):
        import server
        d = tempfile.mkdtemp(prefix="mc-nopin-")
        try:
            paths = Paths(d)
            paths.ensure()
            log = logging.getLogger("nopin")
            log.addHandler(logging.NullHandler())
            app = server.App(0, paths, log, no_autostart=True, remote_bind="127.0.0.1", remote_port=0, no_netsh=True)
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(app))
            httpd.daemon_threads = True
            t = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
            t.start()
            try:
                port = httpd.server_address[1]
                st, doc, h = self.req(port, "POST", "/api/remote", {"enabled": True}, {"X-Control": "1"})
                self.assertEqual(st, 400)
                self.assertIn("PIN", doc["error"])
                self.assertFalse(app.remote.listening)
                st, doc, h = self.req(port, "GET", "/api/remote")
                self.assertFalse(doc["pin_set"])
                self.assertEqual(doc["widget_url"], "")
            finally:
                httpd.shutdown()
                httpd.server_close()
                app.store.close()
        finally:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
