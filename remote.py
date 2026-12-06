"""remote.py - phone access (SPEC-PHONE.md): PIN hashing, sessions, rate limiting, LAN IP detection, the
Windows Firewall rule, and the second (LAN) listener that serves the same handler behind a PIN login.

Nothing here touches the miner. The PIN is never stored: settings.json keeps only PBKDF2-SHA256(pin, salt).

Test/observe overrides (CLI flags in server.py or env vars):
  CONTROL_REMOTE_BIND   address the phone listener binds instead of the LAN IP (e.g. 127.0.0.1)
  CONTROL_REMOTE_PORT   port instead of settings.remote.port (0 = any free port)
  CONTROL_NO_NETSH=1    never run netsh (firewall add/remove become no-ops that report dry_run)
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import socket
import threading
import time
from http.server import ThreadingHTTPServer

from settings import atomic_write_json

PBKDF2_ITERATIONS = 200_000
PIN_RE = re.compile(r"^\d{4,8}$")
COOKIE_NAME = "mc_session"
FIREWALL_RULE = "Mining Control (phone)"
RATE_LIMIT_FAILS = 5
RATE_LIMIT_WINDOW_S = 600
RATE_LIMIT_MAX_KEYS = 512       # bound the per-IP table (a LAN client cycling source addresses)
MAX_SESSIONS = 50               # phones logged in at once; the oldest is dropped beyond this
PHONE_SOCKET_TIMEOUT_S = 60     # idle keep-alive / slowloris connections on the LAN listener are dropped
LAN_PROBE = ("10.255.255.255", 1)
NO_LAN_IP_MSG = ("no LAN IPv4 address detected (is the PC connected to Wi-Fi/Ethernet?); "
                 "connect it to the home network and try again")


class RemoteError(ValueError):
    """A user-facing phone-access problem (400)."""


# ---- PIN -------------------------------------------------------------------------------------------------
def valid_pin(pin) -> bool:
    return isinstance(pin, str) and bool(PIN_RE.match(pin))


def make_salt() -> str:
    return secrets.token_hex(16)


def hash_pin(pin: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), bytes.fromhex(salt), PBKDF2_ITERATIONS).hex()


def verify_pin(pin, salt: str, pin_hash: str) -> bool:
    """Constant-time compare. False for an unset PIN, a non-string, or a malformed salt."""
    if not isinstance(pin, str) or not salt or not pin_hash:
        return False
    try:
        cand = hash_pin(pin, salt)
    except ValueError:
        return False
    return hmac.compare_digest(cand, pin_hash)


def make_widget_token() -> str:
    return secrets.token_urlsafe(24)


def token_matches(given, expected: str) -> bool:
    if not expected or not isinstance(given, str):
        return False
    return hmac.compare_digest(given.encode("utf-8"), expected.encode("utf-8"))


# ---- LAN IP ----------------------------------------------------------------------------------------------
def usable_lan_ip(ip) -> bool:
    """An IPv4 literal a phone on the LAN could reach: not loopback / link-local (169.254, no DHCP) / unspecified."""
    try:
        a = ipaddress.IPv4Address(str(ip))
    except (ValueError, TypeError):
        return False
    return not (a.is_loopback or a.is_link_local or a.is_unspecified or a.is_multicast)


def detect_lan_ip() -> str:
    """Primary LAN IPv4 via the UDP-connect trick (no packet is ever sent). "" when there is none
    (no network, only link-local): callers must treat that as "phone access unavailable", never bind loopback."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    except OSError:
        return ""
    try:
        s.connect(LAN_PROBE)
        ip = s.getsockname()[0]
        return ip if usable_lan_ip(ip) else ""
    except OSError:
        return ""
    finally:
        s.close()


