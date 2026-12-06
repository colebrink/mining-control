"""heal.py - auto-heal: spot a card mining well below its own normal and ask for a clean restart.

The Guardian already catches dead processes, hangs and pool drops. This catches the quiet failure: a card still
mining but ~10% slow (e.g. the 5070 after Gaming mode: clock up, hashrate down), which only a clean restart fixes.

"Normal" is learned per card AND per setting (power limit, core offset, memory lock): the 80th percentile of its
live (60 s) hashrate over the last few hours, excluding the window being judged. A card is "slow" when the median
of its last `minutes` of live readings is more than `drop` below that. Cool-downs and a cap stop restart loops,
and nothing happens until there is enough history to know what normal is.
"""
from __future__ import annotations

import collections
import statistics

LEARN_S = 6 * 3600
MIN_LEARN_S = 30 * 60
COOLDOWN_S = 30 * 60
MAX_HEALS_6H = 3


class SlowdownDetector:
    def __init__(self, learn_s=LEARN_S, min_learn_s=MIN_LEARN_S, cooldown_s=COOLDOWN_S, max_heals_6h=MAX_HEALS_6H):
        self.learn_s, self.min_learn_s = learn_s, min_learn_s
        self.cooldown_s, self.max_heals_6h = cooldown_s, max_heals_6h
        self.samples: dict[tuple, collections.deque] = {}   # key -> (ts, live H/s)
        self.heals: list[float] = []
        self.last_heal: dict[str, float] = {}
        self.gave_up_note = ""

    @staticmethod
    def key(g: dict) -> tuple:
        return (g.get("pci"), round(float(g.get("power_limit_w") or 0)), int(g.get("core_offset") or 0),
                int(g.get("mem_lock_mhz") or 0))

    def baseline(self, key, now: float, minutes: float):
        cut = now - minutes * 60
        old = [v for t, v in self.samples.get(key, ()) if t < cut]
        times = [t for t, _ in self.samples.get(key, ()) if t < cut]
        if len(old) < 20 or (times[-1] - times[0]) < self.min_learn_s:
            return None
        old.sort()
        return old[int(len(old) * 0.8)]

    def feed(self, now: float, gpus: list[dict], drop: float, minutes: float):
        """Record live readings; return (reason, pci) when a card should be healed, else (None, None)."""
        verdict = (None, None)
        self.heals = [t for t in self.heals if t > now - 6 * 3600]
        for g in gpus:
            live = g.get("live_hashrate")
            if not g.get("mining") or not live:
                continue
            k = self.key(g)
            dq = self.samples.setdefault(k, collections.deque())
            dq.append((now, float(live)))
            while dq and dq[0][0] < now - self.learn_s:
                dq.popleft()
            if verdict[0]:
                continue
            base = self.baseline(k, now, minutes)
            recent = [v for t, v in dq if t >= now - minutes * 60]
            span = (dq[-1][0] - next(t for t, _ in dq if t >= now - minutes * 60)) if recent else 0
            if base is None or len(recent) < 5 or span < minutes * 60 * 0.85:
                continue
            med = statistics.median(recent)
            recent.sort()
            if recent[int(len(recent) * 0.9) - 1] >= (1 - drop) * base:   # ~90% of the window must be slow
                continue
            pci = g["pci"]
            if now - self.last_heal.get(pci, 0) < self.cooldown_s:
                continue
            if len(self.heals) >= self.max_heals_6h:
                self.gave_up_note = (f"auto-heal paused: {self.max_heals_6h} heals in 6 h didn't keep {pci} at normal; "
                                     f"it may be the new normal (it re-learns as it runs)")
                continue
            self.heals.append(now)
            self.last_heal[pci] = now
            verdict = (f"auto-heal: {pci} mining {med / 1e12:.1f} TH/s for {int(minutes)} min, "
                       f"normal is {base / 1e12:.1f} TH/s at these settings (-{(1 - med / base) * 100:.0f}%)", pci)
        return verdict

    def doc(self, now: float, minutes: float) -> dict:
        out = {}
        for k in self.samples:
            b = self.baseline(k, now, minutes)
            if b:
                out[k[0]] = {"normal_ths": round(b / 1e12, 2), "power_w": k[1]}
        return {"normals": out, "heals_6h": len([t for t in self.heals if t > now - 6 * 3600]),
                "last_heal": max(self.last_heal.values()) if self.last_heal else None, "note": self.gave_up_note}
