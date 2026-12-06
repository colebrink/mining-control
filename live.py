"""live.py - a true "right now" hashrate from bzminer's since-start averages.

bzminer only reports averages: avg_hashrate x uptime is the total work done since start. Differencing that total
over the last WINDOW_S seconds gives the live rate. bzminer's work counter is 64-bit and wraps after ~38 h at
this rig's speed (the "3.5 TH/s on a 125 TH/s card" bug), so a negative step is treated as one wrap.
"""
import collections

WINDOW_S = 60.0
MIN_SPAN_S = 20.0          # don't report a rate from less than this much data
WRAP = float(2 ** 64)


class LiveRate:
    def __init__(self, window_s: float = WINDOW_S):
        self.window_s = window_s
        self._hist = {}         # key -> deque of (uptime_s, total_work)
        self._wraps = {}        # key -> wraps seen
        self._last_raw = {}     # key -> last raw total (before wrap correction)

    def update(self, key: str, uptime_s, avg_hs):
        """Feed one sample; returns the live H/s over the window, or None until there is enough data."""
        try:
            up, avg = float(uptime_s), float(avg_hs)
        except (TypeError, ValueError):
            return None
        if up <= 0 or avg < 0:
            return None
        h = self._hist.setdefault(key, collections.deque())
        if h and up < h[-1][0]:                          # the miner restarted: start over
            h.clear()
            self._wraps[key] = 0
            self._last_raw.pop(key, None)
        raw = avg * up
        last = self._last_raw.get(key)
        if last is not None and raw < last - WRAP * 0.25:  # counter wrapped since the last sample
            self._wraps[key] = self._wraps.get(key, 0) + 1
        self._last_raw[key] = raw
        total = raw + self._wraps.get(key, 0) * WRAP
        if h and up == h[-1][0]:
            h[-1] = (up, total)
        else:
            h.append((up, total))
        while len(h) > 2 and up - h[1][0] >= self.window_s:
            h.popleft()
        span = up - h[0][0]
        if span < MIN_SPAN_S:
            return None
        return max(0.0, (total - h[0][1]) / span)

    def reset(self):
        self._hist.clear()
        self._wraps.clear()
        self._last_raw.clear()