# ---- rate limiting -----------------------------------------------------------------------------------------
class RateLimiter:
    """N failed attempts per key within a sliding window -> blocked until the oldest failure ages out."""

    def __init__(self, max_fails: int = RATE_LIMIT_FAILS, window_s: float = RATE_LIMIT_WINDOW_S, clock=time.time):
        self.max_fails = max_fails
        self.window_s = window_s
        self.clock = clock
        self._lock = threading.Lock()
        self._fails: dict[str, list[float]] = {}

    def _prune(self, key: str, now: float) -> list[float]:
        if len(self._fails) >= RATE_LIMIT_MAX_KEYS:
            self._prune_all(now)
        lst = [t for t in self._fails.get(key, []) if now - t < self.window_s]
        if lst:
            self._fails[key] = lst
        else:
            self._fails.pop(key, None)
        return lst

    def _prune_all(self, now: float) -> None:
        """Bound memory: drop every aged-out entry, then (if still too many keys) the ones with the fewest fails."""
        for k in list(self._fails):
            live = [t for t in self._fails[k] if now - t < self.window_s]
            if live:
                self._fails[k] = live
            else:
                del self._fails[k]
        if len(self._fails) > RATE_LIMIT_MAX_KEYS:
            for k in sorted(self._fails, key=lambda k: (len(self._fails[k]), self._fails[k][-1]))[
                    :len(self._fails) - RATE_LIMIT_MAX_KEYS]:
                del self._fails[k]

    def size(self) -> int:
        with self._lock:
            return len(self._fails)

    def retry_after(self, key: str) -> int:
        """0 when the key may try; else seconds until it may."""
        now = self.clock()
        with self._lock:
            lst = self._prune(key, now)
            if len(lst) < self.max_fails:
                return 0
            return max(1, int(self.window_s - (now - lst[0])) + 1)

    def blocked(self, key: str) -> bool:
        return self.retry_after(key) > 0

    def record_failure(self, key: str) -> int:
        now = self.clock()
        with self._lock:
            lst = self._prune(key, now)
            lst.append(now)
            self._fails[key] = lst
            return len(lst)

    def reset(self, key: str) -> None:
        with self._lock:
            self._fails.pop(key, None)


