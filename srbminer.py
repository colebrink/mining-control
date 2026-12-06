"""srbminer.py - SRBMiner-MULTI as Mining Control's miner (settings "miner": "srbminer").

Why: on the 5070 (Blackwell) bzminer's Pearl kernel is memory-bound - with the memory locked at 810 MHz it falls to
~33 TH/s - while SRBMiner's kernel is not, so the power the memory no longer uses goes to the core. Measured
2026-10-24: 5070 146.6 TH/s at 200 W / 141.9 at 175 W on SRBMiner (mem 810) vs 134.3 at 200 W on bzminer.

What differs from bzminer, and how it is handled:
  - OC is set at launch from the per-GPU settings (--gpu-plimit0 / --gpu-coffset0 / --gpu-moffset0 / --gpu-mclock0
    / --gpu-fan0; Mining Control runs elevated, so SRBMiner may set them). SRBMiner has no live OC API, so a live
    change goes through nvidia-smi where it can (power limit, memory lock) and the rest is "restart required".
  - Card selection: CUDA_DEVICE_ORDER=PCI_BUS_ID + CUDA_VISIBLE_DEVICES=<enabled cards> - SRBMiner's own --gpu-id
    numbering shifts with the AMD/iGPU backends, so it never sees a card it must not mine.
  - Stats: its API (127.0.0.1:<srbminer_api_port>) gives per-card hashrate, shares, temp, clocks, fan and power by
    PCI id; nvidia-smi adds power limits, utilisation and VRAM. Live hashrate = 60 s mean of its per-card rate.
"""
from __future__ import annotations

import collections
import json
import os
import threading
import urllib.request

import gpu as gpumod
from miner import MinerError, MinerManager, _first, _num, find_pids_by_image

SRB_EXE = "SRBMiner-MULTI.exe"
LIVE_WINDOW_S = 60.0
SMI_CACHE_S = 4.0
LOCK_DELAY_S = 15.0        # after launch, when nvidia-smi pins memory clocks SRBMiner was not given
# settings pool.algo -> SRBMiner --algorithm (anything else is passed through as-is)
SRB_ALGOS = {"pearl": "pearlhash", "noid": "noid", "parano1d": "noid"}


def find_srb_pids() -> list[int]:
    return find_pids_by_image(SRB_EXE)


def pool_host(url: str) -> tuple[str, bool]:
    """'stratum+tcp://host:port' -> ('host:port', tls?)."""
    u = (url or "").strip()
    tls = u.startswith(("stratum+ssl://", "stratum+tls://", "ssl://"))
    return (u.split("://", 1)[1] if "://" in u else u), tls


def build_launch(s: dict, present: list[str], power_default) -> tuple[list[str], dict, list[str], dict]:
    """Settings -> (args after the exe, env additions, PCI ids it mines in order, {pci: mem lock MHz} that
    nvidia-smi must apply after launch). `present` = PCI ids of the NVIDIA cards in the box (any order)."""
    present = sorted(present)
    cuda = {pci: i for i, pci in enumerate(present)}            # CUDA index in PCI bus order
    mine = [p for p in present if (s["gpus"].get(p) or {}).get("enabled")]
    g = [s["gpus"][p] for p in mine]
    host, tls = pool_host(s["pool"]["url"])
    algo = SRB_ALGOS.get(s["pool"].get("algo") or "pearl", s["pool"].get("algo"))
    # account pools (suprnova) log in as "username.worker" in the wallet field; no separate --worker then
    who = ["--wallet", s["wallet"]] + ([] if "." in s["wallet"] else ["--worker", s["worker"]])
    args = ["--algorithm", algo, "--pool", host] + who + [
            "--password", str(s["pool"].get("pass") or "x"), "--disable-cpu", "--disable-gpu-amd",
            "--disable-gpu-intel", "--api-enable", "--api-port", str(int(s["srbminer_api_port"])),
            "--api-rig-name", s["worker"], "--gpu-id", ",".join(str(i) for i in range(len(mine)))]
    if tls:
        args += ["--tls", "true"]
    if algo == "noid":
        args += ["--noid-no-pause"]          # pool + SRBMiner author's tip: keeps the GPU loaded between jobs

    def lst(vals):
        return ",".join(str(int(v)) for v in vals)
    power = [x.get("power_w") or power_default(p) for p, x in zip(mine, g)]
    if all(power):
        args += ["--gpu-plimit0", lst(power)]
    args += ["--gpu-coffset0", lst(x.get("core_offset") or 0 for x in g)]
    locks = {p: int(x.get("mem_lock_mhz") or 0) for p, x in zip(mine, g)}
    later = {}
    if g and all(locks.values()):
        args += ["--gpu-mclock0", lst(locks[p] for p in mine)]
    else:
        args += ["--gpu-moffset0", lst(x.get("mem_offset") or 0 for x in g)]
        later = {p: v for p, v in locks.items() if v}
    fans = [x.get("fan") or {} for x in g]
    if g and all(f.get("mode") == "fixed" for f in fans):
        args += ["--gpu-fan0", lst(f.get("pct", 70) for f in fans)]
    env = {"CUDA_DEVICE_ORDER": "PCI_BUS_ID", "CUDA_VISIBLE_DEVICES": ",".join(str(cuda[p]) for p in mine)}
    return args, env, mine, later


