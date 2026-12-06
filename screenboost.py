"""screenboost.py - lock the 5070's memory at 810 MHz while its screen is off, release it when the screen comes on.

Measured 2026-10-26 (SRBMiner 3.8.0, driver 616.56, 175 W): with memory at 810 the 5070 hashes ~133-140 TH/s vs
~128 unlocked - but only while it drives no display. With my 1440p screen on it, the driver's R615+ "Reliability"
clock policy throttles it to 15-20 TH/s at ~57 W. nvidia-smi's `display_active` tells the two apart: it reads
"Disabled" within seconds of Windows putting the screen to sleep (or Win+P away from it) and "Enabled" again as soon
as anything - the mouse, Chrome Remote Desktop - wakes it.

So: screen off for `off_delay_s` -> lock; screen on (or unknown) -> release at once. SRBMiner only: bzminer's
Blackwell Pearl kernel is memory-bound and collapses at 810 whatever the screen does. Never touches a card whose
saved settings already lock its memory, and stands down in Gaming mode.
"""
from __future__ import annotations

import threading
import time

import gpu as gpumod

CHECK_S = 5


def query_display(pci: str, timeout: float = 10.0):
    """(display_active, mem_mhz) for one card: (True/False/None, int/None). Never raises."""
    try:
        cp = gpumod.run(["nvidia-smi", "-i", gpumod.bus_id_for_nvsmi(pci),
                         "--query-gpu=display_active,clocks.mem", "--format=csv,noheader,nounits"], timeout=timeout)
        if cp.returncode != 0:
            return None, None
        da, mem = [x.strip() for x in cp.stdout.strip().splitlines()[0].split(",")[:2]]
        active = {"enabled": True, "disabled": False}.get(da.lower())
        try:
            return active, int(float(mem))
        except ValueError:
            return active, None
    except Exception:
        return None, None


class ScreenBoost:
    def __init__(self, manager, settings_get, log, event, query=query_display, clock=time.time):
        self.manager, self.settings_get, self.log, self.event = manager, settings_get, log, event
        self.query, self.clock = query, clock
        self._stop = threading.Event()
        self._thread = None
        self.active = False          # we hold the lock right now
        self.display = None          # last reading: True on, False off, None unknown
        self._off_since = None

    # ---- thread
    def start(self):
        if not self._thread:
            self._thread = threading.Thread(target=self._loop, name="screenboost", daemon=True)
            self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=15)
        if self.active:
            self._release("control server stopping")

    def _loop(self):
        while not self._stop.wait(CHECK_S):
            try:
                self.tick()
            except Exception:
                self.log.exception("screen boost tick failed")

    # ---- logic
    def _cfg(self):
        s = self.settings_get()
        return s, s["screen_boost"]

    def _eligible(self, s, cfg) -> bool:
        pci = cfg["gpu"]
        if not cfg["enabled"] or s.get("miner") != "srbminer" or getattr(self.manager, "observe_only", False):
            return False
        if s["gaming"]["active"] and s["gaming"]["gpu"] == pci:
            return False
        if (s["gpus"].get(pci) or {}).get("mem_lock_mhz"):
            return False                       # a saved lock is the user's; leave it alone
        if not self.manager.running:
            return False
        try:
            gpus = self.manager.state_doc(self.clock())["gpus"]
        except Exception:
            return False
        return any(g.get("pci") == pci and g.get("mining") for g in gpus)

    def tick(self):
        s, cfg = self._cfg()
        pci = cfg["gpu"]
        on, mem = self.query(pci)
        self.display = on
        now = self.clock()
        if on is False:
            self._off_since = self._off_since or now
        else:
            self._off_since = None
        if not self._eligible(s, cfg):
            if self.active:
                self._release("not applicable any more")
            return
        if on is not False:
            if self.active:
                self._release("screen on")
            return
        want = int(cfg["mem_lock_mhz"])
        if now - self._off_since < cfg["off_delay_s"]:
            return
        # (re)apply: first time, or a miner restart / card reset dropped the lock under us
        if not self.active or (mem is not None and abs(mem - want) > 50):
            if self._apply(pci, want):
                if not self.active:
                    self.event("info", "system", f"screen off: memory locked at {want} MHz (screen boost)")
                self.active = True

    def _apply(self, pci, mhz) -> bool:
        try:
            resp = self.manager.api.oc({"pci_id": pci, "mem_clock_mhz": int(mhz)})
            return "mem_clock_mhz" not in (resp.get("unsupported") or [] if isinstance(resp, dict) else [])
        except Exception as e:
            self.log.warning("screen boost: lock failed: %s", e)
            return False

    def _release(self, why: str):
        pci = self._cfg()[1]["gpu"]
        try:
            self.manager.api.oc({"pci_id": pci, "mem_clock_mhz": 0})
        except Exception:
            gpumod.lock_memory_clock(pci, 0)    # miner gone: release through nvidia-smi directly
        self.active = False
        self.event("info", "system", f"{why}: memory unlocked (screen boost)")

    def doc(self) -> dict:
        _, cfg = self._cfg()
        return {"enabled": cfg["enabled"], "active": self.active, "display_on": self.display,
                "mem_lock_mhz": cfg["mem_lock_mhz"]}
