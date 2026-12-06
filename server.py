"""server.py - Mining Control entry point. ThreadingHTTPServer on 127.0.0.1 serving static/ and /api/*.

CLI: --port N (default 4100), --no-autostart, --observe (read-only: never touches the miner), --install-autostart,
     --uninstall-autostart, --remote-bind ADDR / --remote-port N / --no-netsh (phone listener overrides for tests;
     env CONTROL_REMOTE_BIND / CONTROL_REMOTE_PORT / CONTROL_NO_NETSH do the same)
Env: CONTROL_HOME relocates settings.json, data/ and logs/ (default C:\\Mining\\control).
"""
from __future__ import annotations

import argparse
import json
import logging
import logging.handlers
import mimetypes
import os
import posixpath
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

APP_DIR = os.path.dirname(os.path.abspath(__file__))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import gpu as gpumod  # noqa: E402
from external import External, compute_earnings  # noqa: E402
from guardian import Guardian  # noqa: E402
from difficulty import Difficulty  # noqa: E402
from srbminer import SrbMinerManager  # noqa: E402
from forkwatch import ForkWatch  # noqa: E402
from screenboost import ScreenBoost  # noqa: E402
from ai import AIMode  # noqa: E402
from payouts import Payouts  # noqa: E402
from alerts import Alerts  # noqa: E402
import notify  # noqa: E402
from miner import MinerError, MinerManager  # noqa: E402
from price import DAYS as PRICE_DAYS, PriceService  # noqa: E402
import quotes as quotesmod  # noqa: E402
from remote import RemoteManager, valid_pin, widget_doc, token_matches  # noqa: E402
from settings import BUILTIN_PROFILES, Paths, Settings, SettingsError, deep_merge  # noqa: E402
from store import Store  # noqa: E402

VERSION = "1.0"
DEFAULT_PORT = 4100
TASK_NAME = "Pearl Mining Control"
MAX_BODY = 256 * 1024

PLACEHOLDER_HTML = """<!doctype html><html><head><meta charset="utf-8"><title>Mining Control</title>
<style>body{background:#0b0e14;color:#e8edf5;font:16px Inter,"Segoe UI",system-ui,sans-serif;display:grid;
place-items:center;height:100vh;margin:0}div{text-align:center}a{color:#3ddc84}</style></head>
<body><div><h1>UI not built yet</h1><p>The backend is running. Try <a href="/api/state">/api/state</a>.</p></div>
</body></html>"""