class SrbApi:
    """SRBMiner's stats API, plus the live OC this backend can do (nvidia-smi: power limit, memory lock)."""

    def __init__(self, port: int, timeout: float = 2.0, set_power=gpumod.set_power_limit,
                 lock_mem=gpumod.lock_memory_clock):
        self.port, self.timeout = int(port), timeout
        self.set_power, self.lock_mem = set_power, lock_mem

    def get(self, path: str = "/"):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace"))

    def oc(self, body: dict) -> dict:
        """Same body as bzminer's /api/oc. Answers {"unsupported": [...]} for what only applies at start."""
        pci = body["pci_id"]
        later = []
        if body.get("power_limit_w") and not self.set_power(pci, body["power_limit_w"]):
            later.append("power_limit_w")
        if "mem_clock_mhz" in body and not self.lock_mem(pci, int(body["mem_clock_mhz"] or 0)):
            later.append("mem_clock_mhz")
        later += [k for k in ("core_offset_mhz", "mem_offset_mhz", "fan_pct") if k in body]
        return {"ok": True, "unsupported": later}


class SrbMinerManager(MinerManager):
    NAME = "SRBMiner"
    OTHER_MINERS = ("bzminer.exe",)

    def __init__(self, settings, store, paths, log, **kw):
        kw.setdefault("find_pids", find_srb_pids)
        kw.setdefault("parent_map", lambda: {})
        super().__init__(settings, store, paths, log, **kw)
        self._rates: dict[str, collections.deque] = {}
        self._avg: dict[str, list] = {}
        self._smi = (0.0, [])

    @property
    def api(self) -> SrbApi:
        if self._api is None:
            self._api = SrbApi(self.settings.get()["srbminer_api_port"])
        return self._api

    # ---- launch ---------------------------------------------------------------------------------------
    def _miner_exe(self, s: dict) -> str:
        return os.path.join(s["srbminer_dir"], SRB_EXE)

    def _launch_spec(self, s: dict, enabled: list):
        # Only cards nvidia-smi actually sees: guessing from settings once mapped the absent 3060's slot onto
        # the 5070 and mined it mid-game in gaming mode (2026-10-26).
        rows = self.smi_query() or self.smi_query()
        if not rows:
            raise MinerError("nvidia-smi did not list the GPUs; not starting (card order unknown)", 503)
        args, env_add, mine, later = build_launch(s, [r["pci"] for r in rows], self.power_default_for)
        if not mine:
            raise MinerError("no enabled GPU is in this PC", 409)
        with self._lock:
            self._rates, self._avg = {}, {}
        if later:
            threading.Timer(LOCK_DELAY_S, self._apply_locks, args=(later,)).start()
        return [self._miner_exe(s)] + args, s["srbminer_dir"], dict(os.environ, **env_add)

    def _apply_locks(self, locks: dict):
        # fires LOCK_DELAY_S after launch: if the miner was stopped in between (AI mode came on), the lock would
        # land on the AI instead - the 3060's memory sat at 810 MHz under the model, 2026-11-23
        if not self.running:
            return
        for pci, mhz in locks.items():
            if not gpumod.lock_memory_clock(pci, mhz):
                self.event("warn", "miner", f"could not lock {pci} memory at {mhz} MHz (nvidia-smi -lmc)")

    def _oc_reset_via_api(self, targets=None):
        """No OC API to undo through: nvidia-smi restores power limit and clock locks (offsets stay until the
        next start or Afterburner sets them)."""
        for pci, pdef in (self._reset_targets() if targets is None else targets):
            try:
                self.smi_reset(pci, pdef)
            except Exception as e:
                self.log.warning("reset %s failed: %s", pci, e)
        return True

    # ---- polling --------------------------------------------------------------------------------------
    def _smi_rows(self):
        now = self.clock()
        if now - self._smi[0] > SMI_CACHE_S:
            self._smi = (now, self.smi_query())
        return self._smi[1]

    def _fetch_api(self):
        try:
            doc = self.api.get("/")
        except Exception:
            return False, None
        if not (isinstance(doc, dict) and doc.get("algorithms")):
            return False, None
        with self._lock:
            self._version = f"SRBMiner {doc.get('miner_version')}" if doc.get("miner_version") else self._version
        return True, (doc, self._smi_rows())

    def _probe_running(self):
        doc = self.api.get("/")
        if not (isinstance(doc, dict) and doc.get("algorithms")):
            raise ValueError("no algorithms in the SRBMiner API document")
        owned = {gpumod.normalize_pci(d["topology_id"]) for d in doc.get("gpu_devices") or [] if d.get("topology_id")}
        return _num(doc.get("mining_time")), owned

    def _rate(self, pci: str, rate: float, now: float):
        """(60 s live mean, since-start mean) of SRBMiner's per-card rate; zeros before the first hash are skipped."""
        with self._lock:
            dq = self._rates.setdefault(pci, collections.deque())
            acc = self._avg.setdefault(pci, [0.0, 0])
            if rate > 0:
                dq.append((now, rate))
                acc[0] += rate
                acc[1] += 1
            while dq and dq[0][0] < now - LIVE_WINDOW_S:
                dq.popleft()
            live = sum(v for _, v in dq) / len(dq) if dq else None
            return live, (acc[0] / acc[1] if acc[1] else 0.0)

    def _merge_api(self, payload, s: dict):
        doc, rows = payload
        now = self.clock()
        smi = {r["pci"]: r for r in rows}
        algo = (doc.get("algorithms") or [{}])[0]
        hr = (algo.get("hashrate") or {}).get("gpu") or {}
        acc, rej = algo.get("gpu_accepted_shares") or {}, algo.get("gpu_rejected_shares") or {}
        errs = algo.get("gpu_compute_errors") or {}
        devs = {gpumod.normalize_pci(d["topology_id"]): d for d in doc.get("gpu_devices") or [] if d.get("topology_id")}
        gpus = []
        for i, pci in enumerate(sorted(set(smi) | set(devs) | set(s["gpus"]))):
            d, r = devs.get(pci), smi.get(pci)
            name = _first((r or {}).get("name"), self._names.get(pci), (d or {}).get("model"))
            sg = self._settings_entry(s, pci, name)
            if r:
                self._update_ranges(pci, name, None, r.get("power_default_w"), smi_row=r)
            ranges = self.ranges_for(pci)
            key = f"gpu{d.get('id')}" if d else None
            rate = _num(hr.get(key)) if key else 0.0
            live, avg = self._rate(pci, rate, now) if d else (None, 0.0)
            if d:
                status = "Mining" if rate > 0 else "Starting"
            else:
                status = "Missing" if not r else ("Disabled" if not sg.get("enabled") else "Idle")
            fan = sg.get("fan") or {}
            gpus.append({
                "pci": pci, "index": i, "name": name, "label": sg.get("label") or name or pci, "present": bool(d or r),
                "enabled": bool(sg.get("enabled")), "mining": bool(d), "status": status, "source": "srbminer",
                "hashrate": rate, "avg_hashrate": avg, "pool_hashrate": None, "live_hashrate": live,
                "accepted": int(_num(acc.get(key))) if key else 0, "rejected": int(_num(rej.get(key))) if key else 0,
                "stale": 0, "hw_errors": int(_num(errs.get(key))) if key else 0,
                "temp_c": _first((d or {}).get("temperature"), (r or {}).get("temp_c")), "mem_temp_c": None,
                "hotspot_c": None, "temp_limit_c": (d or {}).get("off_temperature"),
                "power_w": _first((r or {}).get("power_w"), (d or {}).get("asic_power")),
                "power_limit_w": (r or {}).get("power_limit_w"),
                "power_min_w": _first((r or {}).get("power_min_w"), ranges["power_w"][0]),
                "power_max_w": _first((r or {}).get("power_max_w"), ranges["power_w"][1]),
                "power_default_w": _first((r or {}).get("power_default_w"), self.power_default_for(pci)),
                "fan_pct": _first((d or {}).get("fan_speed_percent"), (r or {}).get("fan_pct")), "fan_rpm": None,
                "fan_auto": fan.get("mode") == "auto",
                "core_mhz": _first((d or {}).get("core_clock"), (r or {}).get("core_mhz")),
                "mem_mhz": _first((d or {}).get("memory_clock"), (r or {}).get("mem_mhz")),
                "core_offset": int(sg.get("core_offset") or 0) if d else 0,
                "mem_offset": int(sg.get("mem_offset") or 0) if d else 0, "voltage_mv": None,
                "util_pct": (r or {}).get("util_pct"), "vram_used_mb": (r or {}).get("vram_used_mb"),
                "vram_total_mb": (r or {}).get("vram_total_mb"), "perf_limits": [],
                "pcie": {"gen": None, "width": None}, "ranges": ranges, "settings": sg,
            })
        mining = [g for g in gpus if g["mining"]]
        total = sum(g["hashrate"] for g in mining)
        lives = [g["live_hashrate"] for g in mining if g["live_hashrate"] is not None]
        power = sum(_num(g["power_w"]) for g in mining)
        shares = algo.get("shares") or {}
        p = algo.get("pool") or {}
        summary = {"hashrate": total, "avg_hashrate": sum(g["avg_hashrate"] for g in mining),
                   "live_hashrate": sum(lives) if lives else None,
                   "accepted": int(_num(shares.get("accepted"))), "rejected": int(_num(shares.get("rejected"))),
                   "stale": 0, "power_w": power, "efficiency_hpw": total / power if power > 0 else 0.0,
                   "uptime_s": int(_num(doc.get("mining_time")))}
        # pool difficulty stays None: SRBMiner reports the raw share difficulty, not the scale external.py's
        # pool-side hashrate factor expects (it then falls back to its default factor)
        pool = {"connected": bool(p.get("time_connected")) and _num(p.get("uptime")) > 0,
                "url": s["pool"]["url"], "latency_ms": p.get("latency"), "difficulty": None, "height": None,
                "reconnects": 0}
        return gpus, summary, pool
