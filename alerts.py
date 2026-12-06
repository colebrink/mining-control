"""alerts.py - notice the losses nobody sees, and text me about them.

Checked once a minute in its own thread:
  1. Rig down: the miner should be mining (not stopped by me, not in AI mode) but hasn't been for down_min.
     Texts once, and again when it's back.
  2. Card down: the miner runs but an enabled card has had no hashrate for down_min (the 2026-11-12 dead 5070).
  3. Reboot: the PC restarted (Windows Update...). Texts once mining is back, with both times.
  4. Pool check (every 10 min): Kryptex's 3 h hashrate vs the rig's own 3 h average, only when the rig mined
     >= 97% of those 3 h. Below pool_ratio on 3 checks in a row = shares are being lost somewhere.
  5. Slow card: hourly medians of each card's live hashrate, kept per (card, power limit, core offset, screen
     on/off) for 14 days. Two hours in a row more than slow_pct below that setup's usual (p75 of past hours)
     = the stuck-clock state from 2026-11-14 that only a reboot fixed.
doc() also reports uptime (today / 7 days) for the UI. Texts go through notify.py, at most max_texts_per_day.
"""
from __future__ import annotations

import copy
import ctypes
import datetime
import json
import os
import statistics
import threading
import time

from settings import atomic_write_json

TICK_S = 60
POOL_EVERY_S = 600
HOUR_S = 3600
BASELINE_DAYS = 14
MIN_BASELINE_HOURS = 24
TEXT_COOLDOWN_S = {"pool": 12 * HOUR_S, "slow": 24 * HOUR_S}


def os_boot_ts(now: float) -> float:
    try:
        return now - ctypes.windll.kernel32.GetTickCount64() / 1000.0
    except Exception:
        return 0.0


def local_midnight(now: float) -> float:
    return datetime.datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def hm(ts: float) -> str:
    return datetime.datetime.fromtimestamp(ts).strftime("%-I:%M %p" if os.name != "nt" else "%#I:%M %p")


def p75(vals):
    s = sorted(vals)
    return s[min(len(s) - 1, int(round(0.75 * (len(s) - 1))))]


