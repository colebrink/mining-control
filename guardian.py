"""guardian.py - watchdog thread. Pure decision logic lives in `check()` so it is unit-testable with a fake manager
and an injected clock.

Manager contract used here: observe() -> dict, restart(reason, source), set_faulted(reason),
step_down_core_offset(pci, step, min) -> (old, new)|None, event(level, source, msg).
"""
from __future__ import annotations

import threading
import time

from heal import SlowdownDetector

COOLDOWN_S = 60.0
START_GRACE_S = 90.0
STATES = ("idle", "watching", "cooldown", "gave_up")


class Guardian:
    def __init__(self, manager, get_settings, log, clock=time.time):
        self.manager = manager
        self.get_settings = get_settings
        self.log = log
        self.clock = clock
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self.state = "idle"
        self.last_check = None
        self.last_action = ""
        self.restarts: list[float] = []          # timestamps of guardian restarts
        self.causes: dict[str, list[float]] = {}  # pci -> timestamps of restarts it caused
        self.cooldown_until = 0.0
        self.gave_up_ts = None
        self.api_down_since = None
        self.pool_down_since = None
        self.stall_since: dict[str, float] = {}
        self.fault_pcis: list[str] = []
        self.heal = SlowdownDetector()

    # ---- thread
    def start(self):
        if self._thread:
            return
        self._thread = threading.Thread(target=self._loop, name="guardian", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()

    def _loop(self):
        while not self._stop.is_set():
            try:
                self.check()
            except Exception:
                self.log.exception("guardian check crashed")
            try:
                interval = int(self.get_settings()["guardian"]["check_interval_s"])
            except Exception:
                interval = 10
            self._stop.wait(max(2, interval))

    # ---- state doc
    def doc(self) -> dict:
        now = self.clock()
        with self._lock:
            enabled = bool(self.get_settings()["guardian"].get("enabled", True))
            return {"enabled": enabled, "last_check": self.last_check,
                    "restarts_last_hour": len([t for t in self.restarts if t > now - 3600]),
                    "last_action": self.last_action, "state": self.state,
                    "fault_pcis": list(self.fault_pcis),
                    "heal": dict(self.heal.doc(now, float(self.get_settings()["guardian"].get("heal_minutes", 10))),
                                 enabled=bool(self.get_settings()["guardian"].get("heal_enabled", True)))}

    def _reset_trackers(self):
        self.api_down_since = None
        self.pool_down_since = None
        self.stall_since = {}

    # ---- the decision
    def check(self):
        cfg = self.get_settings()["guardian"]
        now = self.clock()
        with self._lock:
            self.last_check = now
            if not cfg.get("enabled", True) or getattr(self.manager, "observe_only", False):
                self.state = "idle"
                self._reset_trackers()
                return None
            obs = self.manager.observe()
            manual = float(obs.get("manual_start_ts") or 0)
            # budget: only guardian restarts in the last hour since the last manual start count
            self.restarts = [t for t in self.restarts if t > now - 3600 and t >= manual]
            if self.gave_up_ts is not None and manual > self.gave_up_ts:
                self.gave_up_ts = None
                self.last_action = "budget reset by manual start"
            if obs.get("desired") != "mining":
                self.state = "idle"
                self._reset_trackers()
                return None
            if self.gave_up_ts is not None:
                self.state = "gave_up"
                return None
            if obs.get("state") in ("starting", "stopping"):
                self.state = "watching"
                self._reset_trackers()
                return None
            if now < self.cooldown_until:
                self.state = "cooldown"
                return None
            self.state = "watching"
            reason, pci = self._evaluate(obs, cfg, now)
            if reason is None:
                return None
            verdict, action = self._decide(reason, pci, cfg, now)
        # The manager call (a full stop+start, up to ~15 s) runs outside our lock so doc() and /api/state never block.
        action()
        return verdict

    def _evaluate(self, obs: dict, cfg: dict, now: float):
        # 1. process gone
        if not obs.get("process_alive"):
            return "miner process is gone", None
        # 2. API unreachable while the process lives
        if not obs.get("api_ok"):
            if self.api_down_since is None:
                self.api_down_since = obs.get("api_fail_since") or now
            down = now - self.api_down_since
            if down >= float(cfg["api_timeout_restart_s"]):
                return f"miner API unreachable for {int(down)} s", None
            return None, None  # no GPU data to judge until the API is back
        self.api_down_since = None
        since = float(obs.get("since") or now)
        in_grace = (now - since) < START_GRACE_S
        # 3. fault / error on an enabled GPU
        for g in obs.get("gpus") or []:
            if not g.get("enabled"):
                continue
            st = str(g.get("status") or "").lower()
            if "fault" in st or "error" in st:
                return f"GPU {g['pci']} reports '{g.get('status')}'", g["pci"]
        # 4. silent hang
        frac = float(cfg["stall_power_fraction"])
        for g in obs.get("gpus") or []:
            if not g.get("enabled") or not g.get("mining"):
                self.stall_since.pop(g.get("pci"), None)
                continue
            limit = float(g.get("power_limit_w") or 0)
            stalled = float(g.get("hashrate") or 0) == 0 and limit > 0 and float(g.get("power_w") or 0) < frac * limit
            if stalled and not in_grace:
                self.stall_since.setdefault(g["pci"], now)
                dur = now - self.stall_since[g["pci"]]
                if dur >= float(cfg["stall_seconds"]):
                    return (f"GPU {g['pci']} silent hang: 0 H/s at {g.get('power_w'):.0f} W "
                            f"(< {frac:.0%} of {limit:.0f} W) for {int(dur)} s"), g["pci"]
            else:
                self.stall_since.pop(g["pci"], None)
        # 5. pool disconnected
        if not obs.get("pool_connected"):
            if self.pool_down_since is None:
                self.pool_down_since = now
            dur = now - self.pool_down_since
            if dur >= float(cfg["pool_disconnect_restart_s"]):
                return f"pool disconnected for {int(dur)} s", None
        else:
            self.pool_down_since = None
        # 6. a card mining well below its own normal at these settings (needs a clean restart). It is not a
        #    fault of the overclock, so no pci is returned: that would trigger the core-offset step-down.
        if cfg.get("heal_enabled", True) and not in_grace:
            reason, _pci = self.heal.feed(now, obs.get("gpus") or [], float(cfg.get("heal_drop_pct", 7)) / 100,
                                          float(cfg.get("heal_minutes", 10)))
            if reason:
                return reason, None
        return None, None

    def _decide(self, reason: str, pci, cfg: dict, now: float):
        """Bookkeeping under the lock. Returns (verdict, action) where action() does the manager call unlocked."""
        budget = int(cfg["max_restarts_per_hour"])
        if len(self.restarts) >= budget:
            n = len(self.restarts)
            self.gave_up_ts = now
            self.state = "gave_up"
            self.last_action = f"gave up: {reason} ({n} restarts in the last hour)"
            self._reset_trackers()

            def give_up():
                self.manager.event("error", "guardian",
                                   f"restart budget exhausted ({n}/{budget} per hour); not restarting. "
                                   f"Trigger: {reason}. Start manually to reset.")
                self.manager.set_faulted(reason)
            return "gave_up", give_up
        note = ""
        if pci:
            hist = [t for t in self.causes.get(pci, []) if t > now - 3600]
            hist.append(now)
            self.causes[pci] = hist
            if pci not in self.fault_pcis:
                self.fault_pcis.append(pci)
            if len(hist) >= 2:
                try:
                    res = self.manager.step_down_core_offset(pci, int(cfg["step_down_mhz"]), int(cfg["min_core_offset"]))
                except Exception as e:
                    res = None
                    self.log.exception("step-down failed: %s", e)
                if res:
                    note = f"; {pci} caused {len(hist)} restarts this hour, core offset lowered {res[0]} -> {res[1]} MHz"
                else:
                    note = f"; {pci} caused {len(hist)} restarts this hour (core offset already at minimum)"
        self.restarts.append(now)
        self.cooldown_until = now + COOLDOWN_S
        self.state = "cooldown"
        self.last_action = f"restart: {reason}{note}"
        self._reset_trackers()

        def do_restart():
            self.manager.event("warn", "guardian", f"restarting miner: {reason}{note}")
            try:
                self.manager.restart(reason, source="guardian")
            except Exception as e:
                with self._lock:
                    self.last_action = f"restart failed: {e}"
                self.manager.event("error", "guardian", f"restart failed: {e}")
        return "restart", do_restart