# ---- sessions --------------------------------------------------------------------------------------------
def parse_cookies(header) -> dict:
    out = {}
    if not header:
        return out
    for part in str(header).split(";"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        out[k.strip()] = v.strip().strip('"')
    return out


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class SessionStore:
    """Random 32-byte tokens; only sha256(token) is persisted (data/sessions.json) so phones survive restarts."""

    def __init__(self, path: str | None, hours: float, clock=time.time, log=None):
        self.path = path
        self.hours = float(hours)
        self.clock = clock
        self.log = log
        self._lock = threading.Lock()
        self._sessions: dict[str, dict] = {}
        self._load()

    # persistence
    def _load(self):
        if not self.path or not os.path.exists(self.path):
            return
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                doc = json.load(f)
            sess = doc.get("sessions") if isinstance(doc, dict) else None
            if isinstance(sess, dict):
                self._sessions = {str(k): v for k, v in sess.items() if isinstance(v, dict)}
        except Exception as e:
            if self.log:
                self.log.warning("sessions.json unreadable (%s); starting empty", e)
            self._sessions = {}
        self._prune(self.clock())

    def _save(self):
        if not self.path:
            return
        try:
            atomic_write_json(self.path, {"sessions": self._sessions})
        except OSError as e:
            if self.log:
                self.log.error("cannot save sessions.json: %s", e)

    @staticmethod
    def _expires(entry) -> float:
        """A damaged entry (non-numeric / missing expiry) counts as expired instead of crashing the server."""
        try:
            v = float(entry.get("expires", 0))
        except (TypeError, ValueError):
            return 0.0
        return v if v == v else 0.0  # NaN -> expired

    def _prune(self, now: float):
        dead = [k for k, v in self._sessions.items() if self._expires(v) <= now]
        for k in dead:
            self._sessions.pop(k, None)
        if len(self._sessions) > MAX_SESSIONS:  # oldest first
            for k in sorted(self._sessions, key=lambda k: self._expires(self._sessions[k]))[
                    :len(self._sessions) - MAX_SESSIONS]:
                self._sessions.pop(k, None)
                dead.append(k)
        return bool(dead)

    # api
    def create(self, ip: str = "", ua: str = "") -> str:
        token = secrets.token_urlsafe(32)
        now = self.clock()
        with self._lock:
            self._sessions[_digest(token)] = {"created": now, "expires": now + self.hours * 3600.0,
                                              "ip": str(ip)[:64], "ua": str(ua)[:120]}
            self._prune(now)
            self._save()
        return token

    def valid(self, token) -> bool:
        if not isinstance(token, str) or not token:
            return False
        now = self.clock()
        with self._lock:
            entry = self._sessions.get(_digest(token))
            if not entry:
                return False
            if self._expires(entry) <= now:
                if self._prune(now):
                    self._save()
                return False
            return True

    def revoke(self, token) -> bool:
        if not isinstance(token, str) or not token:
            return False
        with self._lock:
            gone = self._sessions.pop(_digest(token), None) is not None
            if gone:
                self._save()
            return gone

    def revoke_all(self) -> int:
        with self._lock:
            n = len(self._sessions)
            self._sessions = {}
            self._save()
            return n

    def count(self) -> int:
        with self._lock:
            self._prune(self.clock())
            return len(self._sessions)

    def cookie_header(self, token: str) -> str:
        return (f"{COOKIE_NAME}={token}; Path=/; HttpOnly; SameSite=Lax; "
                f"Max-Age={int(self.hours * 3600)}")

    @staticmethod
    def clear_cookie_header() -> str:
        return f"{COOKIE_NAME}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"


# ---- Windows Firewall ------------------------------------------------------------------------------------------
def _check_port(port) -> int:
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        raise ValueError(f"port must be an integer 1-65535, not {port!r}")
    return port


def firewall_add_cmd(port: int) -> list[str]:
    # argv list, never a shell string: the only variable part is the validated integer port
    return ["netsh", "advfirewall", "firewall", "add", "rule", f"name={FIREWALL_RULE}", "dir=in", "action=allow",
            "protocol=TCP", f"localport={_check_port(port)}", "profile=private"]


def firewall_delete_cmd() -> list[str]:
    return ["netsh", "advfirewall", "firewall", "delete", "rule", f"name={FIREWALL_RULE}"]


def firewall_show_cmd() -> list[str]:
    return ["netsh", "advfirewall", "firewall", "show", "rule", f"name={FIREWALL_RULE}"]


def firewall_add_ok(returncode: int, output: str) -> bool:
    """netsh exits 0 on success; 'already exists' is fine too (rule present)."""
    if returncode == 0:
        return True
    return "already exist" in (output or "").lower()


def firewall_delete_ok(returncode: int, output: str) -> bool:
    if returncode == 0:
        return True
    return "no rules match" in (output or "").lower()


def firewall_rule_present(output: str) -> bool:
    """Parse `netsh advfirewall firewall show rule name=...` output."""
    low = (output or "").lower()
    if "no rules match" in low:
        return False
    return "rule name:" in low or FIREWALL_RULE.lower() in low


def netsh_disabled() -> bool:
    return os.environ.get("CONTROL_NO_NETSH", "").strip() not in ("", "0", "false", "no")


class PhoneHTTPServer(ThreadingHTTPServer):
    """LAN listener socket. HTTPServer sets SO_REUSEADDR, which on Windows lets a second process bind a port
    that is already in use (silently, and then who gets the connections is undefined). The phone listener
    must fail loudly instead, so it binds exclusively."""
    allow_reuse_address = False
    daemon_threads = True
    phone = True  # the handler checks this to enforce PIN sessions

    def server_bind(self):
        excl = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
        if excl is not None:
            self.socket.setsockopt(socket.SOL_SOCKET, excl, 1)
        super().server_bind()


# ---- the listener + manager -------------------------------------------------------------------------------------
class RemoteManager:
    """Owns the phone listener, sessions and rate limiter. `runner(cmd) -> (returncode, output)` runs netsh;
    pass a fake in tests, or None with CONTROL_NO_NETSH=1 / dry_run=True to never call it."""

    def __init__(self, settings, store, paths, log, make_handler, runner=None, bind_override=None,
                 port_override=None, dry_run=None, clock=time.time):
        self.settings = settings
        self.store = store
        self.paths = paths
        self.log = log
        self.make_handler = make_handler
        self.runner = runner or self._default_runner
        self.bind_override = bind_override if bind_override is not None else (
            os.environ.get("CONTROL_REMOTE_BIND", "").strip() or None)
        po = port_override if port_override is not None else os.environ.get("CONTROL_REMOTE_PORT", "").strip()
        if po in (None, ""):
            self.port_override = None
        else:
            try:
                self.port_override = int(po)
            except (TypeError, ValueError):
                raise ValueError(f"remote port override must be an integer, not {po!r}")
            if not (0 <= self.port_override <= 65535):
                raise ValueError(f"remote port override must be 0-65535, not {self.port_override}")
        self.dry_run = netsh_disabled() if dry_run is None else bool(dry_run)
        self.clock = clock
        self._lock = threading.RLock()
        self._httpd = None
        self._thread = None
        self._bound = None  # (ip, port) actually bound
        self._retry_timer = None
        self._retries_left = 0
        self.sessions = SessionStore(paths.sessions, settings.get()["remote"]["session_hours"], clock, log)
        self.limiter = RateLimiter(clock=clock)
        self._fw_cache = (0.0, None)

    # ---- helpers
    @staticmethod
    def _default_runner(cmd):
        import gpu as gpumod
        cp = gpumod.run(cmd, timeout=20)
        return cp.returncode, (cp.stdout or "") + (cp.stderr or "")

    def cfg(self) -> dict:
        return self.settings.get()["remote"]

    def lan_ip(self) -> str:
        return detect_lan_ip()

    def bind_host(self) -> str:
        """The address the listener binds / phones use, or "" when there is no LAN address right now."""
        return self.bind_override or self.cfg()["bind"] or self.lan_ip()

    def bind_address(self) -> tuple[str, int]:
        """Raises RemoteError (a 400 for the UI) when the machine has no LAN IPv4 to bind."""
        c = self.cfg()
        host = self.bind_host()
        if not host:
            raise RemoteError(NO_LAN_IP_MSG)
        port = self.port_override if self.port_override is not None else int(c["port"])
        return host, port

    def public_host(self) -> str:
        """host:port phones use ("" without a LAN address); after a bind to port 0 (tests) the real port."""
        if self._bound:
            return f"{self._bound[0]}:{self._bound[1]}"
        try:
            h, p = self.bind_address()
        except RemoteError:
            return ""
        return f"{h}:{p}"

    def allowed_hosts(self) -> set[str]:
        """Host header values (without port) a request on the phone listener may carry for a mutating call:
        the bound/LAN address, the configured bind, and this machine's name. Anything else (a DNS-rebinding
        page on some attacker domain that resolves to this PC) is refused by the handler."""
        out = set()
        for h in (self._bound[0] if self._bound else "", self.bind_override or "", self.cfg()["bind"]):
            if h:
                out.add(h.lower())
        try:
            name = socket.gethostname().lower()
            if name:
                out.update({name, name + ".local"})
        except OSError:
            pass
        return out

    @property
    def listening(self) -> bool:
        return self._httpd is not None

    @property
    def bound(self):
        return self._bound

    def pin_set(self) -> bool:
        c = self.cfg()
        return bool(c["pin_hash"] and c["pin_salt"])

    def check_pin(self, pin) -> bool:
        c = self.cfg()
        return verify_pin(pin, c["pin_salt"], c["pin_hash"])

    def widget_token(self) -> str:
        return self.cfg()["widget_token"]

    def ensure_widget_token(self) -> str:
        tok = self.widget_token()
        if tok:
            return tok
        new = make_widget_token()

        def save(d):
            if not d["remote"]["widget_token"]:
                d["remote"]["widget_token"] = new
        return self.settings.mutate(save)["remote"]["widget_token"]

    # ---- settings changes (called from POST /api/remote)
    def set_pin(self, pin) -> None:
        if not valid_pin(pin):
            raise RemoteError("PIN must be 4-8 digits")
        salt = make_salt()
        h = hash_pin(pin, salt)

        def save(d):
            d["remote"]["pin_salt"] = salt
            d["remote"]["pin_hash"] = h
            if not d["remote"]["widget_token"]:
                d["remote"]["widget_token"] = make_widget_token()
        with self._lock:
            self.settings.mutate(save)
            n = self.sessions.revoke_all()
        self.store.add_event("info", "user", f"phone PIN set ({n} phone session(s) signed out)")

    def regenerate_widget_token(self) -> str:
        new = make_widget_token()

        def save(d):
            d["remote"]["widget_token"] = new
        with self._lock:
            self.settings.mutate(save)
        self.store.add_event("info", "user", "widget token regenerated")
        return new

    def set_enabled(self, enabled: bool) -> dict:
        """Settings flag and listener change together under one lock, so two overlapping toggles can never
        leave `enabled` and `listening` disagreeing. A failed bind rolls the flag back and raises."""
        enabled = bool(enabled)

        def save(d):
            d["remote"]["enabled"] = enabled

        with self._lock:
            if enabled and not self.pin_set():
                raise RemoteError("set a PIN before enabling phone access")
            self._cancel_retry()
            if enabled:
                self.bind_address()  # RemoteError (no LAN IP) before anything is written
                self.settings.mutate(save)
                self.ensure_widget_token()
                try:
                    self.start_listener()
                except (OSError, OverflowError, ValueError) as e:
                    self.settings.mutate(lambda d: d["remote"].__setitem__("enabled", False))
                    self.store.add_event("error", "user", f"phone access NOT enabled: cannot listen: {e}")
                    raise
                ok, out = self.firewall_add()
                self.store.add_event("info" if ok else "warn", "user",
                                     f"phone access enabled on http://{self.public_host()}/"
                                     + ("" if ok else f" (firewall rule failed: {out})"))
            else:
                self.settings.mutate(save)
                self.stop_listener()
                ok, out = self.firewall_delete()
                self.store.add_event("info" if ok else "warn", "user",
                                     "phone access disabled" + ("" if ok else f" (firewall rule removal failed: {out})"))
            return self.status_doc()

    # ---- firewall
    def firewall_add(self) -> tuple[bool, str]:
        port = self._bound[1] if self._bound else self.bind_address()[1]  # the port phones actually reach
        if self.dry_run:
            self._fw_cache = (0.0, None)
            return True, "dry-run"
        try:
            rc, out = self.runner(firewall_add_cmd(port))
        except Exception as e:
            return False, str(e)
        self._fw_cache = (0.0, None)
        ok = firewall_add_ok(rc, out)
        (self.log.info if ok else self.log.warning)("firewall add rule rc=%s: %s", rc, (out or "").strip()[:200])
        return ok, (out or "").strip()

    def firewall_delete(self) -> tuple[bool, str]:
        if self.dry_run:
            self._fw_cache = (0.0, None)
            return True, "dry-run"
        try:
            rc, out = self.runner(firewall_delete_cmd())
        except Exception as e:
            return False, str(e)
        self._fw_cache = (0.0, None)
        ok = firewall_delete_ok(rc, out)
        (self.log.info if ok else self.log.warning)("firewall delete rule rc=%s: %s", rc, (out or "").strip()[:200])
        return ok, (out or "").strip()

    def firewall_present(self) -> bool:
        """Cached 30 s: GET /api/remote is polled by the settings drawer."""
        if self.dry_run:
            return False
        ts, val = self._fw_cache
        now = self.clock()
        if val is not None and now - ts < 30:
            return val
        try:
            rc, out = self.runner(firewall_show_cmd())
            val = rc == 0 and firewall_rule_present(out)
        except Exception:
            val = False
        self._fw_cache = (now, val)
        return val

    # ---- listener lifecycle
    def phone_handler_class(self):
        """The bound handler with a socket timeout: an idle keep-alive or a slowloris client on the LAN gets its
        thread back after PHONE_SOCKET_TIMEOUT_S instead of holding it forever (the loopback handler is untouched)."""
        return type("PhoneHandler", (self.make_handler(),), {"timeout": PHONE_SOCKET_TIMEOUT_S})

    def start_listener(self) -> tuple[str, int]:
        with self._lock:
            if self._httpd is not None:
                return self._bound
            host, port = self.bind_address()
            httpd = PhoneHTTPServer((host, port), self.phone_handler_class())
            self._httpd = httpd
            self._bound = (host, httpd.server_address[1])
            self._thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.5},
                                            name="phone-listener", daemon=True)
            self._thread.start()
            self.log.info("phone listener on http://%s:%d/", *self._bound)
            return self._bound

    def stop_listener(self) -> None:
        with self._lock:
            httpd, self._httpd = self._httpd, None
            thread, self._thread = self._thread, None
            self._bound = None
            if httpd is None:
                return
            # still under the lock: the loopback listener is a different server, so no request handled here
            # can need this lock, and holding it keeps start/stop strictly serialised
            try:
                httpd.shutdown()
                httpd.server_close()
            except Exception:
                self.log.exception("phone listener shutdown error")
            if thread:
                thread.join(timeout=5)
            self.log.info("phone listener stopped")

    # ---- boot (server start) with a retry while the network is not up yet
    BOOT_RETRY_S = 30
    BOOT_RETRIES = 40  # 20 min: a logon-time start on Wi-Fi may precede the network

    def boot(self) -> None:
        """On server start: bring the listener back if enabled (firewall rule re-added if missing).
        Without a LAN address yet (Wi-Fi not up) it retries every BOOT_RETRY_S for BOOT_RETRIES times."""
        with self._lock:
            self._retries_left = self.BOOT_RETRIES
            self._boot_attempt(first=True)

    def _boot_attempt(self, first: bool = False) -> None:
        with self._lock:
            self._retry_timer = None
            c = self.cfg()
            if not c["enabled"] or self._httpd is not None:
                return
            if not self.pin_set():
                self.log.warning("remote.enabled but no PIN set; phone listener not started")
                return
            try:
                self.start_listener()
            except RemoteError as e:
                if first:
                    self.log.warning("phone listener not started: %s; retrying every %d s", e, self.BOOT_RETRY_S)
                    self.store.add_event("warn", "system", f"phone listener waiting for the network: {e}")
                self._schedule_retry()
                return
            except (OSError, OverflowError, ValueError) as e:
                self.log.error("phone listener cannot bind %s: %s", self.bind_host(), e)
                self.store.add_event("error", "system", f"phone listener failed to start: {e}")
                return
            if not first:
                self.store.add_event("info", "system", f"phone listener started on http://{self.public_host()}/")
            if not self.dry_run and not self.firewall_present():
                self.firewall_add()

    def _schedule_retry(self) -> None:
        if self._retries_left <= 0:
            self.log.error("phone listener gave up waiting for a LAN address")
            self.store.add_event("error", "system", "phone listener gave up waiting for a LAN address; "
                                 "toggle phone access off and on once the PC is on the network")
            return
        self._retries_left -= 1
        t = threading.Timer(self.BOOT_RETRY_S, self._boot_attempt)
        t.daemon = True
        t.name = "phone-listener-retry"
        self._retry_timer = t
        t.start()

    def _cancel_retry(self) -> None:
        t, self._retry_timer = self._retry_timer, None
        if t:
            t.cancel()

    def shutdown(self) -> None:
        with self._lock:
            self._cancel_retry()
            self.stop_listener()

    # ---- login flow
    def login(self, pin, client_ip: str, ua: str = "") -> tuple[int, dict, str | None]:
        """Returns (status, body, set_cookie_header|None)."""
        wait = self.limiter.retry_after(client_ip)
        if wait:
            return 429, {"ok": False, "error": f"too many attempts; try again in {wait} s", "retry_after": wait}, None
        if not self.pin_set():
            return 503, {"ok": False, "error": "no PIN is set on the desktop app"}, None
        # a malformed PIN can never match a stored one: refuse it before spending 200k PBKDF2 rounds on it
        if not valid_pin(pin) or not self.check_pin(pin):
            n = self.limiter.record_failure(client_ip)
            self.store.add_event("warn", "system", f"phone login failed from {client_ip} ({n}/{RATE_LIMIT_FAILS})")
            self.log.warning("phone login failed from %s (%d/%d)", client_ip, n, RATE_LIMIT_FAILS)
            return 401, {"ok": False, "error": "wrong PIN"}, None
        self.limiter.reset(client_ip)
        token = self.sessions.create(client_ip, ua)
        self.store.add_event("info", "system", f"phone logged in from {client_ip}")
        return 200, {"ok": True, "session_hours": self.sessions.hours}, self.sessions.cookie_header(token)

    def session_ok(self, cookie_header) -> bool:
        return self.sessions.valid(parse_cookies(cookie_header).get(COOKIE_NAME))

    def logout(self, cookie_header) -> bool:
        return self.sessions.revoke(parse_cookies(cookie_header).get(COOKIE_NAME))

    # ---- documents
    def status_doc(self) -> dict:
        c = self.cfg()
        host = self.public_host()
        lan_ip = self.bind_host()
        tok = c["widget_token"]
        port = int(host.rsplit(":", 1)[1]) if host else (
            self.port_override if self.port_override is not None else int(c["port"]))
        doc = {
            "enabled": bool(c["enabled"]),
            "url": f"http://{host}/" if host else "",
            "lan_ip": lan_ip,
            "port": port,
            "pin_set": self.pin_set(),
            "widget_url": f"http://{host}/api/widget?token={tok}" if (tok and host) else "",
            "firewall_rule": self.firewall_present(),
            "listening": self.listening,
            "sessions": self.sessions.count(),
            "session_hours": c["session_hours"],
            "netsh": "dry-run" if self.dry_run else "live",
        }
        if not host:
            doc["error"] = NO_LAN_IP_MSG
        return doc