class Alerts:
    def __init__(self, observe, get_settings, store, external_doc, screen_doc, state_path, log, event,
                 send=None, clock=time.time, boot_ts=os_boot_ts):
        self.observe, self.get_settings, self.store = observe, get_settings, store
        self.external_doc, self.screen_doc = external_doc, screen_doc
        self.state_path, self.log, self.event = state_path, log, event
        self.send, self.clock, self.boot_ts = send, clock, boot_ts
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._down_since = None
        self._down_alerted = False
        self._gpu_down = {}            # pci -> {"since": ts, "alerted": bool}
        self._pool_bad = 0
        self._last_pool = 0.0
        self.pool_check = None
        self._buf = {}                 # pci -> {"key": str, "start": ts, "vals": [H/s]}
        self._slow_streak = {}         # key -> consecutive slow hours
        self.st = {"baselines": {}, "texts": [], "cooldown": {}, "boot_notified": 0.0}
        self._load()

    # ---- persistence
    def _load(self):
        try:
            if os.path.exists(self.state_path):
                with open(self.state_path, "r", encoding="utf-8") as f:
                    saved = json.load(f)
                if isinstance(saved, dict):
                    self.st.update({k: saved[k] for k in self.st if k in saved})
        except Exception as e:
            self.log.warning("alerts state unreadable: %s", e)

    def _save(self):
        try:
            with self._lock:
                snap = copy.deepcopy(self.st)
            atomic_write_json(self.state_path, snap)
        except Exception as e:
            self.log.warning("alerts state write failed: %s", e)

    # ---- thread
    def start(self):
        if not self._thread:
            self._thread = threading.Thread(target=self._loop, name="alerts", daemon=True)
            self._thread.start()

    def stop(self):
        self._stop.set()

    def _loop(self):
        while not self._stop.wait(TICK_S):
            try:
                self.tick()
            except Exception:
                self.log.exception("alerts tick failed")

    # ---- texting
    def notify(self, kind: str, text: str, level: str = "warn") -> bool:
        """Log the alert; text it unless texts are off, the daily cap is hit, or this kind is cooling down."""
        now = self.clock()
        cfg = self.get_settings()["alerts"]
        self.event(level, "alerts", text)
        with self._lock:
            self.st["texts"] = [t for t in self.st["texts"] if t[0] > now - 86400]
            sent_24h = len(self.st["texts"])
            cool_until = self.st["cooldown"].get(kind, 0)
        if not cfg["texts"] or not self.send:
            return False
        if now < cool_until:
            return False
        if sent_24h >= cfg["max_texts_per_day"]:
            self.event("info", "alerts", f"text not sent (daily cap {cfg['max_texts_per_day']} reached)")
            return False
        try:
            self.send("Mining Control: " + text)
        except Exception as e:
            self.event("error", "alerts", f"text failed: {e}")
            return False
        with self._lock:
            self.st["texts"].append([now, kind])
            if kind in TEXT_COOLDOWN_S:
                self.st["cooldown"][kind] = now + TEXT_COOLDOWN_S[kind]
        self._save()
        return True

    # ---- checks
    def tick(self):
        s = self.get_settings()
        if not s["alerts"]["enabled"]:
            return
        now = self.clock()
        obs = self.observe()
        self._check_rig(obs, s, now)
        self._check_gpus(obs, s, now)
        self._check_boot(obs, now)
        if now - self._last_pool >= POOL_EVERY_S:
            self._last_pool = now
            self._check_pool(s, now)
        self._track_speed(obs, s, now)

    def _should_mine(self, obs, s) -> bool:
        return obs.get("desired") != "stopped" and not s["ai"]["active"]

    def _check_rig(self, obs, s, now):
        down_s = s["alerts"]["down_min"] * 60
        if obs.get("state") == "mining" or not self._should_mine(obs, s):
            if self._down_alerted and obs.get("state") == "mining":
                mins = int((now - self._down_since) / 60)
                self.notify("rig_up", f"mining is back after {mins} min down.", level="info")
            self._down_since, self._down_alerted = None, False
            return
        if self._down_since is None:
            self._down_since = now
        elif not self._down_alerted and now - self._down_since >= down_s:
            self._down_alerted = True
            mins = int((now - self._down_since) / 60)
            self.notify("rig_down", f"the rig hasn't mined for {mins} min (miner state: {obs.get('state')}). "
                                    "You didn't stop it, so something's wrong.")

    def _check_gpus(self, obs, s, now):
        down_s = s["alerts"]["down_min"] * 60
        mining = obs.get("state") == "mining"
        seen = set()
        for g in obs.get("gpus") or []:
            pci = g.get("pci")
            seen.add(pci)
            label = ((s.get("gpus") or {}).get(pci) or {}).get("label") or pci
            live = g.get("live_hashrate")
            dead = mining and g.get("enabled") and not ((live or 0) > 0 or (g.get("hashrate") or 0) > 0)
            cur = self._gpu_down.get(pci)
            if not dead:
                if cur and cur["alerted"] and mining:
                    self.notify("gpu_up", f"the {label} is hashing again.", level="info")
                self._gpu_down.pop(pci, None)
                continue
            if not cur:
                self._gpu_down[pci] = {"since": now, "alerted": False}
            elif not cur["alerted"] and now - cur["since"] >= down_s:
                cur["alerted"] = True
                self.notify("gpu_down", f"the {label} has had 0 hashrate for {int((now - cur['since']) / 60)} min "
                                        "while the rest of the rig mines.")
        for pci in list(self._gpu_down):
            if pci not in seen:
                self._gpu_down.pop(pci)

    def _check_boot(self, obs, now):
        boot = self.boot_ts(now)
        if not boot or now - boot > 6 * HOUR_S:
            return
        if abs(boot - float(self.st.get("boot_notified") or 0)) < 120:
            return                                   # already told about this boot
        if obs.get("state") != "mining":
            return                                   # tell once it's back, with both times
        with self._lock:
            self.st["boot_notified"] = boot
        self._save()
        self.notify("reboot", f"the PC restarted at {hm(boot)} (Windows Update or power). Mining is back "
                              f"since {hm(now)}.", level="info")

    def _check_pool(self, s, now):
        ext = self.external_doc() or {}
        acct = ext.get("account") or {}
        pool = acct.get("hashrate_6h_ths")             # Kryptex: avg_hashrate_3h
        if acct.get("source") != "kryptex" or not pool or ext.get("stale"):
            self.pool_check = None
            return
        up = self.store.uptime(now - 3 * HOUR_S, s["history"]["sample_interval_s"], now)
        local = self.store.avg_rig_hashrate(3 * HOUR_S, now)
        if not local or up is None or up < 0.97:
            self.pool_check = {"pool_ths": pool, "local_ths": (local or 0) / 1e12, "ratio": None, "ts": now,
                               "note": "rig wasn't mining the full 3 h"}
            self._pool_bad = 0
            return
        ratio = pool / (local / 1e12)
        self.pool_check = {"pool_ths": pool, "local_ths": local / 1e12, "ratio": ratio, "ts": now}
        if ratio < s["alerts"]["pool_ratio"]:
            self._pool_bad += 1
            if self._pool_bad == 3:
                self.notify("pool", f"Kryptex counted only {pool:.0f} TH/s over 3 h vs the rig's {local / 1e12:.0f} "
                                    f"({ratio * 100:.0f}%). Shares are getting lost: check the network/VPN or "
                                    "stale shares.")
        else:
            self._pool_bad = 0

    def _speed_key(self, g, s, screen) -> str:
        off = bool(screen.get("active")) and g.get("pci") == (s.get("screen_boost") or {}).get("gpu")
        return f"{g.get('pci')}|{round(g.get('power_limit_w') or 0)}|{g.get('core_offset')}|{'off' if off else 'on'}"

    def _track_speed(self, obs, s, now):
        screen = self.screen_doc() or {}
        mining = obs.get("state") == "mining"
        for g in obs.get("gpus") or []:
            pci, live = g.get("pci"), g.get("live_hashrate")
            if not (mining and g.get("enabled") and live and live > 0):
                self._buf.pop(pci, None)
                continue
            key = self._speed_key(g, s, screen)
            b = self._buf.get(pci)
            if not b or b["key"] != key:
                self._buf[pci] = {"key": key, "start": now, "vals": [live]}
                continue
            b["vals"].append(live)
            if now - b["start"] >= HOUR_S:
                self._close_hour(pci, b, s, now)
                self._buf[pci] = {"key": key, "start": now, "vals": []}

    def _close_hour(self, pci, b, s, now):
        if len(b["vals"]) < 45:
            return
        med = statistics.median(b["vals"])
        key = b["key"]
        with self._lock:
            hist = [h for h in self.st["baselines"].get(key, []) if h[0] > now - BASELINE_DAYS * 86400]
            prev = [h[1] for h in hist]
            hist.append([now, med])
            self.st["baselines"][key] = hist[-BASELINE_DAYS * 24:]
        self._save()
        if len(prev) < MIN_BASELINE_HOURS:
            return
        usual = p75(prev)
        if med < usual * (1 - s["alerts"]["slow_pct"] / 100):
            self._slow_streak[key] = self._slow_streak.get(key, 0) + 1
        else:
            self._slow_streak[key] = 0
        if self._slow_streak[key] == 2:
            label = ((s.get("gpus") or {}).get(pci) or {}).get("label") or pci
            pct = (1 - med / usual) * 100
            self.notify("slow", f"the {label} has run {pct:.0f}% slow for 2 h ({med / 1e12:.1f} vs its usual "
                                f"{usual / 1e12:.1f} TH/s at the same settings). Last time this was a stuck clock "
                                "state that only a PC reboot fixed.")

    # ---- document
    def doc(self) -> dict:
        now = self.clock()
        s = self.get_settings()
        iv = s["history"]["sample_interval_s"]
        try:
            today = self.store.uptime(local_midnight(now), iv, now)
            d7 = self.store.uptime(now - 7 * 86400, iv, now)
        except Exception:
            today = d7 = None
        with self._lock:
            texts = [t for t in self.st["texts"] if t[0] > now - 86400]
            baselines = {k: {"hours": len(v), "usual_ths": (p75([h[1] for h in v]) / 1e12) if v else None}
                         for k, v in self.st["baselines"].items()}
        return {"enabled": s["alerts"]["enabled"], "texts_enabled": s["alerts"]["texts"],
                "uptime": {"today": today, "d7": d7}, "pool_check": self.pool_check,
                "rig_down_since": self._down_since, "gpus_down": {k: v["since"] for k, v in self._gpu_down.items()},
                "texts_24h": len(texts), "speed_baselines": baselines}