LOGIN_PLACEHOLDER_HTML = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="theme-color" content="#0b0e14">
<title>Mining Control - login</title>
<style>body{background:#0b0e14;color:#e8edf5;font:16px Inter,"Segoe UI",system-ui,sans-serif;display:grid;
place-items:center;min-height:100vh;margin:0}form{background:#111722;border:1px solid #1f2836;border-radius:12px;
padding:24px;width:min(92vw,360px);display:grid;gap:12px}h1{margin:0;font-size:20px}input{font-size:28px;
letter-spacing:.3em;text-align:center;padding:10px;border-radius:10px;border:1px solid #1f2836;background:#161d2a;
color:#e8edf5;width:100%;box-sizing:border-box}button{font-size:18px;padding:12px;border-radius:10px;border:0;
background:#3ddc84;color:#0b0e14;font-weight:600;min-height:44px}#err{color:#ff5d5d;min-height:1.2em;margin:0}</style>
</head><body><form id="f" autocomplete="off"><h1>Mining Control</h1><label for="pin">PIN</label>
<input id="pin" name="pin" inputmode="numeric" pattern="[0-9]{4,8}" minlength="4" maxlength="8" autofocus required>
<button type="submit">Log in</button><p id="err"></p></form>
<script>
const f=document.getElementById('f'),err=document.getElementById('err');
f.addEventListener('submit',async(e)=>{e.preventDefault();err.textContent='';
const pin=document.getElementById('pin').value;
try{const r=await fetch('/api/login',{method:'POST',headers:{'Content-Type':'application/json','X-Control':'1'},
body:JSON.stringify({pin})});const d=await r.json().catch(()=>({}));
if(r.ok&&d.ok){location.replace('/');}else{err.textContent=d.error||('login failed ('+r.status+')');}}
catch(x){err.textContent='cannot reach the server';}});
</script></body></html>"""


# ---- logging ---------------------------------------------------------------------------------------------
def setup_logging(paths: Paths) -> logging.Logger:
    paths.ensure()
    log = logging.getLogger("control")
    log.setLevel(logging.INFO)
    log.propagate = False
    if not log.handlers:
        fmt = logging.Formatter("%(asctime)s %(levelname)-5s %(threadName)s %(message)s")
        fh = logging.handlers.RotatingFileHandler(paths.control_log, maxBytes=2 * 1024 * 1024, backupCount=5,
                                                  encoding="utf-8")
        fh.setFormatter(fmt)
        log.addHandler(fh)
        if sys.stderr is not None and sys.stderr.isatty():
            sh = logging.StreamHandler(sys.stderr)
            sh.setFormatter(fmt)
            log.addHandler(sh)
    return log


# ---- autostart (scheduled task) ----------------------------------------------------------------------------
def pyw_path() -> str:
    cand = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft", "WindowsApps", "pyw.exe")
    if os.path.isfile(cand):
        return cand
    for p in os.environ.get("PATH", "").split(os.pathsep):
        c = os.path.join(p, "pyw.exe")
        if os.path.isfile(c):
            return c
    return cand


def autostart_installed() -> bool:
    try:
        cp = gpumod.run(["schtasks", "/Query", "/TN", TASK_NAME, "/FO", "LIST"], timeout=15)
        return cp.returncode == 0 and TASK_NAME.lower() in (cp.stdout or "").lower()
    except Exception:
        return False


def autostart_install() -> tuple[bool, str]:
    server = os.path.join(APP_DIR, "server.py")
    tr = f'"{pyw_path()}" -3 "{server}"'
    cmd = ["schtasks", "/Create", "/TN", TASK_NAME, "/SC", "ONLOGON", "/RL", "HIGHEST", "/F", "/TR", tr,
           "/DELAY", "0000:30"]
    try:
        cp = gpumod.run(cmd, timeout=20)
        out = (cp.stdout or "") + (cp.stderr or "")
        return cp.returncode == 0, out.strip()
    except Exception as e:
        return False, str(e)


def autostart_uninstall() -> tuple[bool, str]:
    try:
        cp = gpumod.run(["schtasks", "/Delete", "/TN", TASK_NAME, "/F"], timeout=20)
        out = (cp.stdout or "") + (cp.stderr or "")
        return cp.returncode == 0, out.strip()
    except Exception as e:
        return False, str(e)


# ---- app -------------------------------------------------------------------------------------------------
class App:
    def __init__(self, port: int, paths: Paths, log: logging.Logger, no_autostart: bool = False,
                 observe: bool = False, remote_bind: str | None = None, remote_port: int | None = None,
                 no_netsh: bool | None = None):
        self.port = port
        self.paths = paths
        self.log = log
        self.no_autostart = no_autostart or observe
        self.observe = observe
        self.settings = Settings(paths.settings, log)
        self.settings.load()
        self.store = Store(paths.history_db)
        manager_cls = SrbMinerManager if self.settings.get()["miner"] == "srbminer" else MinerManager
        self.manager = manager_cls(self.settings, self.store, paths, log)
        self.manager.observe_only = observe
        self.guardian = Guardian(self.manager, self.settings.get, log)
        self.price = PriceService(self.store, paths.price_cache, log)
        self.external = External(self.settings.get, paths.external_cache, log,
                                 pool_difficulty_getter=self.manager.pool_difficulty,
                                 price_sink=self.price.record_sample,
                                 payout_sink=self.store.add_payouts, balance_sink=self.store.add_balance)
        self.payouts = Payouts(self.store, self.settings.get, log)
        self.fork = ForkWatch(paths.fork_cache, log, lambda level, src, msg: self.store.add_event(level, src, msg))
        self.difficulty = Difficulty(self.store, paths.difficulty_cache, log)
        self.screen_boost = ScreenBoost(self.manager, self.settings.get, log,
                                        lambda level, src, msg: self.store.add_event(level, src, msg))
        self.ai = AIMode(self.manager, self.settings, log,
                         lambda level, src, msg: self.store.add_event(level, src, msg))
        self.alerts = Alerts(self.manager.observe, self.settings.get, self.store,
                             lambda: self.external.doc(time.time()), self.screen_boost.doc,
                             os.path.join(paths.data_dir, "alerts-state.json"), log,
                             lambda level, src, msg: self.store.add_event(level, src, msg),
                             send=None if no_autostart else notify.send_text)
        self.static_dir = paths.static_dir
        self.started = time.time()
        self._autostart_timer = None
        # Phone listener (SPEC-PHONE.md). make_handler is bound lazily so tests can swap the handler class.
        self.remote = RemoteManager(self.settings, self.store, paths, log, lambda: make_handler(self),
                                    bind_override=remote_bind, port_override=remote_port, dry_run=no_netsh)

    def boot(self):
        self.store.add_event("info", "system", f"control server starting on port {self.port} (pid {os.getpid()})")
        adopted = False
        try:
            adopted = self.manager.adopt()
        except Exception:
            self.log.exception("adopt failed")
        if not adopted:
            try:
                self.manager.poll_once()
            except Exception:
                self.log.exception("initial poll failed")
        self.manager.start_threads()
        self.guardian.start()
        self.external.start()
        self.payouts.start()
        self.fork.start()
        self.difficulty.start()
        self.screen_boost.start()
        self.ai.start()
        self.alerts.start()
        try:
            self.remote.boot()
        except Exception:
            self.log.exception("phone listener boot failed")
        s = self.settings.get()
        if not adopted and s["autostart_mining"] and not self.no_autostart and not s["ai"]["active"]:
            delay = int(s["autostart_delay_s"])
            self.log.info("autostart: mining starts in %d s", delay)
            self._autostart_timer = threading.Timer(delay, self._autostart)
            self._autostart_timer.daemon = True
            self._autostart_timer.start()

    def _autostart(self):
        try:
            if (not self.manager.running and self.manager.desired == "stopped"
                    and not self.settings.get()["ai"]["active"]):
                self.manager.start(source="system")
        except Exception as e:
            self.log.error("autostart failed: %s", e)
            self.store.add_event("error", "system", f"autostart failed: {e}")

    def shutdown(self):
        try:
            self.remote.shutdown()
        except Exception:
            self.log.exception("phone listener shutdown failed")
        self.manager.stop_threads()
        self.guardian.stop()
        self.external.stop()
        self.payouts.stop()
        self.fork.stop()
        self.difficulty.stop()
        self.screen_boost.stop()
        self.ai.stop()
        self.alerts.stop()
        if self._autostart_timer:
            self._autostart_timer.cancel()
        self.store.add_event("info", "system", "control server shutting down (miner left running)")
        self.store.close()

    # ---- documents
    def state_doc(self) -> dict:
        now = time.time()
        doc = self.manager.state_doc(now)
        s = self.settings.get()
        ext = self.external.doc(now)
        basis = None
        try:
            basis = self.store.avg_rig_hashrate(600, now)
        except Exception:
            self.log.exception("basis query failed")
        if not basis:
            basis = doc["summary"].get("avg_hashrate") or 0.0
        earnings = compute_earnings(ext, basis, s["external"]["dev_fee"])
        try:
            events = self.store.events(30)
        except Exception:
            events = []
        coin = ext.get("coin") or {}
        try:
            payouts = self.payouts.doc(prl_cad=ext.get("prl_cad"), est_prl_day=earnings.get("prl_day"),
                                       pending_prl=(ext.get("account") or {}).get("balance_prl"), now=now)
        except Exception:
            self.log.exception("payouts doc failed")
            payouts = None
        fork = self.fork.doc(chain_height=coin.get("last_block"), block_time_s=coin.get("block_time"))
        try:
            difficulty = self.difficulty.doc(now)
        except Exception:
            self.log.exception("difficulty doc failed")
            difficulty = None
        return {"ts": now, "miner": doc["miner"], "summary": doc["summary"], "pool": doc["pool"],
                "gpus": doc["gpus"], "guardian": self.guardian.doc(), "external": ext, "earnings": earnings,
                "events": events, "gaming": self.manager.gaming_doc(), "payouts": payouts, "fork": fork,
                "difficulty": difficulty, "screen_boost": self.screen_boost.doc(), "ai": self.ai.doc(),
                "alerts": self._alerts_doc()}

    def _alerts_doc(self):
        try:
            return self.alerts.doc()
        except Exception:
            self.log.exception("alerts doc failed")
            return None

    def miner_log_tail(self, lines: int) -> list[str]:
        lines = max(1, min(int(lines), 5000))
        path = self.paths.bzminer_log
        alt = os.path.join(self.settings.get()["bzminer_dir"], "bzminer.worker.log")
        if (not os.path.exists(path) or os.path.getsize(path) == 0) and os.path.exists(alt):
            path = alt
        if not os.path.exists(path):
            return []
        try:
            size = os.path.getsize(path)
            with open(path, "rb") as f:
                f.seek(max(0, size - 512 * 1024))
                data = f.read()
            text = data.decode("utf-8", "replace")
            out = text.splitlines()
            if size > 512 * 1024 and out:
                out = out[1:]
            return out[-lines:]
        except Exception as e:
            return [f"<log unreadable: {e}>"]

    # ---- settings
    def update_settings(self, patch: dict) -> dict:
        if not isinstance(patch, dict):
            raise MinerError("body must be an object")
        allowed = {"wallet", "worker", "pool", "safety", "autostart_mining", "autostart_delay_s",
                   "show_miner_console", "guardian", "external", "history", "bzminer_dir", "bzminer_http_port",
                   "miner", "srbminer_dir", "srbminer_api_port", "screen_boost"}
        unknown = set(patch) - allowed
        if unknown:
            raise MinerError(f"unknown/unsupported settings field(s): {', '.join(sorted(unknown))}")
        before = self.settings.get()
        try:
            after = self.settings.mutate(lambda d: deep_merge(d, patch))
        except SettingsError as e:
            raise MinerError(str(e))
        reasons = []
        for key, label in (("wallet", "wallet"), ("worker", "worker"), ("pool", "pool"), ("safety", "safety limits"),
                           ("bzminer_dir", "bzminer path"), ("bzminer_http_port", "bzminer API port"),
                           ("srbminer_dir", "SRBMiner path"), ("srbminer_api_port", "SRBMiner API port"),
                           ("miner", "miner switched (restart Mining Control to change it)")):
            if before.get(key) != after.get(key):
                reasons.append(f"{label} changed")
        for r in reasons:
            self.manager.mark_restart_required(r)
        if before["bzminer_http_port"] != after["bzminer_http_port"] or                 before["srbminer_api_port"] != after["srbminer_api_port"]:
            self.manager._api = None  # picks up the new port
        self.store.add_event("info", "user", "settings updated: " + ", ".join(sorted(patch)))
        m = self.manager.state_doc()["miner"]
        return {"ok": True, "settings": after, "restart_required": m["restart_required"],
                "restart_reasons": m["restart_reasons"]}


    # ---- phone access
    def remote_update(self, body: dict) -> dict:
        if not isinstance(body, dict) or not body:
            raise MinerError("body must be an object with enabled / pin / regenerate_widget_token")
        allowed = {"enabled", "pin", "regenerate_widget_token"}
        unknown = set(body) - allowed
        if unknown:
            raise MinerError(f"unknown field(s): {', '.join(sorted(unknown))}")
        if "pin" in body:
            if not valid_pin(body["pin"]):
                raise MinerError("pin must be a string of 4-8 digits")
            self.remote.set_pin(body["pin"])
        if body.get("regenerate_widget_token"):
            self.remote.regenerate_widget_token()
        if "enabled" in body:
            if not isinstance(body["enabled"], bool):
                raise MinerError("enabled must be a boolean")
            try:
                self.remote.set_enabled(body["enabled"])
            except ValueError as e:  # RemoteError (no PIN / no LAN IP) and bad values -> 400
                raise MinerError(str(e), 400)
            except (OSError, OverflowError) as e:  # bind failed; remote.py already rolled `enabled` back
                raise MinerError(f"cannot start the phone listener: {e}", 500)
        doc = self.remote.status_doc()
        doc["ok"] = True
        return doc

    @staticmethod
    def public_settings(doc: dict) -> dict:
        """Settings as served by GET /api/settings: never the PIN hash + salt (an offline brute force of a
        4-8 digit PIN is trivial), which no client needs (`pin_set` in /api/remote says whether one exists)."""
        r = doc.get("remote")
        if isinstance(r, dict):
            r.pop("pin_hash", None)
            r.pop("pin_salt", None)
        return doc

    def login_page(self) -> bytes:
        path = os.path.join(self.static_dir, "login.html")
        if os.path.isfile(path):
            with open(path, "rb") as f:
                return f.read()
        return LOGIN_PLACEHOLDER_HTML.encode("utf-8")


# ---- HTTP handler ----------------------------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "MiningControl/" + VERSION
    protocol_version = "HTTP/1.1"
    app: App = None  # set by make_handler

    def log_message(self, fmt, *args):  # quiet: only to the control log at debug level
        self.app.log.debug("http %s " + fmt, self.address_string(), *args)

    # ---- helpers
    def _send_json(self, obj, status=200):
        data = json.dumps(obj, ensure_ascii=False, allow_nan=True).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        if self.close_connection:  # tell the client so it reconnects instead of reusing a socket we will close
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)

    def _error(self, message, status=400):
        self._send_json({"ok": False, "error": str(message)}, status)

    @property
    def phone(self) -> bool:
        """True when this request arrived on the LAN (phone) listener, which requires a PIN session."""
        return bool(getattr(self.server, "phone", False))

    def _client_ip(self) -> str:
        try:
            return str(self.client_address[0])
        except Exception:
            return "?"

    def _send_json_headers(self, obj, status=200, extra_headers=None):
        data = json.dumps(obj, ensure_ascii=False, allow_nan=True).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)

    def _send_html(self, data: bytes, status=200):
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _redirect(self, location: str):
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()

    def _has_session(self) -> bool:
        return self.app.remote.session_ok(self.headers.get("Cookie"))

    def _login_required(self, want_html: bool):
        self.close_connection = True  # a body (if any) was not consumed
        if want_html:
            return self._redirect("/login")
        return self._send_json({"ok": False, "error": "login required", "login": "/login"}, 401)

    def _read_body(self, limit=MAX_BODY):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self.close_connection = True
            raise MinerError("invalid Content-Length")
        if n < 0 or n > limit:
            self.close_connection = True  # the body is left unread: do not let it be parsed as the next request
            raise MinerError("body too large", 413)
        raw = self.rfile.read(n) if n else b""
        if not raw.strip():
            return {}
        try:
            body = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
        except ValueError as e:
            raise MinerError(f"body must be valid JSON: {e}")
        if not isinstance(body, dict):
            raise MinerError("body must be a JSON object")
        return body

    def _check_mutation_allowed(self) -> bool:
        problem = None
        if self.headers.get("X-Control") != "1":
            problem = "missing X-Control header"
        elif self.phone and not self._phone_host_ok():
            # Host is what the phone typed / scanned. A page on another name that resolves to this PC (DNS
            # rebinding) carries that name here, so it is refused for anything that changes state.
            problem = "host not allowed: use the address shown in the app's Phone access settings"
        else:
            origin = self.headers.get("Origin")
            if origin and self.phone:
                # phone listener: Origin must match the Host the phone used (same host:port)
                o = urllib.parse.urlsplit(origin.strip())
                host = (self.headers.get("Host") or "").strip().lower()
                if o.scheme not in ("http", "https") or not host or o.netloc.lower() != host:
                    problem = "origin not allowed"
            elif origin:
                # desktop listener: 127.0.0.1 / localhost, or the same host:port the page was loaded from
                # (a Tailscale proxy or TCP passthrough presents the tailnet name / 100.x IP). A cross-site
                # page can never make its Origin equal our Host, so this stays CSRF-safe.
                port = self.app.port
                o = urllib.parse.urlsplit(origin.strip())
                host = (self.headers.get("Host") or "").strip().lower()
                ok = origin.rstrip("/").lower() in (f"http://127.0.0.1:{port}", f"http://localhost:{port}")
                ok = ok or (o.scheme in ("http", "https") and bool(host) and o.netloc.lower() == host)
                if not ok:
                    problem = "origin not allowed"
        if problem:
            self.close_connection = True  # the request body was not consumed: never let it become the next request
            self._error(problem, 403)
            return False
        return True

    def _phone_host_ok(self) -> bool:
        raw = (self.headers.get("Host") or "").strip().lower()
        if not raw:
            return False
        try:
            host = urllib.parse.urlsplit("//" + raw).hostname or ""
        except ValueError:
            return False
        return host in self.app.remote.allowed_hosts()

    def _query(self):
        parsed = urllib.parse.urlsplit(self.path)
        return parsed.path, urllib.parse.parse_qs(parsed.query)

    # ---- GET
    def do_GET(self):
        path, qs = self._query()
        try:
            if self.phone:
                return self._phone_get(path, qs)
            if path == "/login":
                return self._redirect("/")  # no PIN on the loopback listener
            if path == "/api/widget":
                # also on the loopback listener, so a Tailscale proxy of 4100 can feed the phone widget;
                # the token still gates it
                return self._widget(qs)
            if path.startswith("/api/"):
                return self._api_get(path, qs)
            return self._static(path)
        except MinerError as e:
            self._error(str(e), e.status)
        except Exception as e:
            self.app.log.exception("GET %s failed", path)
            self._error(f"internal error: {e}", 500)

    def _widget(self, qs):
        """Read-only widget document, gated by the widget token (KWGT cannot send cookies or headers)."""
        tok = (qs.get("token") or [""])[0]
        if not token_matches(tok, self.app.remote.widget_token()):
            self.close_connection = True
            return self._send_json({"ok": False, "error": "bad or missing token"}, 401)
        return self._send_json(widget_doc(self.app.state_doc()))

    def _phone_get(self, path, qs):
        """LAN listener: PIN session required for the app shell and every /api/*, except the widget (token)."""
        app = self.app
        if path == "/login":
            if self._has_session():
                return self._redirect("/")
            return self._send_html(app.login_page())
        if path == "/api/widget":
            return self._widget(qs)
        if path.startswith("/api/"):
            if not self._has_session():
                return self._login_required(want_html=False)
            return self._api_get(path, qs)
        # css/js/icons/manifest/sw are public (the login page needs them); the app shell itself needs a session,
        # decided on the *resolved* file so /./index.html, /index.html/ or /%69ndex.html cannot slip past
        return self._static(path, gate_shell=not self._has_session())

    def _api_get(self, path, qs):
        app = self.app
        if path == "/api/remote":
            return self._send_json(app.remote.status_doc())
        if path == "/api/health":
            return self._send_json({"ok": True, "version": VERSION, "port": app.port, "pid": os.getpid(),
                                    "observe": app.observe})
        if path == "/api/state":
            return self._send_json(app.state_doc())
        if path == "/api/history":
            rng = (qs.get("range") or ["1h"])[0]
            try:
                return self._send_json(app.store.history(rng))
            except ValueError as e:
                raise MinerError(str(e))
        if path == "/api/quotes":            # bedside watchlist (read-only, Yahoo, cached 30 s)
            syms = ",".join(qs.get("s") or []).split(",")
            return self._send_json({"quotes": quotesmod.quotes(syms)})
        if path == "/api/quotes/search":
            return self._send_json({"results": quotesmod.search((qs.get("q") or [""])[0])})
        if path == "/api/price":
            raw = (qs.get("days") or ["1"])[0]
            try:
                days = int(raw)
            except ValueError:
                days = -1
            if days not in PRICE_DAYS:
                raise MinerError(f"days must be one of {', '.join(str(d) for d in PRICE_DAYS)}")
            return self._send_json(app.price.doc(days, app.external.doc()))
        if path == "/api/difficulty":
            raw = (qs.get("days") or ["1"])[0]
            if raw not in ("0", "1", "7", "30"):
                raise MinerError("days must be one of 1, 7, 30, 0 (all)")
            return self._send_json(app.difficulty.series(int(raw)))
        if path == "/api/events":
            limit = _int_param(qs, "limit", 200, 1, 5000)
            return self._send_json({"events": app.store.events(limit)})
        if path == "/api/log":
            lines = _int_param(qs, "lines", 300, 1, 5000)
            return self._send_json({"lines": app.miner_log_tail(lines)})
        if path == "/api/settings":
            return self._send_json(app.public_settings(app.settings.get()))
        if path == "/api/profiles":
            s = app.settings.get()
            return self._send_json({"profiles": s["profiles"], "builtin": list(BUILTIN_PROFILES)})
        if path == "/api/autostart":
            return self._send_json({"installed": autostart_installed(), "task": TASK_NAME})
        if path == "/api/guardian":
            return self._send_json(app.guardian.doc())
        raise MinerError("not found", 404)

    # ---- POST
    def do_POST(self):
        path, _ = self._query()
        try:
            if not path.startswith("/api/"):
                raise MinerError("not found", 404)
            if not self._check_mutation_allowed():
                return
            if self.phone:
                if path == "/api/login":
                    body = self._read_body()
                    st, doc, cookie = self.app.remote.login(body.get("pin"), self._client_ip(),
                                                            self.headers.get("User-Agent", ""))
                    extra = {}
                    if cookie:
                        extra["Set-Cookie"] = cookie
                    if st == 429:
                        extra["Retry-After"] = str(doc.get("retry_after", 60))
                    return self._send_json_headers(doc, st, extra)
                if path == "/api/logout":
                    self._read_body()
                    self.app.remote.logout(self.headers.get("Cookie"))
                    return self._send_json_headers({"ok": True}, 200,
                                                   {"Set-Cookie": self.app.remote.sessions.clear_cookie_header()})
                if not self._has_session():
                    return self._login_required(want_html=False)
                if path == "/api/remote":
                    self.close_connection = True
                    raise MinerError("phone access settings can only be changed from the desktop app", 403)
            elif path in ("/api/login", "/api/logout"):
                raise MinerError("no login on the loopback listener", 404)
            body = self._read_body(MAX_BODY)
            return self._api_post(path, body)
        except MinerError as e:
            self._error(str(e), e.status)
        except SettingsError as e:
            self._error(str(e), 400)
        except Exception as e:
            self.app.log.exception("POST %s failed", path)
            self._error(f"internal error: {e}", 500)

    def _api_post(self, path, body):
        app, m = self.app, self.app.manager
        if app.observe and path.startswith(("/api/miner/", "/api/gpu/", "/api/profiles/apply", "/api/autostart",
                                            "/api/gaming", "/api/ai")):
            raise MinerError("refused: server is in observe (read-only) mode", 403)
        if path == "/api/miner/start":
            return self._send_json({"ok": True, "state": m.start(source="user")})
        if path == "/api/miner/stop":
            return self._send_json({"ok": True, "state": m.stop(source="user")})
        if path == "/api/miner/restart":
            return self._send_json({"ok": True, "state": m.restart("user requested", source="user")})
        if path.startswith("/api/gpu/"):
            rest = path[len("/api/gpu/"):]
            parts = rest.split("/")
            pci = urllib.parse.unquote(parts[0])
            if len(parts) == 2 and parts[1] == "reset":
                return self._send_json(m.reset_gpu(pci))
            if len(parts) == 1:
                restart = bool(body.pop("restart", False))
                return self._send_json(m.apply_gpu(pci, body, restart=restart))
            raise MinerError("not found", 404)
        if path == "/api/gaming":
            if "active" not in body or not isinstance(body["active"], bool):
                raise MinerError("active (bool) is required")
            res = m.set_gaming(body["active"], source="user")
            if not body["active"] and m.running:
                # 2026-11-24: Afterburner keeps holding the gaming profile's core offset (+250 on the 5070) after
                # the card goes back to mining, ~100 MHz / ~5 TH/s under the mining +350. Re-apply the mining
                # offsets through Afterburner, the same way AI mode does when mining resumes.
                app.ai.mining_clocks(source="gaming")
            return self._send_json(res)
        if path == "/api/ai":
            if "active" not in body or not isinstance(body["active"], bool):
                raise MinerError("active (bool) is required")
            return self._send_json(app.ai.set_active(body["active"], source="user"))
        if path == "/api/settings":
            return self._send_json(app.update_settings(body))
        if path == "/api/remote":
            return self._send_json(app.remote_update(body))
        if path == "/api/profiles":
            name = str(body.get("name") or "").strip()
            gpus = body.get("gpus")
            if not name or len(name) > 40:
                raise MinerError("name is required (max 40 chars)")
            if not isinstance(gpus, dict) or not gpus:
                raise MinerError("gpus must be an object of pci -> fields")
            from miner import validate_gpu_changes
            clean = {}
            for pci, fields in gpus.items():
                pci_n = gpumod.normalize_pci(str(pci))
                if not gpumod.PCI_CANON_RE.match(pci_n):
                    raise MinerError(f"{pci!r} is not a PCI id (expected hhhh:hh:hh)")
                if not isinstance(fields, dict):
                    raise MinerError(f"profile entry for {pci} must be an object")
                norm = validate_gpu_changes(fields, m.ranges_for(pci_n))
                norm.pop("enabled", None)  # a profile sets OC values, never which cards mine or their names
                norm.pop("label", None)
                if not norm:
                    raise MinerError(f"profile entry for {pci} has no power/offset/fan field")
                clean[pci_n] = norm

            def save(d):
                d["profiles"][name] = clean
            s = app.settings.mutate(save)
            app.store.add_event("info", "user", f"profile {name!r} saved")
            return self._send_json({"ok": True, "profiles": s["profiles"]})
        if path == "/api/profiles/delete":
            name = str(body.get("name") or "")
            if name in BUILTIN_PROFILES:
                raise MinerError(f"{name} is a built-in profile", 400)
            s = app.settings.get()
            if name not in s["profiles"]:
                raise MinerError("profile not found", 404)

            def rm(d):
                d["profiles"].pop(name, None)
            s = app.settings.mutate(rm)
            app.store.add_event("info", "user", f"profile {name!r} deleted")
            return self._send_json({"ok": True, "profiles": s["profiles"]})
        if path == "/api/profiles/apply":
            name = str(body.get("name") or "")
            return self._send_json(m.apply_profile(name, restart=bool(body.get("restart", False))))
        if path == "/api/guardian":
            if "enabled" not in body or not isinstance(body["enabled"], bool):
                raise MinerError("enabled (bool) is required")
            en = body["enabled"]

            def save(d):
                d["guardian"]["enabled"] = en
            app.settings.mutate(save)
            app.store.add_event("info", "user", f"guardian {'enabled' if en else 'disabled'}")
            return self._send_json({"ok": True, "guardian": app.guardian.doc()})
        if path == "/api/alerts/test":
            sent = app.alerts.notify("test", "test text: alerts are on. You'll hear from me if mining stops, a card "
                                             "dies, the pool loses shares, or a card gets stuck slow.", level="info")
            return self._send_json({"ok": True, "sent": sent})
        if path == "/api/autostart":
            if "enabled" not in body or not isinstance(body["enabled"], bool):
                raise MinerError("enabled (bool) is required")
            ok, out = autostart_install() if body["enabled"] else autostart_uninstall()
            app.store.add_event("info" if ok else "error", "user",
                                f"start with Windows {'installed' if body['enabled'] else 'removed'}"
                                + ("" if ok else f" FAILED: {out}"))
            if not ok:
                raise MinerError(f"schtasks failed: {out or 'unknown error (needs an elevated server)'}", 500)
            return self._send_json({"ok": True, "installed": autostart_installed()})
        raise MinerError("not found", 404)

    # ---- static
    def _static(self, path, gate_shell: bool = False):
        if path in ("", "/"):
            path = "/index.html"
        rel = posixpath.normpath(urllib.parse.unquote(path)).lstrip("/")
        if rel.startswith("..") or "\\" in rel or ":" in rel:
            return self._error("not found", 404)
        base = os.path.abspath(self.app.static_dir)
        full = os.path.abspath(os.path.join(base, *rel.split("/")))
        if not (full == base or full.startswith(base + os.sep)):
            return self._error("not found", 404)
        if os.path.isdir(full):
            full = os.path.join(full, "index.html")
        if gate_shell and os.path.normcase(full) == os.path.normcase(os.path.join(base, "index.html")):
            return self._login_required(want_html=True)  # phone listener without a session
        if not os.path.isfile(full):
            if rel == "index.html":
                data = PLACEHOLDER_HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            return self._error("not found", 404)
        ctype, _ = mimetypes.guess_type(full)
        if full.endswith(".js") or full.endswith(".mjs"):
            ctype = "text/javascript"
        elif full.endswith(".css"):
            ctype = "text/css"
        elif full.endswith(".html"):
            ctype = "text/html; charset=utf-8"
        elif full.endswith(".json"):
            ctype = "application/json"
        elif full.endswith(".svg"):
            ctype = "image/svg+xml"
        elif full.endswith(".webmanifest"):
            ctype = "application/manifest+json"  # PWA manifest; Windows' mimetypes table does not know it
        with open(full, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype or "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)


def _reject_constant(name):
    raise ValueError(f"NaN/Infinity ({name}) is not allowed in a request body")


def _int_param(qs, key, default, lo, hi) -> int:
    raw = (qs.get(key) or [str(default)])[0]
    try:
        return max(lo, min(hi, int(raw)))
    except ValueError:
        raise MinerError(f"{key} must be an integer")


def make_handler(app: App):
    return type("BoundHandler", (Handler,), {"app": app})


# ---- main -----------------------------------------------------------------------------------------------------
def health_answers(port: int, timeout: float = 2.0) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=timeout) as r:
            doc = json.loads(r.read().decode("utf-8", "replace"))
        return bool(doc.get("ok"))
    except Exception:
        return False


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Mining Control server")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--no-autostart", action="store_true", help="do not start mining automatically")
    ap.add_argument("--observe", action="store_true",
                    help="read-only: adopt/observe the miner but refuse every start/stop/OC change (guardian idle)")
    ap.add_argument("--remote-bind", default=None,
                    help="override the phone listener's bind address (tests: 127.0.0.1); env CONTROL_REMOTE_BIND")
    ap.add_argument("--remote-port", type=int, default=None,
                    help="override the phone listener's port (0 = any free); env CONTROL_REMOTE_PORT")
    ap.add_argument("--no-netsh", action="store_true",
                    help="never touch the Windows Firewall (tests); env CONTROL_NO_NETSH=1")
    ap.add_argument("--install-autostart", action="store_true")
    ap.add_argument("--uninstall-autostart", action="store_true")
    args = ap.parse_args(argv)

    if args.install_autostart or args.uninstall_autostart:
        ok, out = autostart_install() if args.install_autostart else autostart_uninstall()
        print(out or ("ok" if ok else "failed"))
        return 0 if ok else 1

    paths = Paths()
    log = setup_logging(paths)
    if health_answers(args.port):
        log.info("another instance already answers on port %d; exiting quietly", args.port)
        return 0

    app = App(args.port, paths, log, no_autostart=args.no_autostart, observe=args.observe,
              remote_bind=args.remote_bind, remote_port=args.remote_port,
              no_netsh=True if args.no_netsh else None)
    handler = make_handler(app)
    try:
        httpd = ThreadingHTTPServer(("127.0.0.1", args.port), handler)
    except OSError as e:
        log.error("cannot bind 127.0.0.1:%d: %s", args.port, e)
        return 2
    httpd.daemon_threads = True
    log.info("Mining Control %s listening on http://127.0.0.1:%d (home %s)%s", VERSION, args.port, paths.home,
             " [OBSERVE MODE]" if args.observe else "")
    app.boot()

    def _stop(*_):
        log.info("shutdown requested; leaving the miner running")
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    try:
        signal.signal(signal.SIGINT, _stop)
        signal.signal(signal.SIGTERM, _stop)
        if hasattr(signal, "SIGBREAK"):
            signal.signal(signal.SIGBREAK, _stop)
    except Exception:
        pass
    try:
        httpd.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            app.shutdown()
        except Exception:
            log.exception("shutdown error")
        httpd.server_close()
        log.info("server stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