def widget_doc(state: dict) -> dict:
    """Compact, KWGT-friendly document built from a full /api/state document."""
    miner = state.get("miner") or {}
    summ = state.get("summary") or {}
    ext = state.get("external") or {}
    acct = ext.get("account") or {}
    earn = state.get("earnings") or {}
    guard = state.get("guardian") or {}

    def r(v, nd=2):
        try:
            f = float(v)
        except (TypeError, ValueError):
            return 0.0
        return round(f, nd) if f == f else 0.0  # NaN -> 0

    gpus = []
    for g in state.get("gpus") or []:
        gpus.append({"label": g.get("label") or g.get("name") or g.get("pci") or "",
                     "hashrate_ths": r(r(g.get("hashrate"), 6) / 1e12),
                     "temp_c": r(g.get("temp_c"), 0), "power_w": r(g.get("power_w"), 0),
                     "fan_pct": r(g.get("fan_pct"), 0)})
    return {
        "ts": int(state.get("ts") or 0),
        "state": str(miner.get("state") or "unknown"),
        "hashrate_ths": r(r(summ.get("hashrate"), 6) / 1e12),
        "cad_day": r(earn.get("cad_day")),
        "prl_usd": r(ext.get("prl_usd"), 4),
        "balance_prl": r(acct.get("balance_prl"), 4),
        "guardian": str(guard.get("state") or "idle"),
        "gpus": gpus,
    }
